#!/usr/bin/env python3
"""Run test cases and verify exact image URLs returned.

Usage:
    python run_test_cases.py            # run all
    python run_test_cases.py snugz      # run cases whose label matches "snugz"
"""
from __future__ import annotations

import json
import sys
import time

from promo_image_finder.cli import find_image


# Format: (label, url, color, expected_found, expected_image_url)
# expected_image_url = None means color is not available (expected_found=False)
TEST_CASES = [
    # ──────────────────────────────────────────────────────────────────────────
    # SnugZ USA
    # ──────────────────────────────────────────────────────────────────────────
    (
        "snugz/bc22702-blue",
        "https://snugzusa.com/product/bc22702",
        "blue",
        True,
        "https://media.snugzusa.com/asset/a0d5553c-4392-406b-8cdc-ad37c50e1173/thumbnail/webimage-BC22702-NV-SP",
    ),
    (
        "snugz/bc22702-pink",
        "https://snugzusa.com/product/bc22702",
        "pink",
        False,
        None,
    ),
    (
        "snugz/mis2202-blue",
        "https://snugzusa.com/product/mis2202",
        "blue",
        False,
        None,
    ),
    (
        "snugz/mis2202-granite",
        "https://snugzusa.com/product/mis2202",
        "granite",
        True,
        "https://media.snugzusa.com/asset/827df56a-1e37-4b9c-afb2-9c4f290e14cc/thumbnail/webimage-MIS2202-GY-SP",
    ),
    (
        "snugz/ob9152-black",
        "https://snugzusa.com/product/ob9152",
        "black",
        True,
        "https://media.snugzusa.com/asset/c6b5a285-b765-44ae-842e-15e089cfd950/thumbnail/webimage-OB9152-BK",
    ),
    (
        "snugz/ob9152-neon",
        "https://snugzusa.com/product/ob9152",
        "Neon Green",
        False,
        None,
    ),
    

    # ──────────────────────────────────────────────────────────────────────────
    # PCNA
    # ──────────────────────────────────────────────────────────────────────────
    (
        "pcna/cooler-black",
        "https://www.pcna.com/en-us/product/20-can-backpack-cooler-4200-21",
        "black",
        True,
        "https://assets.pcna.com/q_auto/Images/4200-21BK_D_FR_GRP.jpg",
    ),
    (
        "pcna/cooler-green",
        "https://www.pcna.com/en-us/product/20-can-backpack-cooler-4200-21",
        "green",
        False,
        None,
    ),
    (
        "pcna/elvin-blue",
        "https://www.pcna.com/en-us/product/elvin-28oz-recycled-stainless-flip-straw-bottle-sm-6965",
        "blue",
        True,
        "https://assets.pcna.com/q_auto/Images/SM-6965NY_D_FR.jpg",
    ),
    (
        "pcna/elvin-dusk",
        "https://www.pcna.com/en-us/product/elvin-28oz-recycled-stainless-flip-straw-bottle-sm-6965",
        "dusk",
        True,
        "https://assets.pcna.com/q_auto/Images/SM-6965FD_D_FR.jpg",
    ),
    (
        "pcna/elvin-yellow",
        "https://www.pcna.com/en-us/product/elvin-28oz-recycled-stainless-flip-straw-bottle-sm-6965",
        "yellow",
        False,
        None,
    ),
    (
        "pcna/bluetoothspeaker-black",
        "https://www.pcna.com/en-us/product/clip-clap-2-bluetooth-speaker-7197-64",
        "black",
        True,
        "https://assets.pcna.com/q_auto/Images/7197-64BK_D_FR.jpg",
    ),
    (
        "pcna/bluetoothspeaker-blue",
        "https://www.pcna.com/en-us/product/clip-clap-2-bluetooth-speaker-7197-64",
        "blue",
        True,
        "https://assets.pcna.com/q_auto/Images/7197-64RYL_D_FR.jpg",
    ),
    (
        "pcna/bluetoothspeaker-pink",
        "https://www.pcna.com/en-us/product/clip-clap-2-bluetooth-speaker-7197-64",
        "pink",
        False,
        None,
    ),

    # ──────────────────────────────────────────────────────────────────────────
    # Outdoor Cap
    # ──────────────────────────────────────────────────────────────────────────
    (
        "outdoorcap/oc771c-blk",
        "https://promo.outdoorcap.com/oc771c",
        "black",
        True,
        "https://promo.outdoorcap.com/media/catalog/product/2/0/2000_cap-oc771c_black-black_02.jpg?quality=80&bg-color=255,255,255&fit=bounds&height=200&width=222&canvas=222:200",
    ),
    (
        "outdoorcap/oc771c-navy",
        "https://promo.outdoorcap.com/oc771c",
        "navy",
        True,
        "https://promo.outdoorcap.com/media/catalog/product/d/e/deco_2000_cap-oc771c_navy-white_02.jpg?width=1200&height=&canvas=1200,&quality=80&bg-color=255,255,255&fit=bounds",
    ),
    (
        "outdoorcap/gwt111-green",
        "https://promo.outdoorcap.com/gwt-111",
        "green",
        True,
        "https://promo.outdoorcap.com/media/catalog/product/g/w/gwt-111_dark-green_02.jpg?quality=80&bg-color=255,255,255&fit=bounds&height=200&width=222&canvas=222:200",
    ),
    (
        "outdoorcap/gwt111-orange",
        "https://promo.outdoorcap.com/gwt-111",
        "orange",
        True,
        "https://promo.outdoorcap.com/media/catalog/product/g/w/gwt-111_orange_02.jpg?quality=80&bg-color=255,255,255&fit=bounds&height=200&width=222&canvas=222:200",
    ),
    (
        "outdoorcap/usa011-grey",
        "https://promo.outdoorcap.com/usa-011",
        "grey",
        True,
        "https://promo.outdoorcap.com/media/catalog/product/u/s/usa-011_kryptek-inferno-dark-grey_02_1.jpg?width=1200&height=&canvas=1200,&quality=80&bg-color=255,255,255&fit=bounds",
    ),
    (
        "outdoorcap/usa011-pink",
        "https://promo.outdoorcap.com/usa-011",
        "pink",
        False,
        None,
    ),

    # ──────────────────────────────────────────────────────────────────────────
    # SanMar
    # ──────────────────────────────────────────────────────────────────────────
    (
        "sanmar/68076-pink",
        "https://www.sanmar.com/p/68076_GreyHthr",
        "pink",
        True,
        "https://cdnp.sanmar.com/medias/sys_master/images/h0c/haa/31468520636446/624Wx724H_68076_StonePink-0-TMA46371StonePinkModelFront/624Wx724H-68076-StonePink-0-TMA46371StonePinkModelFront.jpg",
    ),
    (
        "sanmar/68076-peach",
        "https://www.sanmar.com/p/68076_GreyHthr",
        "peach",
        False,
        None,
    ),
    (
        "sanmar/20078-black",
        "https://www.sanmar.com/p/20078_GreyHthr",
        "black",
        True,
        "https://cdnp.sanmar.com/medias/sys_master/images/h49/h91/30951530987550/624Wx724H_20078_Black-0-TM1WW003BlackModelFront2/624Wx724H-20078-Black-0-TM1WW003BlackModelFront2.jpg",
    ),
    (
        "sanmar/4121-peach",
        "https://www.sanmar.com/p/4121_SnrklBlBk",
        "peach",
        False,
        None,
    ),
    (
        "sanmar/20078-red",
        "https://www.sanmar.com/p/4121_SnrklBlBk",
        "red",
        True,
        "https://cdnp.sanmar.com/medias/sys_master/images/h5c/h4c/30947747692574/624Wx724H_4121_TrRedBlk-0-J304TrRedBlkModelFront/624Wx724H-4121-TrRedBlk-0-J304TrRedBlkModelFront.jpg",
    ),

    # ──────────────────────────────────────────────────────────────────────────
    # Hit Promotional Products
    # ──────────────────────────────────────────────────────────────────────────
    (
        "hitpromo/wise-red",
        "https://www.hitpromo.net/product/show/279/wise-guise-webcam-cover/LIM",
        "red",
        True,
        "https://www.hitpromo.net/imageManager/show/100/279_RED_Padprint.jpg",
    ),
    (
        "hitpromo/wise-pink",
        "https://www.hitpromo.net/product/show/279/wise-guise-webcam-cover/LIM",
        "pink",
        False,
        None,
    ),
    (
        "hitpromo/soundzone-blue",
        "https://www.hitpromo.net/product/show/26511/sound-zone-tws-anc-earbuds-set",
        "blue",
        True,
        "https://www.hitpromo.net/imageManager/show/100/26511_WHTBLU_Silkscreen.jpg",
    ),
    (
        "hitpromo/soundzone-pink",
        "https://www.hitpromo.net/product/show/26511/sound-zone-tws-anc-earbuds-set",
        "pink",
        False,
        None,
    ),
]


def run_one(label: str, url: str, color: str, expected_found: bool, expected_url: str | None) -> dict:
    t0 = time.time()
    try:
        result = find_image(url, color, debug=False)
    except Exception as e:
        return {
            "label": label, "url": url, "color": color,
            "expected_found": expected_found,
            "expected_url": expected_url,
            "ok": False,
            "fail_reason": f"{type(e).__name__}: {e}",
            "elapsed": round(time.time() - t0, 1),
        }

    elapsed = round(time.time() - t0, 1)
    found = bool(result.get("found"))
    image_url = result.get("image_url") or ""
    usage = result.get("_usage", {})

    # ── Pass/fail logic ───────────────────────────────────────────────────────
    fail_reason = None

    if not expected_found:
        # We expect color NOT to exist
        if found:
            fail_reason = f"expected not-found but got image_url={image_url!r}"
    else:
        # We expect a specific exact URL
        if not found:
            fail_reason = f"expected found=True but got error: {result.get('error')}"
        elif image_url != expected_url:
            fail_reason = (
                f"wrong URL returned\n"
                f"          expected : {expected_url}\n"
                f"          got      : {image_url}"
            )

    ok = fail_reason is None

    return {
        "label": label,
        "url": url,
        "color": color,
        "ok": ok,
        "fail_reason": fail_reason,
        "expected_found": expected_found,
        "expected_url": expected_url,
        "found": found,
        "image_url": image_url,
        "matched_color": result.get("matched_color"),
        "confidence": result.get("confidence"),
        "available_colors": result.get("available_colors"),
        "error": result.get("error"),
        "elapsed": elapsed,
        "tokens": usage.get("total_tokens"),
        "prompt_tokens": usage.get("prompt_tokens"),
        "completion_tokens": usage.get("completion_tokens"),
        "llm_calls": usage.get("calls"),
        "cost_usd": result.get("_cost_usd"),
        "model": result.get("_model"),
        "hops": result.get("_hops"),
    }


def main() -> int:
    filt = sys.argv[1].lower() if len(sys.argv) > 1 else None
    cases = [c for c in TEST_CASES if (filt is None or filt in c[0].lower())]
    if not cases:
        print(f"No test cases matched filter {filt!r}.")
        return 1

    results = []
    for label, url, color, expected_found, expected_url in cases:
        # if label.startswith("sanmar/"):
        print(f"--- {label}: {color!r}")
        r = run_one(label, url, color, expected_found, expected_url)
        results.append(r)

        cost_s = f"${r['cost_usd']:.4f}" if r.get("cost_usd") is not None else "$?"
        tok = r.get("tokens") or 0

        if r["ok"]:
            print(f"    PASS  {r['elapsed']}s  {tok} tok  {cost_s}")
            print(f"          {r['image_url'] or '(none, as expected)'}")
        else:
            print(f"    FAIL  {r['elapsed']}s  {tok} tok  {cost_s}")
            print(f"          {r['fail_reason']}")

    passes = sum(1 for r in results if r["ok"])
    total_cost = sum((r.get("cost_usd") or 0) for r in results)
    total_time = sum((r.get("elapsed") or 0) for r in results)
    total_tokens = sum((r.get("tokens") or 0) for r in results)

    print()
    print("=" * 60)
    print(f"{passes}/{len(results)} passed")
    print(f"Total: {total_time:.1f}s wall  {total_tokens} tokens  ${total_cost:.4f}")
    print("=" * 60)

    with open("test_results.json", "w") as f:
        json.dump(results, f, indent=2, default=str)
    print("Full results -> test_results.json")

    return 0 if passes == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())