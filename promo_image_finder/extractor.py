"""Extract structured candidates from a product page.

The goal is to compress an arbitrary HTML page into a small JSON payload
that an LLM can reason over quickly. We collect:

* JSON-LD blocks (often contain Product / Offer / image arrays)
* Embedded JSON state (`__NEXT_DATA__`, `__NUXT__`, generic `window.X = {...}`)
* `<img>` elements with their alt text, title, and color-related data attrs
* "Color swatch" elements: links/buttons that select a color variant,
  with their visible label, swatch image, and any href to a variant page
* Open Graph / Twitter image meta tags

No extractor is allowed to *invent* a URL — every URL we hand to the LLM is
something that literally appears in the page source.
"""
from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urljoin

from bs4 import BeautifulSoup, Tag


# Image src substrings that almost certainly aren't the product photo.
_SKIP_IMAGE_HINTS = (
    "logo", "favicon", "sprite", "payment", "visa", "mastercard", "amex",
    "paypal", "googlepay", "applepay", "social-", "facebook", "twitter",
    "instagram", "linkedin", "pinterest", "youtube", "tiktok",
    "cart-icon", "search-icon", "menu-icon", "spinner", "loading",
    "1x1.gif", "blank.gif", "pixel.gif", "transparent.png",
)

# Class / attribute substrings that suggest a color picker.
_SWATCH_SELECTORS = (
    '[class*="swatch" i]',
    '[class*="ColorSwatch" i]',
    '[class*="color-option" i]',
    '[class*="color-variant" i]',
    '[class*="variant-color" i]',
    '[class*="Variation" i]',
    '[class*="pdp-color" i]',
    '[data-color]',
    '[data-color-name]',
    '[data-variant-color]',
    '[data-swatch-color]',
    '[data-testid*="color" i]',
    '[data-test*="color" i]',
    'a[title][class*="color" i]',
    '.colors a',
    '.color-swatches a',
)


# ---------------------------------------------------------------------------
# JSON-LD
# ---------------------------------------------------------------------------

def extract_json_ld(soup: BeautifulSoup) -> list[Any]:
    out: list[Any] = []
    for script in soup.find_all("script", type="application/ld+json"):
        raw = script.string or script.get_text() or ""
        if not raw.strip():
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            # JSON-LD is sometimes wrapped in CDATA or has trailing commas.
            cleaned = raw.strip().lstrip("/*<![CDATA[").rstrip("/*]]>")
            try:
                data = json.loads(cleaned)
            except Exception:
                continue
        if isinstance(data, list):
            out.extend(data)
        else:
            out.append(data)
    return out


# ---------------------------------------------------------------------------
# Embedded state JSON (__NEXT_DATA__, __NUXT__, etc.)
# ---------------------------------------------------------------------------

_NEXT_RE = re.compile(
    r'<script[^>]*id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.DOTALL
)
_GENERIC_STATE_RE = re.compile(
    r'window\.(__INITIAL_STATE__|__NUXT__|__APOLLO_STATE__|__PRELOADED_STATE__)'
    r'\s*=\s*({.+?});',
    re.DOTALL,
)

# Inline `var FOO = [...];` / `var FOO = {...};` declarations. We pull these
# generically (any uppercase-named var) and let the LLM decide what's useful.
_INLINE_VAR_RE = re.compile(
    r'\bvar\s+([A-Z][A-Z0-9_]{2,})\s*=\s*(\[[^;]*?\]|\{[^;]*?\})\s*;',
    re.DOTALL,
)
_INLINE_VAR_KEYWORDS = ("COLOR", "PRODUCT", "IMG", "IMAGE", "SKU", "VARIANT",
                        "ASSET", "SWATCH", "MEDIA")


def extract_embedded_json(html: str) -> dict[str, Any]:
    """Pull a few common app-state JSON blobs out of the raw HTML."""
    found: dict[str, Any] = {}

    m = _NEXT_RE.search(html)
    if m:
        try:
            blob = json.loads(m.group(1))
            # The interesting bit is usually props.pageProps.
            page_props = (
                blob.get("props", {}).get("pageProps")
                if isinstance(blob, dict)
                else None
            )
            found["__NEXT_DATA__.pageProps"] = page_props if page_props else blob
        except Exception:
            pass

    for m in _GENERIC_STATE_RE.finditer(html):
        name, payload = m.group(1), m.group(2)
        try:
            found[name] = json.loads(payload)
        except Exception:
            continue

    # NOTE: We previously parsed Next.js Flight chunks
    # (`self.__next_f.push(...)`) here. Removed in favour of pure-LLM
    # reasoning over generic image_candidates + observed_image_urls +
    # rendered_html_excerpt — keeps the architecture framework-agnostic.

    # Inline product-related JS vars (often used by older PHP-rendered sites).
    for m in _INLINE_VAR_RE.finditer(html):
        name, payload = m.group(1), m.group(2)
        if not any(k in name for k in _INLINE_VAR_KEYWORDS):
            continue
        # JSON-strict parse first.
        try:
            found[f"var.{name}"] = json.loads(payload)
            continue
        except Exception:
            pass
        # Lenient: turn JS object literal into JSON-ish (single quotes -> double,
        # quote bare keys). Best effort; skip if it still doesn't parse.
        try:
            cleaned = re.sub(r"([{,]\s*)([A-Za-z_][A-Za-z0-9_]*)\s*:",
                             r'\1"\2":', payload)
            cleaned = cleaned.replace("'", '"')
            cleaned = re.sub(r",\s*([}\]])", r"\1", cleaned)  # trailing commas
            found[f"var.{name}"] = json.loads(cleaned)
        except Exception:
            # Last resort: keep the raw text so the LLM can still read it.
            found[f"var.{name}"] = {"_raw": payload[:2000]}

    return found


def _filter_to_product_subtree(blob: Any, depth: int = 0) -> Any:
    """Drop subtrees that contain neither images nor color information.

    Greatly shrinks payloads like __NEXT_DATA__ for big SPAs.
    """
    if depth > 6:
        return blob
    if isinstance(blob, dict):
        out = {}
        for k, v in blob.items():
            kl = k.lower()
            if any(s in kl for s in ("color", "image", "asset", "media",
                                     "variant", "swatch", "product",
                                     "sku", "style", "hero", "name",
                                     "title", "url", "src")):
                out[k] = _filter_to_product_subtree(v, depth + 1)
            elif isinstance(v, (dict, list)):
                sub = _filter_to_product_subtree(v, depth + 1)
                # Keep substructures only if they're non-trivial.
                if sub and (isinstance(sub, dict) and sub) or (isinstance(sub, list) and sub):
                    out[k] = sub
        return out
    if isinstance(blob, list):
        return [_filter_to_product_subtree(x, depth + 1) for x in blob[:50]]
    return blob


# ---------------------------------------------------------------------------
# Images
# ---------------------------------------------------------------------------

def _is_likely_product_image(url: str) -> bool:
    if not url or len(url) < 8:
        return False
    if url.startswith("data:"):
        return False
    low = url.lower()
    if any(skip in low for skip in _SKIP_IMAGE_HINTS):
        return False
    return True


def _largest_from_srcset(srcset: str) -> str | None:
    # `url 1x, url 2x` or `url 320w, url 640w`
    best_url, best_score = None, -1
    for entry in srcset.split(","):
        parts = entry.strip().split()
        if not parts:
            continue
        url = parts[0]
        score = 0
        if len(parts) > 1:
            tail = parts[1]
            try:
                score = int("".join(ch for ch in tail if ch.isdigit()) or 0)
            except ValueError:
                score = 0
        if score > best_score:
            best_url, best_score = url, score
    return best_url


_IMAGE_EXT_RE = re.compile(r"\.(jpg|jpeg|png|webp|gif)(?:[?#]|$)", re.I)


def _normalize_url(url: str) -> str:
    """Repair common URL malformations we see on supplier sites:

    * `https://host:443//other-host/path` → `https://other-host/path`
      (Playwright's port-explicit page URL + a protocol-relative `//cdn`
      that an extractor mis-joined as a path).
    * Trailing whitespace / control chars.
    """
    if not url:
        return url
    url = url.strip()
    # Pattern: scheme://host(:port)//cdn-host/...
    m = re.match(
        r'^(https?)://[^/]+/+/(?P<rest>(?:[^/]+\.[a-z]{2,})/.*)$', url, re.I
    )
    if m:
        return f"{m.group(1)}://{m.group('rest')}"
    # Strip default ports.
    url = re.sub(r'^(https)://([^/]+):443(/|$)', r'\1://\2\3', url)
    url = re.sub(r'^(http)://([^/]+):80(/|$)', r'\1://\2\3', url)
    return url

# Class / id substrings that mark an image as a small picker / swatch /
# thumbnail. We exclude these from the hero candidate list — they end up in
# `color_swatches` instead, where the LLM treats them as a color picker
# enumeration rather than a candidate hero photo.
_SWATCH_CLASS_RE = re.compile(
    r"(?:^|[\s_-])(swatch|swatch-image|color-swatch|color_swatch|"
    r"thumb|thumbnail|mz-thumb|nav-thumb|gallery-thumb|swatchimage)"
    r"(?:[\s_-]|$)",
    re.I,
)


def _href_looks_like_image(href: str) -> bool:
    if not href:
        return False
    return bool(_IMAGE_EXT_RE.search(href))


def _is_swatch_class(cls: str) -> bool:
    return bool(cls and _SWATCH_CLASS_RE.search(cls))


def extract_image_candidates(soup: BeautifulSoup, base_url: str,
                             limit: int = 80) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()

    # Pass 0: anchors whose href is an image (SS Activewear's hero image is
    # the <a href> on a "view" zoom anchor; the inner <img src> is the small
    # thumbnail). Also handle data-image / data-zoom-image attributes that
    # commonly hold the hi-res variant.
    for a in soup.find_all("a"):
        candidates = []
        href = a.get("href") or ""
        if _href_looks_like_image(href):
            candidates.append(("href", href))
        for attr in ("data-zoom-image", "data-image", "data-full",
                     "data-large-image"):
            v = a.get(attr) or ""
            if _href_looks_like_image(v):
                candidates.append((attr, v))
        if not candidates:
            continue
        # Inner image, used as a hint for alt text.
        inner = a.find("img")
        alt = (inner.get("alt") if inner else "") or a.get("title") or ""
        cls = " ".join(a.get("class") or [])[:120]
        for attr, raw in candidates:
            full_url = _normalize_url(urljoin(base_url, raw))
            if full_url in seen:
                continue
            if not _is_likely_product_image(full_url):
                continue
            seen.add(full_url)
            out.append({
                "url": full_url,
                "alt": (alt or "").strip()[:160],
                "title": (a.get("title") or "").strip()[:120],
                "data_color": (a.get("data-color") or "").strip(),
                "from": f"a[{attr}]",
                "class": cls,
                "id": a.get("id", ""),
            })
            if len(out) >= limit:
                return out

    for img in soup.find_all("img"):
        cls = " ".join(img.get("class") or [])
        # Skip images that are clearly swatches/thumbnails — those go to
        # color_swatches via a different extractor and should not pollute
        # the hero candidate list.
        if _is_swatch_class(cls):
            continue
        parent = img.parent
        if parent is not None:
            parent_cls = " ".join(parent.get("class") or [])
            if _is_swatch_class(parent_cls):
                continue
        # Detect "active gallery slot" — parents with `display: block` style
        # nested inside an `image-gallery-showcase-item` (Salesforce Aura).
        is_active_showcase = False
        anc = parent
        depth = 0
        while anc is not None and depth < 4:
            anc_cls = " ".join(anc.get("class") or [])
            if "showcase-item" in anc_cls or "showcase" in anc_cls:
                style = (anc.get("style") or "").replace(" ", "").lower()
                if "display:block" in style or "display:flex" in style:
                    is_active_showcase = True
                break
            anc = anc.parent
            depth += 1

        # Emit each plausible source URL on this <img> as a separate
        # candidate (deduped). Different attributes can point to different
        # resolutions (src=displayed, data-full=zoom, data-zoom-image=big),
        # and the right one to return depends on the platform — let the
        # LLM choose rather than baking priority here.
        url_attrs: list[tuple[str, str]] = []
        for attr_name in ("src", "data-src", "data-lazy-src", "data-original",
                          "data-full", "data-full-image", "data-large-image",
                          "data-zoom-image"):
            v = img.get(attr_name)
            if v:
                url_attrs.append((f"img[{attr_name}]", v))
        srcset = img.get("srcset") or img.get("data-srcset")
        if srcset:
            largest = _largest_from_srcset(srcset)
            if largest:
                url_attrs.append(("img[srcset-largest]", largest))
        if not url_attrs:
            continue
        for from_label, raw in url_attrs:
            full_url = _normalize_url(urljoin(base_url, raw))
            if full_url in seen:
                continue
            if not _is_likely_product_image(full_url):
                continue
            seen.add(full_url)
            entry = {
                "url": full_url,
                "alt": (img.get("alt") or "").strip()[:160],
                "title": (img.get("title") or "").strip()[:120],
                "data_color": (img.get("data-color") or img.get("data-color-name")
                               or img.get("data-variant-color") or "").strip(),
                "data_variant": (img.get("data-variant") or "").strip(),
                "id": img.get("id", ""),
                "class": " ".join(img.get("class") or [])[:120],
                "from": from_label,
            }
            if is_active_showcase:
                entry["active_showcase"] = True
            out.append(entry)
            if len(out) >= limit:
                return out
    return out


# ---------------------------------------------------------------------------
# Color swatches
# ---------------------------------------------------------------------------

def _swatch_label(el: Tag) -> str:
    return (
        el.get("data-color-name")
        or el.get("data-color")
        or el.get("data-variant-color")
        or el.get("data-swatch-color")
        or el.get("title")
        or el.get("aria-label")
        or el.get_text(strip=True)
        or ""
    ).strip()


def _variant_anchors(soup: BeautifulSoup, base_url: str) -> list[Tag]:
    """Anchors that look like they switch to a sibling product URL — e.g. on
    SanMar, the page is `/p/68076_GreyHthr` and the page contains many
    `<a href="/p/68076_Black">`. We keep anchors whose href shares a
    leading segment with the current URL path."""
    from urllib.parse import urlparse
    parsed = urlparse(base_url)
    path = parsed.path or "/"
    # Use the segment before the last underscore/slash as the variant family.
    segs = path.rstrip("/").split("/")
    if not segs:
        return []
    last = segs[-1]
    family = re.split(r"[_\-]", last)[0] if last else ""
    parent = "/".join(segs[:-1])
    out: list[Tag] = []
    seen: set[str] = set()
    for a in soup.find_all("a", href=True):
        href = a["href"]
        # Must point to a path that looks like a sibling of the current product.
        if href.startswith("//") or href.startswith("http"):
            # absolute — only keep if same host
            try:
                hp = urlparse(href)
                if hp.netloc and hp.netloc != parsed.netloc:
                    continue
                href_path = hp.path
            except Exception:
                continue
        else:
            href_path = href
        if not href_path.startswith(parent + "/") and not (parent and href_path.startswith(parent)):
            continue
        # Sibling under same parent dir, with a different last segment.
        sib_segs = href_path.rstrip("/").split("/")
        if len(sib_segs) != len(segs):
            continue
        if sib_segs[-1] == last:
            continue
        # Bonus: family token in common (e.g. "68076" appears in both).
        if family and family not in sib_segs[-1]:
            continue
        if href_path in seen:
            continue
        seen.add(href_path)
        out.append(a)
    return out


def extract_sibling_variant_urls(html: str, base_url: str,
                                 limit: int = 60) -> list[dict]:
    """Scan the RAW HTML (not just <a href> tags) for sibling URLs that
    share this page's URL template with a different trailing color code.

    Generic for any site whose product URLs follow a `{prefix}_{color}`
    or `{prefix}-{color}` template. Catches sibling URLs that live inside
    HTML-encoded JSON, data attributes, inline scripts — anywhere in the
    page text — not just `<a href>` elements.

    Returns dicts of the form: {"url": "<absolute>", "color_code": "<tail>"}
    """
    from urllib.parse import urlparse
    parsed = urlparse(base_url)
    path = parsed.path or "/"
    segs = path.rstrip("/").split("/")
    if len(segs) < 2:
        return []
    last = segs[-1]
    parent_path = "/".join(segs[:-1]) + "/"

    # Find a stable family token (e.g. "68378") and the color-code separator
    # used in the current URL (`_` or `-`).
    family_match = re.match(r"([A-Za-z0-9]+)([_\-])(.+)", last)
    if not family_match:
        return []
    family, sep, _curr_code = family_match.group(1), family_match.group(2), family_match.group(3)

    # Now search the raw HTML for sibling URLs matching the same template.
    # Allow either real path or HTML-entity-encoded paths.
    pattern = re.compile(
        re.escape(parent_path) + re.escape(family) + re.escape(sep)
        + r"([A-Za-z0-9]+)"
    )
    # We intentionally INCLUDE the current page's own variant code in the
    # output (marked as is_current=True) so the LLM, when it's already on
    # the right per-color page after a follow_url hop, can match against
    # the current variant rather than thinking it's a different color.
    # Try to pair each code with a nearby human-readable color label.
    # We look forward up to ~600 chars for the actual color label. Many
    # variant JSON structures nest a qualifier description like
    # `"name": "Catalog Color Category Code"` before the real label in
    # `"value": "True Royal/ White"`, so we prefer `value` > `colorName`
    # > `displayName` > `label` > `title` > `color` > `name`.
    import html as _html
    LABEL_KEYS_ORDER = ("value", "colorName", "displayName", "label", "title",
                        "color", "name")
    # Build one big alternation regex but capture which key matched so we
    # can rank.
    label_pattern = re.compile(
        r'(?:&quot;|")(value|colorName|displayName|label|title|color|name)'
        r'(?:&quot;|")\s*:\s*(?:&quot;|")([^"&]{2,60})(?:&quot;|")'
    )
    # Generic heuristic for filtering out non-color labels. Real color
    # names are short and don't contain schema-descriptor words. This
    # avoids hard-coding any platform's exact phrasing.
    _SCHEMA_DESCRIPTOR_WORDS = re.compile(
        r"\b(code|category|qualifier|attribute|description|type|"
        r"identifier|reference|metadata|schema)\b",
        re.IGNORECASE,
    )

    def _looks_like_schema_descriptor(s: str) -> bool:
        if not s:
            return True
        # Real color names are basically never longer than 30 chars.
        if len(s) > 30:
            return True
        # Skip if it contains schema-descriptor keywords as whole words.
        if _SCHEMA_DESCRIPTOR_WORDS.search(s):
            return True
        return False
    # Collect all match spans per code so we can probe multiple windows for
    # a usable color label (some sites put the current variant's URL in a
    # link before the qualifier JSON, so the first occurrence has no label
    # nearby but a later one does).
    code_spans: dict[str, list[tuple[int, int]]] = {}
    code_order: list[str] = []
    for m in pattern.finditer(html):
        code = m.group(1)
        if not code:
            continue
        if code not in code_spans:
            code_spans[code] = []
            code_order.append(code)
        code_spans[code].append((m.start(), m.end()))

    out: list[dict] = []
    for code in code_order:
        sib_path = parent_path + family + sep + code
        is_current = (code == _curr_code)
        # Probe every occurrence of this code in the HTML; some sites put
        # the URL in a link block (no nearby label) AND in a JSON variant
        # block (label nearby). Scan forward 800 chars and backward 400
        # at each occurrence and keep the best label found.
        best_label, best_rank = None, len(LABEL_KEYS_ORDER)
        for span_start, span_end in code_spans[code]:
            forward = html[span_end:span_end + 800]
            backward = html[max(0, span_start - 400):span_start]
            for window in (forward, backward):
                for lm in label_pattern.finditer(window):
                    key, value = lm.group(1), lm.group(2).strip()
                    if _looks_like_schema_descriptor(value):
                        continue
                    try:
                        rank = LABEL_KEYS_ORDER.index(key)
                    except ValueError:
                        continue
                    if rank < best_rank:
                        best_rank = rank
                        best_label = value
                        if rank == 0:
                            break
                if best_rank == 0:
                    break
            if best_rank == 0:
                break
        entry = {
            "url": _normalize_url(urljoin(base_url, sib_path)),
            "color_code": code,
        }
        if is_current:
            entry["is_current"] = True
        if best_label and len(best_label) <= 60:
            entry["color_label"] = _html.unescape(best_label)
        out.append(entry)
        if len(out) >= limit:
            break
    return out


def extract_color_swatches(soup: BeautifulSoup, base_url: str,
                           limit: int = 60) -> list[dict]:
    swatches: list[dict] = []
    seen_labels: set[str] = set()

    for selector in _SWATCH_SELECTORS:
        try:
            elements = soup.select(selector)
        except Exception:
            continue
        for el in elements:
            label = _swatch_label(el)
            if not label or len(label) > 80:
                continue
            key = label.lower()
            if key in seen_labels:
                continue

            # Find an image attached to or near this swatch.
            img_url = None
            inner_img = el.find("img")
            if inner_img:
                img_url = (
                    inner_img.get("src")
                    or inner_img.get("data-src")
                    or inner_img.get("data-lazy-src")
                )
            if not img_url and el.has_attr("style") and "url(" in el["style"]:
                m = re.search(r'url\(["\']?(.+?)["\']?\)', el["style"])
                if m:
                    img_url = m.group(1)

            # Find a link this swatch points at — could be a variant URL.
            href = None
            if el.name == "a":
                href = el.get("href")
            else:
                a = el.find("a")
                if a:
                    href = a.get("href")

            seen_labels.add(key)
            swatches.append({
                "color_name": label[:80],
                "image_url": _normalize_url(urljoin(base_url, img_url)) if img_url else None,
                "link_url": _normalize_url(urljoin(base_url, href)) if href else None,
            })
            if len(swatches) >= limit:
                return swatches

    # Pass 2: sibling-URL variant anchors. Catches sites like SanMar where
    # `<a href="/p/68076_Black">Black</a>` is the only signal that "Black"
    # is an available variant — there's no `data-color` attribute.
    for a in _variant_anchors(soup, base_url):
        text = a.get_text(strip=True) or a.get("aria-label") or a.get("title") or ""
        text = re.sub(r"^(color|swatch)\s*[:\-]\s*", "", text, flags=re.I).strip()
        if not text or len(text) > 80:
            continue
        if text.lower() in seen_labels:
            continue
        img = a.find("img")
        img_url = None
        if img:
            img_url = (img.get("src") or img.get("data-src")
                       or img.get("data-lazy-src"))
        seen_labels.add(text.lower())
        swatches.append({
            "color_name": text[:80],
            "image_url": _normalize_url(urljoin(base_url, img_url)) if img_url else None,
            "link_url": _normalize_url(urljoin(base_url, a["href"])),
        })
        if len(swatches) >= limit:
            break
    return swatches


# ---------------------------------------------------------------------------
# Variant swatches via data-* attribute pairs
# ---------------------------------------------------------------------------

# Attribute names that typically carry a human-readable color label.
_DATA_COLOR_NAME_KEYS = (
    "data-colorname", "data-color-name", "data-color",
    "data-sku_adj", "data-sku-adj", "data-color-tooltip",
    "data-tooltip", "data-variant-name", "data-variantname",
)
# Attribute names that typically carry a variant identifier — ordered to
# prefer color-specific codes over generic product SKUs. SnugZ uses
# `data-adjustment="GY"` for the color code while `data-sku` is the product
# SKU "MIS2202", which would not help map colors to images.
_DATA_VARIANT_KEYS = (
    "data-adjustment",       # SnugZ color code (GY, MS, BK, ...)
    "data-color-code",
    "data-variantsku",       # PCNA / others: full per-color SKU (SM-6965BK)
    "data-variant-sku",
    "data-variant-id",
    "data-variant-code",
    "data-sku",              # product SKU (least useful for color mapping)
    "data-product-id",
    "data-id",
)

# Tokens that strongly indicate a label is NOT a color — typically describe
# imprint methods, camera angles, or decoration treatments.
_NON_COLOR_TOKENS = (
    "front", "back", "side", "360", "top", "bottom", "angle",
    "spectrum", "chisel", "eyecandy", "deboss", "emboss",
    "imprint", "decoration", "decoraton", "engraved", "engraving",
    "screenprint", "padprint", "sublimation",
)


# Labels we know are NOT colors (these often share the same data-sku_adj
# attribute as colors on SnugZ-style imprint configurators).
_NON_COLOR_LABELS = {
    "heat transfer", "embroidery", "screen print", "screenprint",
    "pad print", "padprint", "laser", "laser engrave", "laser etch",
    "engrave", "engraved", "debossed", "deboss", "embossed", "emboss",
    "digital print", "sublimation", "uv print", "uv printed",
    "blank", "no decoration", "no imprint", "imprint", "decoration",
    "default", "n/a", "none",
}


def _looks_like_color(label: str) -> bool:
    if not label:
        return False
    norm = label.strip().lower()
    if norm in _NON_COLOR_LABELS:
        return False
    # Imprint-method-style prefix matches.
    for nc in _NON_COLOR_LABELS:
        if norm.startswith(nc + " ") or norm.startswith(nc + "("):
            return False
        if nc in ("heat transfer", "embroidery", "screen print") and nc in norm:
            return False
    # Tokens like "Front", "360", "Spectrum 360", "Chisel-it" — not colors.
    norm_tokens = re.split(r"[\s\-_/]+", norm)
    for tok in norm_tokens:
        if tok in _NON_COLOR_TOKENS:
            return False
    return True


def extract_variant_swatches(soup: BeautifulSoup) -> list[dict]:
    """Find any element that exposes both a color label AND a variant ID
    via `data-*` attributes. This is the most authoritative color list we
    can find on most supplier sites — far more reliable than generic
    `INV_ALT_COLORS`-style stale JS arrays.

    Examples:
      SnugZ:  <div data-adjustment="GY" data-sku_adj="Granite">
      PCNA:   <li data-colorname="Black (BK)" data-variantsku="SM-6965BK">
    """
    out: list[dict] = []
    seen: set[tuple] = set()

    for el in soup.find_all(True):
        attrs = el.attrs or {}
        color_label = None
        for k in _DATA_COLOR_NAME_KEYS:
            if k in attrs and attrs[k]:
                v = attrs[k]
                if isinstance(v, list):
                    v = " ".join(v)
                v = v.strip()
                if v and len(v) <= 80:
                    color_label = v
                    break
        if not color_label:
            continue
        variant_id = None
        for k in _DATA_VARIANT_KEYS:
            if k in attrs and attrs[k]:
                v = attrs[k]
                if isinstance(v, list):
                    v = " ".join(v)
                v = v.strip()
                if v and len(v) <= 80:
                    variant_id = v
                    break
        # Filter out imprint methods masquerading as colors.
        if not _looks_like_color(color_label):
            continue
        key = (color_label.lower(), variant_id or "")
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "color_label": color_label,
            "variant_id": variant_id,
            "tag": el.name,
        })
    return out


# ---------------------------------------------------------------------------
# Hidden inputs (often hold image-array data on PHP-rendered sites)
# ---------------------------------------------------------------------------

_HIDDEN_INPUT_KEYWORDS = (
    "image", "url", "sku", "asset", "media", "color", "variant",
    "swatch", "thumbnail", "highres", "blank",
)


def extract_hidden_inputs(soup: BeautifulSoup) -> list[dict]:
    """Hidden form inputs whose id/name suggests they hold variant/image data.

    SnugZ uses `<input id="WebURLs" value="url1,url2,...">` for example.
    """
    out: list[dict] = []
    for el in soup.find_all("input", {"type": "hidden"}):
        name = (el.get("id") or el.get("name") or "").lower()
        value = el.get("value") or ""
        if not name or not value:
            continue
        if not any(k in name for k in _HIDDEN_INPUT_KEYWORDS):
            continue
        # Cap each value so a single large blob doesn't dominate the prompt.
        out.append({
            "name": el.get("id") or el.get("name"),
            "value": value[:4_000],
            "truncated": len(value) > 4_000,
        })
    return out


# ---------------------------------------------------------------------------
# Meta images
# ---------------------------------------------------------------------------

def extract_rendered_html_excerpt(soup: BeautifulSoup, base_url: str,
                                  budget: int = 25_000) -> str:
    """Return a compact, framework-agnostic excerpt of the rendered DOM.

    Strategy: strip <script>, <style>, <noscript>, <svg>, comments, then
    keep the slice of the body that has the highest density of <img>
    tags (this is almost always the product gallery on every site).

    The LLM sees raw HTML it can reason over directly when our structured
    extractors come up thin — no platform-specific parsing required.
    """
    from copy import copy
    work = copy(soup)
    for tag in work(["script", "style", "noscript", "svg", "iframe", "header",
                     "footer", "nav"]):
        tag.decompose()
    # Find the densest <img> region in the body.
    body = work.body or work
    body_html = str(body)
    if len(body_html) <= budget:
        return body_html
    # Sliding window: pick the `budget`-char slice with the most <img tags.
    step = max(1_000, budget // 10)
    best_start, best_count = 0, -1
    for start in range(0, max(1, len(body_html) - budget), step):
        window = body_html[start:start + budget]
        count = window.count("<img")
        if count > best_count:
            best_start, best_count = start, count
    return body_html[best_start:best_start + budget]


def extract_observed_image_urls(soup: BeautifulSoup, base_url: str,
                                limit: int = 200) -> list[str]:
    """Read URLs that the fetcher logged into a synthetic <script> tag
    during click-each-swatch interaction. These are URLs the page actually
    requested over the network — they're guaranteed to exist on the CDN."""
    script = soup.find(
        "script", attrs={"type": "application/x-promo-image-finder-seen"}
    )
    if not script or not script.string:
        return []
    try:
        urls = json.loads(script.string)
    except Exception:
        return []
    out = []
    seen = set()
    for u in urls:
        if not isinstance(u, str) or not u:
            continue
        if not _is_likely_product_image(u):
            continue
        if u in seen:
            continue
        seen.add(u)
        out.append(_normalize_url(urljoin(base_url, u)))
        if len(out) >= limit:
            break
    return out


def extract_meta_images(soup: BeautifulSoup, base_url: str) -> list[str]:
    urls: list[str] = []
    selectors = [
        ("property", "og:image"),
        ("name", "og:image"),
        ("name", "twitter:image"),
        ("property", "twitter:image"),
    ]
    for attr, val in selectors:
        for meta in soup.find_all("meta", attrs={attr: val}):
            content = meta.get("content")
            if content:
                urls.append(_normalize_url(urljoin(base_url, content)))
    return urls


# ---------------------------------------------------------------------------
# Top-level
# ---------------------------------------------------------------------------

def extract_all(html: str, url: str) -> dict[str, Any]:
    soup = BeautifulSoup(html, "html.parser")

    embedded_raw = extract_embedded_json(html)
    embedded = {k: _filter_to_product_subtree(v) for k, v in embedded_raw.items()}

    out = {
        "url": url,
        "page_title": (soup.title.string.strip() if soup.title and soup.title.string else "")[:200],
        "json_ld": extract_json_ld(soup),
        "embedded_json": embedded,
        "image_candidates": extract_image_candidates(soup, url),
        "color_swatches": extract_color_swatches(soup, url),
        "variant_swatches": extract_variant_swatches(soup),
        "sibling_variant_urls": extract_sibling_variant_urls(html, url),
        "hidden_inputs": extract_hidden_inputs(soup),
        "observed_image_urls": extract_observed_image_urls(soup, url),
        "meta_images": extract_meta_images(soup, url),
    }
    # Always include a rendered-HTML excerpt — it's the LLM's safety net
    # when our generic extractors come up thin on a platform we don't
    # recognise. We've removed all platform-specific extractors
    # (Hybris-encoded JSON, Salesforce color arrays, Next.js Flight chunks,
    # etc.) in favour of letting the LLM read raw HTML directly.
    out["rendered_html_excerpt"] = extract_rendered_html_excerpt(soup, url)
    return out
