"""CLI entry point and orchestration.

Pipeline:
    fetch  ->  extract  ->  LLM match  ->  (optional) follow variant URL
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from typing import Any
from urllib.parse import urlparse

from .config import MAX_FOLLOW_HOPS, DEFAULT_MODEL, OPENROUTER_API_KEY
from .fetcher import fetch_page, FetchError
from .extractor import extract_all
from .matcher import match_color_to_image, LLMError, estimate_cost_usd


def _same_domain(a: str, b: str) -> bool:
    return urlparse(a).netloc.lower() == urlparse(b).netloc.lower()


def find_image(product_url: str,
               item_color: str,
               model: str | None = None,
               api_key: str | None = None,
               debug: bool = False) -> dict[str, Any]:
    """Run the full pipeline. Always returns a dict with at least:
        found, image_url, error (if any)
    """
    started = time.time()

    def log(msg: str) -> None:
        if debug:
            print(f"  [{time.time()-started:5.1f}s] {msg}", file=sys.stderr)

    visited: set[str] = set()
    current_url = product_url
    last_result: dict[str, Any] = {}
    used_model = model or DEFAULT_MODEL
    used_api_key = api_key or OPENROUTER_API_KEY
    total_usage: dict[str, Any] = {"prompt_tokens": 0, "completion_tokens": 0,
                                   "total_tokens": 0, "calls": 0}
    hop_timings: list[dict[str, Any]] = []

    for hop in range(MAX_FOLLOW_HOPS):
        if current_url in visited:
            break
        visited.add(current_url)
        hop_t0 = time.time()

        # 1. Fetch
        log(f"hop {hop+1}: fetching {current_url}")
        fetch_t0 = time.time()
        try:
            html, method = fetch_page(current_url)
        except FetchError as e:
            return {"found": False, "image_url": None,
                    "error": f"Fetch failed: {e}",
                    "_elapsed_seconds": round(time.time()-started, 2)}
        except Exception as e:
            return {"found": False, "image_url": None,
                    "error": f"Could not load product URL ({type(e).__name__}: {e})",
                    "_elapsed_seconds": round(time.time()-started, 2)}
        fetch_elapsed = time.time() - fetch_t0
        log(f"  fetched via {method}, {len(html):,} chars ({fetch_elapsed:.1f}s)")

        # 2. Extract
        extract_t0 = time.time()
        try:
            extracted = extract_all(html, current_url)
        except Exception as e:
            return {"found": False, "image_url": None,
                    "error": f"Failed to parse page: {e}",
                    "_elapsed_seconds": round(time.time()-started, 2)}
        extract_elapsed = time.time() - extract_t0
        log(f"  candidates: {len(extracted['image_candidates'])} images, "
            f"{len(extracted['color_swatches'])} swatches, "
            f"{len(extracted['json_ld'])} JSON-LD blocks "
            f"({extract_elapsed:.1f}s)")

        if not extracted["image_candidates"] and not extracted["color_swatches"] \
                and not extracted["json_ld"]:
            return {"found": False, "image_url": None,
                    "error": "Could not extract any product data from the page. "
                             "It may be empty, blocked, or behind authentication."}

        # 3. LLM match
        log(f"  calling LLM for color {item_color!r}")
        llm_t0 = time.time()
        try:
            result, usage = match_color_to_image(extracted, item_color, model=model, api_key=used_api_key)
        except LLMError as e:
            return {"found": False, "image_url": None,
                    "error": f"LLM call failed: {e}",
                    "_elapsed_seconds": round(time.time()-started, 2)}
        llm_elapsed = time.time() - llm_t0

        # Track usage
        for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
            total_usage[k] += usage.get(k) or 0
        total_usage["calls"] += 1
        log(f"  LLM verdict: found={result.get('found')} "
            f"color={result.get('matched_color')!r} "
            f"confidence={result.get('confidence')} "
            f"({llm_elapsed:.1f}s, {usage.get('total_tokens', 0)} tok)")

        hop_timings.append({
            "hop": hop + 1,
            "url": current_url,
            "fetch_seconds": round(fetch_elapsed, 2),
            "extract_seconds": round(extract_elapsed, 2),
            "llm_seconds": round(llm_elapsed, 2),
            "total_seconds": round(time.time() - hop_t0, 2),
            "tokens": usage.get("total_tokens", 0),
        })

        last_result = result
        last_result["_model"] = used_model
        last_result["_usage"] = total_usage
        last_result["_hops"] = hop + 1
        last_result["_hop_timings"] = hop_timings
        last_result["_fetched_url"] = current_url
        last_result["_elapsed_seconds"] = round(time.time() - started, 2)
        last_result["_cost_usd"] = round(estimate_cost_usd(
            used_model, # type: ignore
            total_usage["prompt_tokens"],
            total_usage["completion_tokens"],
        ), 6)

        # Sanity check: image_url must look like an image, not a product
        # page URL. If the LLM returned a page URL in image_url, treat it
        # as a follow_url instead (only on the first hop, to avoid loops).
        img_url = result.get("image_url") or ""
        img_low = img_url.lower()
        looks_like_image = bool(img_url) and (
            any(img_low.split("?", 1)[0].endswith(ext)
                for ext in (".jpg", ".jpeg", ".png", ".webp", ".gif"))
            or "renditionDownload" in img_url
            or "/Images/" in img_url
            or "/image/" in img_low
            or "/media/" in img_low
        )
        # Hard reject: swatch / picker icons. These are 30–60 px and never
        # the actual hero photo. If the LLM gave us one, it's wrong; try
        # the variant URL instead.
        looks_like_swatch = bool(img_url) and (
            "_swatch." in img_low
            or "/swatch/" in img_low
            or img_low.endswith("_swatch.jpg")
            or img_low.endswith("_swatch.png")
            or img_low.endswith("_swatch.gif")
            or "_thumb_" in img_low
            # SanMar swatch GIFs end with `_swatch.gif` after a long path
            # but their picker icons live under `/medias/` with `50W_` prefix
            # and `.gif` extension — flag those too.
            or (img_low.endswith(".gif") and "50w_" in img_low)
        )
        if result.get("found") and img_url and (not looks_like_image or looks_like_swatch) \
                and hop + 1 < MAX_FOLLOW_HOPS:
            # Prefer the LLM's `follow_url` if it gave one; otherwise try
            # the variant URL from encoded_variant_json or color_swatches
            # that matches the matched_color.
            target = result.get("follow_url")
            if not target:
                # Look up the matched color in the extracted data and find
                # its variant page URL.
                matched = (result.get("matched_color") or "").lower()
                for v in (extracted.get("encoded_variant_json") or []):
                    label = (v.get("color_label") or "").lower()
                    if label and (label == matched or label in matched or matched in label):
                        target = v.get("url")
                        break
                if not target:
                    for s in (extracted.get("color_swatches") or []):
                        if (s.get("color_name") or "").lower() == matched and s.get("link_url"):
                            target = s["link_url"]
                            break
            if target and _same_domain(target, product_url) and target not in visited:
                why = "swatch icon" if looks_like_swatch else "page URL"
                log(f"  image_url is a {why} — following variant: {target}")
                current_url = target
                continue
            # If we can't follow, fall through and accept the imperfect URL.

        if result.get("found") and looks_like_image and not looks_like_swatch:
            return last_result

        follow = result.get("follow_url")
        if follow and _same_domain(follow, product_url) and follow not in visited:
            log(f"  following variant URL: {follow}")
            current_url = follow
            continue

        # Nothing more to try.
        if not result.get("found"):
            available = result.get("available_colors") or []
            reason = result.get("reasoning") or ""
            err = (
                f"Color {item_color!r} not found on this product page. "
                + (f"Available colors: {', '.join(available[:20])}. " if available else "")
                + (reason if reason else "")
            )
            last_result["error"] = err.strip()
        return last_result

    return last_result or {"found": False, "image_url": None,
                           "error": "Exhausted retry attempts."}


# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="promo-image-finder",
        description="Find the hero image URL for a specific color variant of a "
                    "product on a supplier site.",
    )
    parser.add_argument("--url", required=True, help="Product URL")
    parser.add_argument("--color", required=True, help="Desired color name")
    parser.add_argument("--model", default=None,
                        help="Override LLM model (default: google/gemini-2.5-flash)")
    parser.add_argument("--api-key", default=None,
                        help="Override LLM API key (default: read from environment variable OPENROUTER_API_KEY)")
    parser.add_argument("--json", action="store_true",
                        help="Print the full result object as JSON")
    parser.add_argument("--debug", action="store_true",
                        help="Print pipeline diagnostics to stderr")
    args = parser.parse_args(argv)

    result = find_image(args.url, args.color, model=args.model, api_key=args.api_key, debug=args.debug)

    if args.json:
        print(json.dumps(result, indent=2, default=str))
        return 0 if result.get("found") else 1

    if result.get("found") and result.get("image_url"):
        print(result["image_url"])
        return 0

    msg = result.get("error") or result.get("reasoning") or "Image not found."
    print(f"Error: {msg}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
