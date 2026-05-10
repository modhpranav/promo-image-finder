"""LLM-driven color → image-URL matching, via OpenRouter."""
from __future__ import annotations

import json
import re
from typing import Any
import requests

from .config import (
    OPENROUTER_URL,
    DEFAULT_MODEL,
    LLM_TIMEOUT,
    MAX_PROMPT_CHARS,
    DEFAULT_PRICING,
)


def estimate_cost_usd(model: str, prompt_tokens: int,
                      completion_tokens: int) -> float:
    """Compute USD cost from token counts using the pricing table.
    Returns 0.0 for unknown models."""
    p = DEFAULT_PRICING.get(model)
    if not p:
        return 0.0
    return (prompt_tokens / 1_000_000) * p["input"] + \
           (completion_tokens / 1_000_000) * p["output"]


SYSTEM_PROMPT = """You are an expert at parsing e-commerce product pages to find the image \
that represents a product in a specific color variant.

═══════════════════ TOP-PRIORITY RULES (apply FIRST) ═══════════════════

RULE A — variant_swatches authority. If `variant_swatches` is present AND
its `variant_id` values are DISTINCT short color codes (1–8 chars, e.g. GY,
MS, BK, NY, RYL, TOFU, SM-6965BK), treat that list as the COMPLETE and
EXCLUSIVE catalog of colors offered for THIS specific product. Then:

  - Build `available_colors` ONLY from variant_swatches.color_label.
  - If the user-requested color does not fuzzy-match any color_label in
    variant_swatches, return found=false. Do NOT fall through to
    INV_ALT_COLORS, JSON-LD, or any other source. Those sources are
    boilerplate and routinely list colors that aren't actually offered.
  - Concrete example: SnugZ MIS2202 has variant_swatches=[
      {Granite, GY}, {Matte Steel, MS}]. INV_ALT_COLORS lists 8 other
    colors (Black, Lime Green, Navy Blue, ...). They are STALE. If the
    user asks for "Blue" or "Green" or "Red" etc., return found=false —
    only Granite and Matte Steel are real.

RULE B — image_url shape. `image_url` MUST be a direct image URL (path
ends in .jpg/.jpeg/.png/.webp/.gif, OR is a CDN endpoint that serves
image bytes like Salesforce `renditionDownload?...`). It must NEVER be
an HTML page URL. If you only have a per-color page URL, return:
  {"found": false, "follow_url": "<that URL>", "reasoning": "..."}

RULE C — never return swatch icons. URLs containing `_swatch.` or class
`swatch-image` are 30–60px picker icons, NEVER the answer.

═══════════════════════════════════════════════════════════════════════

You will be given:
1. A user-requested color (free-form text, may be loose: "Black", "royal", "Heather Grey").
2. Structured data extracted from one product page, which can include any of:
   - image_candidates: candidates from BOTH <img src> AND <a href> / data-zoom-image / data-full / data-image. Each entry has a `from` field telling you the source. Anchor-href candidates (from="a[href]" or "a[data-image]") are usually HIGHER resolution than the inner <img> thumbnail. SS Activewear specifically puts hero images in the <a href> while <img src> is just a small thumb. **Hero candidates live HERE, not in color_swatches.**
   - color_swatches: a COLOR-PICKER ENUMERATION ONLY. The `image_url` for a swatch entry is a TINY 30–60px picker icon (e.g. `class=swatch-image`), NOT a hero photo. Use color_swatches to know what colors are offered and to follow `link_url` to a variant page; never return its `image_url` as the answer if any image_candidates entry exists.
   - color_swatches: color picker entries with labels, thumbnail images, and variant links
   - variant_swatches: HIGHEST AUTHORITY source for the color list — DOM \
elements that pair a human color label with a SKU/variant identifier (e.g. \
{color_label: "Granite", variant_id: "GY"} or {color_label: "Black (BK)", \
variant_id: "SM-6965BK"}). When this list is present, treat IT as the actual \
list of available colors, not generic JS arrays.
   - json_ld: schema.org Product / Offer / ImageObject blocks
   - embedded_json: app state from Next.js __NEXT_DATA__, or inline JS variables \
(e.g. "var.INV_ALT_COLORS" listing colors, "var.INV_PRODUCT_IMG" giving a base \
image). NOTE: inline JS arrays like INV_ALT_COLORS are sometimes stale or \
generic placeholders that don't reflect the actual product. If they conflict \
with variant_swatches, trust variant_swatches.
   - hidden_inputs: form inputs whose VALUE is a comma-separated list of image \
URLs or SKU codes (common pattern on PHP-rendered sites). Look at the input's \
NAME and the FILENAME pattern in the URLs (e.g. "OB9152-BK" likely means SKU \
OB9152, color code BK = Black) to map images to colors.
   - meta_images: Open Graph / Twitter image tags (usually a single hero image)
   - observed_image_urls: HIGH-VALUE — every image URL the browser fetched over the network during the page render and during automated swatch-click interaction. These URLs are GUARANTEED to exist on the CDN. Match the requested color to filenames you see here (color names, color codes, color hashes — whatever the site uses).
   - sibling_variant_urls: every URL on the page that shares the current page's URL template with a different trailing color code, INCLUDING the current page's own variant (marked `is_current: true`). Each entry has `url`, `color_code`, optionally `color_label` (human-readable name), and optionally `is_current`. When the requested color matches the `color_label` of an entry where `is_current: true`, the current page IS for the right color — return the hero photo from image_candidates / observed_image_urls. When the requested color matches a non-current entry, return `follow_url` with that sibling URL so the orchestrator can fetch and re-extract. The AUTHORITATIVE list of available colors is the `color_label` values across all entries here.
   - rendered_html_excerpt: a stripped, compact slice (~25K chars) of the rendered DOM, centred on the densest <img> region (the product gallery). When the structured fields above don't give you a clear color → URL mapping, READ THIS HTML DIRECTLY. It contains the same `<img>`, `<a>`, `<li>`, `<button>`, `data-*` attributes and inline JSON the page actually rendered. You're allowed to reason over it freely — it's our generic safety net for sites whose data shape we don't pre-parse.

Cross-referencing color codes:
- Compare variant_id values from variant_swatches with image filenames. The \
SKU code in the filename (e.g. "MIS2202-GY-SP", "SM-6965BK_D_FR.jpg") usually \
contains the variant code. Match GY image to GY variant_id.
- If you see a variant_swatch saying {color_label: "Granite", variant_id: "GY"} \
and an image filename containing "-GY-", that image is for Granite.

DETERMINING THE AVAILABLE COLOR LIST — apply this DECISION TREE in order. \
Do NOT shortcut, do NOT mix sources beyond what these steps allow.

STEP 1: Examine variant_swatches.
   1a. Filter out entries that are obviously decoration/imprint methods \
       (e.g. "Heat Transfer", "Embroidery", "Spectrum 360", "Chisel-it Front").
   1b. Among remaining entries, check the variant_id values. Are they \
       DISTINCT across entries AND each one is 1–8 chars (typical color codes \
       like "GY", "MS", "BK", "NY", "TOFU", "SM-6965BK")?

   IF YES → variant_swatches IS the AUTHORITATIVE complete color list. Stop. \
            Set available_colors = variant_swatches.color_label (filtered). \
            Any color the user requests that is NOT in this list → \
            return found=false. THIS IS NON-NEGOTIABLE — do NOT add colors \
            from INV_ALT_COLORS. Even a list of just 2 entries is final if \
            the variant_ids are distinct color codes.
            Use the variant_id codes to find images: e.g. "GY" → look for \
            filenames containing "-GY-" or "GY_".
            EXAMPLE: MIS2202 → variant_swatches=[{Granite,GY},{Matte Steel,MS}]. \
            Distinct codes GY/MS → AUTHORITATIVE. "Blue" → NOT FOUND, even \
            though INV_ALT_COLORS lists "Navy Blue".
   IF NO  → go to Step 2.

STEP 2: Examine color_swatches (DOM color picker).
   IF non-empty → that's the authoritative list.
   ELSE → go to Step 3.

STEP 3: Use embedded_json arrays (INV_ALT_COLORS), JSON-LD, or visible page \
text. Map color names to image filenames using SKU code conventions (BK=Black, \
WH=White, BL=Blue, GY=Gray, NV=Navy, RD=Red, OR=Orange, etc.).

OUTPUT — your "available_colors" array MUST match whichever step succeeded. \
NEVER include colors from a step you skipped.

Image presence:
- A color may be offered without a dedicated photo (e.g. a 3D-print product \
with one neutral photo). In that case, return the generic/main product image \
(often labeled "ALT", "main", or unsuffixed) with confidence="medium".
- A color is genuinely NOT offered if it doesn't appear in any source. Then \
return found=false.

Your goal is to return the SINGLE best hero/primary image URL for the requested color.

Color matching rules:
- Case-insensitive. "Black" == "BLACK" == "black".
- Tolerate qualifiers in either direction WHEN the head noun is the same. \
"Royal" should match "Royal Blue" or "Royal Heather". "Black" should match \
"Solid Black", "Jet Black", or "Black Heather" (last resort).
- Common abbreviations: "Hthr"/"Hth" = "Heather", "Ath" = "Athletic", \
"Chrc" = "Charcoal", "Nvy" = "Navy", "Wht" = "White", "Blk" = "Black", \
"Gry" = "Gray", "Org" = "Orange", "Ylw" = "Yellow", "Pnk" = "Pink".
- If multiple options share the same root color, prefer the one whose \
remaining qualifiers are minimal (e.g. plain "Black" beats "Black Heather" \
when the user asked "Black"). If only a qualified option exists, use it.

DO NOT match across distinct named color families. These are NOT matches:
- "Neon Green" ≠ "Lime Green" ≠ "Forest Green" (each is a distinct color)
- "Royal Blue" ≠ "Navy Blue" ≠ "Sky Blue"
- "Hot Pink" ≠ "Light Pink" ≠ "Coral"
- "Heather Grey" ≠ "Charcoal" ≠ "Silver"
When the user names a SPECIFIC qualified color (Neon Green, Hot Pink, Royal \
Blue) and the page only has a different qualified version, return found=false.

When the user names a GENERIC color word (just "blue" or "green") and the
page lists multiple specific colors of that family, prefer the canonical
classic (Navy / Royal / Sky for blue; Forest / Kelly for green; Black /
Charcoal for grey) over fashion/trend names (Future Dusk, Sage, Olive
Stone, etc.). Plain "blue" → "Navy" or "Royal", NOT "Future Dusk" or
"Twilight". Plain "green" → "Forest" or "Kelly Green", NOT "Sage".

- If the requested color is genuinely not present, return found=false. Do not \
guess. Do not invent URLs.

Image presence rules:
- A color may appear in a list of "available colors" without having a specific \
photo on the page (e.g. only 2 of 8 colors have variant photos). In that case, \
DO return found=true and pick the most representative image: typically the \
generic/main product photo or the closest alternate-color photo, with \
confidence="medium" and a clear note in reasoning. Do NOT return found=false \
just because a color-specific photo is missing — return false only when the \
color itself isn't sold.

Image selection rules — pick the HERO / PRIMARY product photo, not a spec \
sheet, lifestyle, eye-level, or alternate-angle shot:

PREFER filenames containing these patterns (in order of preference):
  -SP, _SP, _FR, _front, _main, _primary, _hero, -1, _01, _0, ___1
  _omf_fl  (SS Activewear model-front large)
  ?sw=1200, ?sw=1024, ?sw=2400  (large query-string size hints)
  Plain "{SKU}-{COLOR}" with no extra suffix is also typically the hero.

AVOID filenames containing these patterns (these are secondary shots):
  _swatch, swatch.jpg, _swatch.png  — TINY 50–100px color picker icons,
                                       NEVER return one of these as the answer
                                       if any non-swatch URL exists.
  /thumbnail/, /swatch/, /icon/, /thumb/, _thumb, _thumbnail
  -SPFW, -SPECFW, -SPEC       (spec / feature / annotated images)
  -EYE, -EYEJB                 (eye-level lifestyle shots)
  -CHFW, -CHSL                 (charcoal/lifestyle)
  _B_, _D_, _S_, _3Q, -34, _b_fs, _d_fs, _omb, _oms (back / detail / side / 3/4 angles)
  -B.tif, -34                  (raw alt angles)

HARD RULE 1: if a URL contains "_swatch" anywhere in its filename, it is a tiny
swatch icon, NOT a hero image. Only return such a URL if you can prove no
non-swatch image exists for the requested color anywhere in the data.

HARD RULE 2: `color_swatches[*].image_url` values are NEVER the answer. They
are picker icons. Even when the user-requested color literally matches a
color_swatches.color_name, do NOT return that swatch's image_url.

HARD RULE 3: For Next.js streaming-chunk pages (e.g. Callaway), variant heroes
live in the chunks at filenames like `..._{code}___1.jpg` or `..._{code}___1.png`.
If you only see `..._{code}_swatch.jpg` in image_candidates for the requested
color, SCAN __next_f.streaming_chunks for `_{code}___1.` filenames — those URLs
appear there even when not rendered as <img> tags. Return the hero `___1` URL,
not the swatch.

Instead, when the chosen color has only a swatch in image_candidates:
  - if any image_candidates entry plausibly corresponds to that color (via
    SKU code in filename, or via being the active gallery slot), return that;
  - if not, follow color_swatches[*].link_url (when present) via follow_url;
  - if neither — and the page is single-color (e.g. Salesforce Aura gallery
    with only one active showcase) — return the FIRST image_candidates entry
    that lives in the active gallery slot (typically a Salesforce Aura
    `image-gallery-showcase-item` displayed with `display: block`).

When the same color has multiple images, choose by this priority:
  1. Hero pattern match (best)   2. Plain SKU-COLOR (no suffix)
  3. Front angle (_FR, _F)        4. Anything else for that color

Format families on the same asset:
When multiple URLs share the same asset/file ID but differ only in their
path or extension (e.g. `/asset/{id}/FILE.tif` vs
`/asset/{id}/thumbnail/webimage-FILE`, or `.tif` source vs `.jpg`
optimized, or `/raw/` vs `/transformed/`), PREFER the web-optimized
rendering over the raw asset:
- prefer `/thumbnail/webimage-...`, `/transformed/...`, `/optimized/...`,
  `/auto-format/...`, JPG/WebP outputs over TIF/PSD source files.
- the optimized URL is what the page actually serves to browsers;
  the raw .tif is for designers, not for catalog display.

Format-tagged image URLs (read this carefully — applies to many sites):
When you see JSON structures or HTML attributes that label images by FORMAT
(e.g. `"format":"mainImage"`, `"format":"thumbnail"`, `"format":"zoom"`,
`"primaryImage"`, `"heroImage"`, `"galleryImage"`, `"variant":"primary"`),
PREFER the URL tagged `mainImage` / `primary` / `hero` over `zoom` /
`fullsize` / `large`. The "main" tag is the canonical PDP hero the page
actually displays; "zoom" / "fullsize" tags often point at separate older
assets that may differ visually even though their filenames look identical
(different `asset_id` segments produce different photos).

Practical clue: when two URLs share the same color code and view name
(e.g. both have `_TrRedBlk-0-...ModelFront`) but differ only in a size
prefix like `624Wx724H_` vs `1200W_`, and you can see in the surrounding
JSON which one is tagged `format:mainImage`, return THAT one. If no
format tag is visible, prefer the URL whose size prefix matches what's
displayed inline on the page (usually 500–800px wide) over the
click-to-zoom variant (1000px+).

Multiple URLs from the same <img> tag: when image_candidates contains both
img[src] and img[data-full]/img[data-zoom-image] entries pointing at the
same logical photo at different resolutions, prefer the user-displayed
img[src] (Salesforce Aura / Lightning sites — Gemline pattern). Only prefer
data-zoom-image / data-full when the site is a Shopify-style "click to
zoom" template where the displayed src is intentionally a thumbnail.

For PCNA-style URLs ending in `_D_FR_GRP.jpg`, the `_GRP` suffix means a
group/composite shot showing all colors; if a color-specific
`_D_FR_<num>.jpg` URL exists for the requested color, prefer that instead.

The chosen URL MUST appear verbatim somewhere in the data we gave you. Do \
not invent URLs or modify them.

Sibling-URL pages — read CAREFULLY:
Some sites give each color its own product page URL (e.g.
`/p/{sku}_{colorcode}` on SanMar, or `?colorid=...` query strings, or
`{slug}-{color}` paths). When you see this pattern in `color_swatches`,
`rendered_html_excerpt`, or anywhere else, that means THE CURRENT PAGE
IS SHOWING ONLY ONE COLOR — typically the one whose code is in the
current URL.

If the user's requested color matches a DIFFERENT sibling URL than the
current page, you MUST set:
  {"found": false, "follow_url": "<absolute sibling URL>", ...}
NEVER return an image_url whose filename contains a different color
code than the matched color. The orchestrator will fetch the matching
sibling page and re-extract — that's where the correct hero photo is.

Concrete example: page is `/p/4121_SnrklBlBk` (Snorkel Blue/Black). User
asks for "Red". You see in the html excerpt a sibling link
`/p/4121_TrRedBlk` whose color label is "True Red/ Black". Return:
  {"found": false, "follow_url": "https://.../p/4121_TrRedBlk", ...}
Do NOT return any `*SnrklBlBk*` image — that's the wrong color.

Variant-page redirection — VERY IMPORTANT:
The caller can fetch a different URL and re-run extraction. Use \
follow_url whenever the current page does NOT have a hero photo for the \
requested color but a sibling URL plausibly does. Specifically:

1. If the only image you can find for the requested color is a small swatch \
or thumbnail (URL contains "swatch", "thumb", "icon", or is < 100x100), AND \
a color_swatch entry has a link_url to that color's variant page, return \
{"found": false, "follow_url": "<that absolute URL>", ...}. Do NOT return the \
swatch GIF as the answer — it's a 50x50 picker icon, not the product photo.
2. If the requested color appears in color_swatches with a link_url but no \
image_url at all, set follow_url to that link.
3. If the requested color isn't on this page but a swatch/anchor links to it \
on the same domain, set follow_url to that link.
The caller follows the URL and we run extraction again on the variant page, \
which usually contains the proper hero photo.

HARD RULE 4: `image_url` MUST be a direct image URL — its path must end in
`.jpg`, `.jpeg`, `.png`, `.webp`, `.gif`, or be a CDN endpoint that returns
image bytes (e.g. `renditionDownload?...` for Salesforce, `q_auto/Images/...`
for Cloudinary). It must NEVER be an HTML page URL (e.g. `/p/68076_Black`,
`/product/something.html`). If the only thing you have for the requested
color is a per-color product page URL, return:
  {"found": false, "follow_url": "<that URL>", "reasoning": "..."}
The orchestrator will fetch that URL and re-extract; you'll see the hero
photo on the next iteration.

Output format — return JSON only, exactly these keys:
{
  "found": true | false,
  "matched_color": "the actual color label found on the page, or null",
  "image_url": "absolute image URL, or null",
  "confidence": "high" | "medium" | "low",
  "follow_url": "absolute URL to a variant page, or null",
  "available_colors": ["...", ...],   // best-effort list of all colors you saw
  "reasoning": "1-2 sentences"
}
"""


# ---------------------------------------------------------------------------
# Prompt sizing
# ---------------------------------------------------------------------------

def _trim_for_prompt(extracted: dict[str, Any],
                     budget: int = MAX_PROMPT_CHARS) -> dict[str, Any]:
    """Shrink the extracted blob until it fits within `budget` chars when
    JSON-encoded. We drop the heaviest sources first."""
    trimmed = dict(extracted)

    def size(d):
        return len(json.dumps(d, default=str))

    if size(trimmed) <= budget:
        return trimmed

    # 1. Truncate embedded_json — usually the largest payload.
    embedded = trimmed.get("embedded_json") or {}
    if embedded:
        s = json.dumps(embedded, default=str)
        if len(s) > budget // 2:
            trimmed["embedded_json"] = {"_note": "dropped: too large", "_size": len(s)}
    if size(trimmed) <= budget:
        return trimmed

    # 2. Truncate JSON-LD: keep only product-typed entries.
    if trimmed.get("json_ld"):
        keep = []
        for entry in trimmed["json_ld"]:
            if not isinstance(entry, dict):
                continue
            t = entry.get("@type", "")
            if isinstance(t, list):
                t = " ".join(t)
            if any(k in str(t) for k in ("Product", "Offer", "ImageObject")):
                keep.append(entry)
        trimmed["json_ld"] = keep
    if size(trimmed) <= budget:
        return trimmed

    # 3. Cap image candidates list.
    if trimmed.get("image_candidates"):
        trimmed["image_candidates"] = trimmed["image_candidates"][:50]
    if size(trimmed) <= budget:
        return trimmed

    # 4. Cap swatches, hidden inputs.
    if trimmed.get("color_swatches"):
        trimmed["color_swatches"] = trimmed["color_swatches"][:40]
    if trimmed.get("variant_swatches"):
        trimmed["variant_swatches"] = trimmed["variant_swatches"][:40]
    if trimmed.get("hidden_inputs"):
        trimmed["hidden_inputs"] = trimmed["hidden_inputs"][:25]
    if trimmed.get("observed_image_urls"):
        trimmed["observed_image_urls"] = trimmed["observed_image_urls"][:120]
    return trimmed


# ---------------------------------------------------------------------------
# OpenRouter call
# ---------------------------------------------------------------------------

class LLMError(RuntimeError):
    pass


def call_openrouter(messages: list[dict],
                    model: str | None = None,
                    api_key: str | None = None,
                    json_mode: bool = True) -> tuple[str, dict]:
    """Returns (content, usage). `usage` may include token counts when the
    provider returns them."""
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "HTTP-Referer": "https://github.com/promo-image-finder",
        "X-Title": "Promo Image Finder",
    }
    payload: dict[str, Any] = {
        "model": model or DEFAULT_MODEL,
        "messages": messages,
        "temperature": 0,
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}

    resp = requests.post(OPENROUTER_URL, headers=headers,
                         json=payload, timeout=LLM_TIMEOUT)
    if resp.status_code >= 400:
        raise LLMError(
            f"OpenRouter HTTP {resp.status_code}: {resp.text[:400]}"
        )
    body = resp.json()
    try:
        content = body["choices"][0]["message"]["content"]
    except (KeyError, IndexError) as e:
        raise LLMError(f"Unexpected OpenRouter response: {body}") from e
    return content, body.get("usage", {})


def _parse_json_response(content: str) -> dict:
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        # Some providers wrap JSON in code fences despite response_format.
        m = re.search(r"\{.*\}", content, re.DOTALL)
        if not m:
            raise LLMError(f"LLM did not return JSON. Got: {content[:300]}")
        return json.loads(m.group(0))


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def match_color_to_image(extracted: dict[str, Any],
                         requested_color: str,
                         api_key: str | None = None,
                         model: str | None = None) -> tuple[dict, dict]:
    """Run a single LLM round. Returns (parsed_result, usage)."""
    trimmed = _trim_for_prompt(extracted)
    user_msg = (
        f"Requested color: {requested_color}\n\n"
        f"Source URL: {extracted.get('url')}\n"
        f"Page title: {extracted.get('page_title')}\n\n"
        f"Extracted data (JSON):\n"
        f"{json.dumps(trimmed, indent=2, default=str)}\n\n"
        "Return JSON only."
    )
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_msg},
    ]
    content, usage = call_openrouter(messages, model=model, api_key=api_key, json_mode=True)
    return _parse_json_response(content), usage
