"""Page fetching.

We dropped the static `requests`-first path because it produced flaky results
on several supplier sites (Salesforce Commerce Cloud, Shopify Hydrogen,
ECC-rendered pages) where the static HTML lacked the variant DOM. Always
rendering with a real browser gives consistent input to the extractor at the
cost of a few extra seconds per request.
"""
from __future__ import annotations

from typing import Tuple

from .config import RENDER_TIMEOUT


USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


class FetchError(RuntimeError):
    """Raised when the rendered fetch could not produce usable HTML."""


# CSS selectors that commonly identify a color-picker swatch element.
_SWATCH_CLICK_SELECTORS = [
    '[data-testid*="color-link" i]',
    '[data-testid*="color-option" i]',
    '[data-testid*="colorpicker" i]',
    '[data-testid*="swatch" i]',
    'a.color-attribute',
    'a.swatch[data-color]',
    '[data-colorname]',
    '[data-color-name]',
    '[data-variantsku]',
    '[data-attr-value][data-attr-id*="color" i]',
    '[data-attr-value][data-attr-id="v1"]',  # PCNA variation attribute id
    'li[data-color], li[data-colorid]',
    '.color-swatches a',
    '.color-options a',
    '.product-color-options a',
    '.swatchInput',
    'button[aria-label*="color" i]',
    'a[aria-label*="color" i]',
]


def _click_color_swatches(page, max_clicks: int = 16) -> None:
    """Click each color swatch IN PLACE to load that color's
    hero image into the DOM.

    Important: we skip elements whose click would NAVIGATE away from the
    current page (e.g. SanMar variant links `<a href="/p/68076_Black">`).
    Those are handled separately by the LLM's `follow_url` mechanism.
    Clicking them here would land us on a category list and discard the
    product context entirely.

    We click via `element.click()` evaluated in-page rather than
    Playwright's physical click, because many sites (e.g. PCNA's
    cookie-wall overlay) intercept native pointer events but not
    synthetic JS clicks.
    """
    original_url = page.url
    seen_keys: set[str] = set()
    clicks_done = 0
    for sel in _SWATCH_CLICK_SELECTORS:
        if clicks_done >= max_clicks:
            break
        try:
            elements = page.query_selector_all(sel)
        except Exception:
            continue
        if not elements:
            continue
        for el in elements:
            if clicks_done >= max_clicks:
                break
            # Skip if this element would navigate away from the current
            # page. Anchors with a real href that's not `#` or
            # `javascript:` typically navigate.
            try:
                navigates = el.evaluate(
                    "e => { const href = e.getAttribute('href') || "
                    "(e.tagName === 'A' ? '' : ''); "
                    "if (!href) return false; "
                    "if (href.startsWith('#') || href.startsWith('javascript:')) return false; "
                    "return true; }"
                )
                if navigates:
                    continue
            except Exception:
                pass
            try:
                key = el.evaluate(
                    "e => (e.getAttribute('data-colorname') || "
                    "e.getAttribute('data-color-name') || "
                    "e.getAttribute('data-color') || "
                    "e.getAttribute('data-variantsku') || "
                    "e.getAttribute('data-attr-value') || "
                    "e.getAttribute('aria-label') || "
                    "e.getAttribute('title') || (e.textContent || '').trim())"
                )
            except Exception:
                key = None
            key = (key or "").strip()[:80]
            if not key or key in seen_keys:
                continue
            seen_keys.add(key)
            try:
                el.evaluate(
                    "e => { try { e.click(); } catch(_){};"
                    "  ['mousedown','mouseup','click'].forEach(t => {"
                    "    try { e.dispatchEvent(new MouseEvent(t, {bubbles:true, cancelable:true})); } catch(_){};"
                    "  });"
                    "}"
                )
                clicks_done += 1
                # Wait for that color's images to actually load before moving
                # on. Some sites (PCNA) only fetch the variant images once
                # the DOM idle settles after a click; if we click the next
                # swatch too fast, the previous color's images get cancelled.
                try:
                    page.wait_for_load_state("networkidle", timeout=3_000)
                except Exception:
                    pass
                page.wait_for_timeout(250)
                # Defensive: if a click DID navigate (despite our href
                # filter), bail out before we lose the product page.
                if page.url != original_url:
                    try:
                        page.go_back(timeout=4_000, wait_until="domcontentloaded")
                    except Exception:
                        page.goto(original_url, timeout=10_000,
                                  wait_until="domcontentloaded")
                    return
            except Exception:
                continue
    if clicks_done > 0:
        try:
            page.wait_for_load_state("networkidle", timeout=3_000)
        except Exception:
            pass


_IMAGE_LIKE_RE_STR = r'\.(?:jpg|jpeg|png|webp|gif)(?:[?#]|$)'


def _inject_seen_image_urls(page, url_set: set[str]) -> None:
    """Append a script tag containing all URLs we observed during the
    click sequence so the extractor can find them. We use a custom tag
    name with a JSON payload for easy regex extraction.
    """
    if not url_set:
        return
    import json as _json
    payload = _json.dumps(sorted(url_set))
    js = (
        "const s = document.createElement('script');"
        "s.type = 'application/x-promo-image-finder-seen';"
        f"s.textContent = {payload!r};"
        "document.documentElement.appendChild(s);"
    )
    try:
        page.evaluate(js)
    except Exception:
        pass


def fetch_rendered(url: str) -> str:
    """Render the page with Playwright + headless Chromium and return the
    fully-hydrated DOM as a string.

    We wait for `domcontentloaded`, then opportunistically wait for
    `networkidle` (capped) to let SPAs hydrate, then scroll once to trigger
    any lazy-loaded thumbnails or color swatches.
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:  # pragma: no cover
        raise FetchError(
            "Playwright is not installed. Run "
            "`pip install playwright && playwright install chromium`."
        ) from e

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=[
                "--disable-http2",
                "--disable-blink-features=AutomationControlled",
            ],
        )
        context = browser.new_context(
            user_agent=USER_AGENT,
            viewport={"width": 1366, "height": 900},
            locale="en-US",
            extra_http_headers={
                "Accept-Language": "en-US,en;q=0.9",
                "Upgrade-Insecure-Requests": "1",
            },
        )
        page = context.new_page()
        # Track every image URL the page requests across the whole session,
        # so per-color heroes loaded after a swatch click don't get lost
        # when the next click replaces the gallery DOM.
        seen_image_urls: set[str] = set()

        def _on_request(req):
            try:
                if req.resource_type == "image":
                    seen_image_urls.add(req.url)
            except Exception:
                pass

        page.on("request", _on_request)

        try:
            # Try `domcontentloaded` first; if a heavy site
            # times out (slow scripts), fall back to `commit` (just got
            # response headers) and let our subsequent waits give the page
            # time to render.
            try:
                page.goto(url, timeout=RENDER_TIMEOUT * 1000,
                          wait_until="domcontentloaded")
            except Exception:
                page.goto(url, timeout=RENDER_TIMEOUT * 1000,
                          wait_until="commit")
            # Let SPAs settle. Cap at 10s so not hanging on
            # always-streaming sites.
            try:
                page.wait_for_load_state("networkidle", timeout=10_000)
            except Exception:
                # Fall back: just wait for DOM content if networkidle stalls.
                try:
                    page.wait_for_load_state("domcontentloaded", timeout=5_000)
                except Exception:
                    pass
            # Trigger lazy-loaded thumbnails / swatches by scrolling.
            try:
                page.evaluate(
                    "window.scrollTo(0, Math.min(document.body.scrollHeight, 2400))"
                )
                page.wait_for_timeout(700)
                page.evaluate("window.scrollTo(0, 0)")
                page.wait_for_timeout(200)
            except Exception:
                pass
            # On color-picker pages, click each swatch to load that
            # color's variant images into the DOM. Best-effort: silently
            # skip on errors.
            try:
                _click_color_swatches(page)
            except Exception:
                pass
            # Inject every image URL we saw during the session so the
            # extractor sees per-color hero URLs that have since been
            # replaced in the DOM.
            try:
                _inject_seen_image_urls(page, seen_image_urls)
            except Exception:
                pass
            html = page.content()
        finally:
            context.close()
            browser.close()
    if not html or len(html) < 500:
        raise FetchError("Rendered HTML was empty or unexpectedly small.")
    return html


def fetch_page(url: str) -> Tuple[str, str]:
    """Returns (html, method) where method is always
    "rendered" — the tuple shape is preserved so callers don't need to
    change.
    """
    return fetch_rendered(url), "rendered"
