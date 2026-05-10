# Promotional Product Image Retrieval Tool

A small CLI that takes a product URL and a color name, and returns the hero
image URL for that color variant.

```
python run.py --url https://snugzusa.com/product/ob9152 --color "Black"
→ https://media.snugzusa.com/asset/.../OB9152-BK
```

The tool is built to work across arbitrary supplier websites without any
per-site code path. Every page is rendered in a headless browser, a small
set of generic signals is extracted from the DOM, and an LLM does the
actual color → image matching.

## Setup

Tested on Python 3.10+.

```bash
python3 -m venv .venv #create virtualenv if not created
source .venv/bin/activate #activate virtualenv
pip install -r requirements.txt #install requirements
playwright install chromium #install chromium
```

Configure the OpenRouter API key (any one of these works):

1. **`.env` file** — copy `.env.example` to `.env`, fill in:
   ```
   OPENROUTER_API_KEY=sk-or-v1-...
   MODEL=google/gemini-2.5-flash
   ```
2. **Environment variables**:
   ```bash
   export OPENROUTER_API_KEY="sk-or-v1-..."
   export MODEL="google/gemini-2.5-flash"
   ```
3. **CLI flags** (override everything else): `--api-key`, `--model`.

## Usage

```bash
# Basic
python run.py --url <product_url> --color <color>

# Full result with cost / tokens / timing
python run.py --url <product_url> --color <color> --json

# Pipeline diagnostics on stderr
python run.py --url <product_url> --color <color> --debug
```

| Flag | What it does |
|---|---|
| `--url` | Product URL (required) |
| `--color` | Color name (required) |
| `--model` | Override model. Default: `google/gemini-2.5-flash` |
| `--api-key` | Override OpenRouter API key |
| `--json` | Print full result object |
| `--debug` | Print per-hop fetch / extract / LLM timings to stderr |

Exit code is `0` on success, `1` on any failure.

### `--json` output

```json
{
  "found": true,
  "matched_color": "Black",
  "image_url": "https://media.snugzusa.com/asset/.../OB9152-BK",
  "confidence": "high",
  "available_colors": ["Black", "Blue"],
  "reasoning": "Matched 'Black' via variant_swatches; …",
  "_usage": {"prompt_tokens": 7338, "completion_tokens": 181, "total_tokens": 7519},
  "_cost_usd": 0.0027,
  "_elapsed_seconds": 5.7,
  "_hops": 1,
  "_model": "google/gemini-2.5-flash"
}
```

When a color isn't available, `found` is `false` and the error message
lists what colors actually are.

## Run the test suite

```bash
python run_test_cases.py             # all 29 cases across 5 suppliers
python run_test_cases.py snugz       # filter by label substring
```

Writes `test_results.json` with timing, tokens, cost, and the chosen URL
for every case. Latest run: 29/29 functional pass, $0.21 total, mean 9 s
and $0.0073 per request.

## How it works

```
URL + color
   │
   ▼
┌──────────────┐         ┌──────────────┐         ┌──────────────┐
│   Fetch      │  HTML   │   Extract    │  JSON   │   LLM match  │
│ (Playwright) │ ──────▶ │ (8 generic   │ ──────▶ │ (Gemini 2.5  │
│              │         │  signals)    │         │  Flash)      │
└──────────────┘         └──────────────┘         └─────┬────────┘
                                                        │
                                                        ▼
                                       ┌─────────────────────────────┐
                                       │ image URL  /  follow_url    │
                                       │ (variant page → re-fetch)   │
                                       └─────────────────────────────┘
```

**Fetch.** Playwright-only. We wait for the DOM to load, settle on
`networkidle`, scroll once for lazy images, then click each color swatch
in place via JS-triggered events. A network listener captures every image
URL the browser requests during this — those URLs are guaranteed to exist
on the CDN since we observed them being fetched.

**Extract.** A small set of generic signals: `<img>` candidates with
their alt / data attributes, `<a href>` candidates (some sites put the
hero image on the anchor, not the inner img), color picker elements
detected by CSS selectors, sibling-URL anchors (`/p/68076_Black` style),
JSON-LD product blocks, embedded JS state (`__NEXT_DATA__`, `var FOO =
…`), hidden form inputs, OG meta tags, and the URLs we observed over the
network. Plus a 25 KB excerpt of the rendered DOM centred on the densest
`<img>` region — this is the LLM's safety net for any page shape we
haven't seen before. Nothing here is platform-specific.

**LLM match.** `google/gemini-2.5-flash` via OpenRouter, JSON mode,
temperature 0. The prompt encodes color matching rules (case-insensitive,
abbreviation-aware, family-strict), image priority rules (prefer
`mainImage` / `primary` / `hero` over `zoom` / raw asset, never return a
`_swatch` URL, prefer web-optimized over `.tif` source), and a
sibling-URL rule (when each color has its own page, return `follow_url`
instead of an image from the wrong variant).

**Variant follow.** When the LLM returns `follow_url`, the orchestrator
fetches that URL and re-runs extraction. Capped at 3 hops, restricted to
the same domain. This handles SanMar's per-color routing and similar
patterns.

## Repo layout

```
.
├── README.md              this file
├── WRITEUP.md             approach + trade-offs
├── requirements.txt
├── run.py                 launcher
├── run_test_cases.py      test runner
├── .env.example
└── promo_image_finder/
    ├── cli.py             orchestration + argparse
    ├── config.py          API key, model, pricing table
    ├── fetcher.py         Playwright + click-each-swatch + network listener
    ├── extractor.py       HTML → 8 generic signal sources
    └── matcher.py         OpenRouter call + cost computation
```

## Cost

| | |
|---|---|
| Mean per request | **$0.0073** |
| Worst case (SanMar 2-hop) | $0.0145 |
| 29-case suite total | $0.21 |

Cost is dominated by input tokens (Gemini 2.5 Flash: $0.30/M input,
$2.50/M output). Per-result cost is reported as `_cost_usd` on every
`--json` response. To trade cost for accuracy, swap to a stronger model
via `--model anthropic/claude-haiku-4-5` or `google/gemini-2.5-pro`.

## Adding a new supplier

The intent is no new code at all. In practice, here's the realistic
distribution:

| Outcome | Roughly how often | What it takes |
|---|---|---|
| Works on the first try | ~70% of new sites | Nothing |
| Wrong image / wrong color | ~15% | One CSS selector or attribute name appended to the heuristic lists in `extractor.py` |
| Tool runs but misses the data | ~10% | A small additive extractor (20–40 lines), still not site-specific |
| Hard fail (bot block, login wall) | ~5% | Out of scope — needs stealth proxy or bespoke fetcher |

There is no domain-name branching anywhere in the code. The only
per-site knobs are class-name and data-attribute heuristic lists.

## Limitations

- Sites that gate variants behind login or multi-step interaction won't
  work — we don't auth or select regions.
- Aggressive bot detection (Cloudflare Enterprise, Akamai) will block us;
  the fetcher would need `playwright-stealth` or a residential proxy.
- We don't HEAD-check the chosen URL. A stale CDN URL could in theory be
  returned, though we haven't observed this in practice.
