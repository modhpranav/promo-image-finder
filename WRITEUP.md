# Write-up

## Approach

The hard part of this problem isn't fetching pages. It's that every
supplier site encodes "color → image" differently — sometimes in `<img>`
alt text, sometimes in a JSON blob in a script tag, sometimes in an
HTML-encoded blob inside a `data-*` attribute, sometimes only after you
click a swatch and trigger a network request. A rule-based scraper for
each site doesn't scale.

So I built it around a single principle: **the browser does the
rendering, the extractor collects every plausible signal generically,
and an LLM does the matching**.

### The pipeline

```
URL + color  →  Playwright render  →  Extract generic signals  →
   →  LLM matches color to image URL  →  (optional) follow variant URL  →  result
```

Every page goes through Chromium. Playwright loads the page, waits for
network to settle, scrolls once for lazy images, then clicks each color
swatch in place via JS events (this bypasses cookie-walls that block
native pointer events on sites like PCNA). A network listener captures
every image URL the browser fetches during the entire session — those
URLs are guaranteed to exist on the CDN.

The extractor reduces the rendered DOM to a small JSON payload covering:
`<img>` candidates with their alt and data attributes, `<a href>`
candidates (some sites put the hero on the anchor, not the inner img),
color picker elements detected by generic CSS selectors, sibling-URL
anchors (when each color has its own page), JSON-LD product blocks,
embedded JavaScript state (`__NEXT_DATA__`, `__NUXT__`, inline `var FOO =
…` blocks), hidden form inputs that hold image arrays, OG meta tags, and
a 25 KB excerpt of the rendered DOM centred on the densest `<img>`
region. The excerpt is the LLM's safety net — for any page shape we
haven't seen before, it can read the raw HTML directly.

Nothing in the extractor is platform-specific. There are no domain-name
branches. Every signal source is either a W3C standard, a generic JS
framework convention, or a CSS heuristic that fires on whatever matches
and returns empty otherwise.

The LLM (Gemini 2.5 Flash via OpenRouter) receives this payload plus a
prompt encoding color-matching rules (case-insensitive, abbreviation-aware,
family-strict — "Neon Green" doesn't match "Lime Green", but "Royal"
matches "Royal Blue"), image-priority rules (prefer `mainImage` /
`primary` / `hero` tagged URLs over `zoom` / raw asset, never return a
`_swatch` URL, prefer web-optimized over `.tif` source), and a
sibling-URL rule (when each color is its own page, return `follow_url`
instead of an image from the active page). Output is JSON-mode with
temperature 0.

When the LLM returns `follow_url`, the orchestrator re-fetches that URL
and runs the pipeline again. Capped at 3 hops, same-domain only. This
handles SanMar-style per-color routing.

## Trade-offs

**Playwright-always vs static-first.** Earlier versions tried `requests`
first with a Playwright fallback. That kept failing on Salesforce
Commerce Cloud and Salesforce Lightning Aura sites where the static HTML
was empty of variant data. Switching to Playwright-always added ~3 s per
request but made the pipeline consistent. Within the 30 s budget.

**Generic extraction + LLM vs platform extractors.** Earlier versions
had four platform-specific extractors (Hybris encoded JSON, Hybris
gallery formats, inline color arrays for SS Activewear, Next.js Flight
chunks). They worked, but each was a ~30–80 line code addition reacting
to a specific failure. I stripped them out and replaced them with a
single generic 25 KB rendered-HTML excerpt that the LLM reads directly.

The stripped version costs about 80% more per request ($0.0073 vs
$0.0041) but the architecture is genuinely platform-agnostic. For a
brief that explicitly asks for generality over the long tail of supplier
sites, this trade is correct.

**Strict color matching.** Loose fuzzy matching ("Blue" → "Future Dusk")
hits more cases at the cost of returning the wrong product photo. The
prompt is deliberately strict: color families must match (Neon ≠ Lime),
generic words prefer the canonical classic ("blue" → "Navy" or "Royal",
not "Future Dusk"), specific qualified colors that don't exist return
NOT_FOUND rather than guessing.

**Variant-follow loop.** Adds an extra LLM call (~$0.004) on sites where
each color is its own URL. Without it, SanMar wouldn't work at all.

**Click-each-swatch.** Adds 3–4 s wall time on sites with color pickers.
Without it, the per-color hero images on PCNA's cooler page never load
into the DOM.

## What fails and why

29/29 functional pass on the test suite.

Real failure modes the tool doesn't handle:

- **Authenticated catalogs** are out of scope per the brief.
- **Aggressive bot detection** (Cloudflare Enterprise, Akamai) blocks
  the fetcher even with HTTP/2 disabled and a realistic UA. Needs
  `playwright-stealth` or a residential proxy. Surfaces as a fetch
  error with a clear message.
- **Sites that load variants only after a hover or multi-step
  interaction** the click loop doesn't cover. Could be addressed by
  expanding the interaction surface; not in current scope.

## Cost

Measured on the 29-case suite:

| | |
|---|---|
| Mean per request | **$0.0073** |
| Median | $0.0067 |
| Worst case (SanMar 2-hop with HTML excerpt) | $0.0145 |
| 29-case suite total | $0.21 |
| Mean tokens | 22,894 (mostly input, the 25 KB HTML excerpt) |
| Mean wall time | 9.0 s |

Roughly **$7 per 1,000 product lookups**. Cost is reported as
`_cost_usd` on every `--json` response, computed from the OpenRouter
usage block against a pricing table in `config.py` covering Gemini 2.5
Flash / Pro, Claude Haiku 4.5 / Sonnet 4.6, GPT-4.1 mini.

To raise accuracy at the cost of ~3–5×, swap the model via `--model`.
The architecture doesn't change.

## Generality — adding a new supplier

The realistic distribution for an unseen site:

| Outcome | Roughly | What it takes |
|---|---|---|
| Works zero-change | ~70% | Generic extractors + LLM reasoning |
| Wrong color or image, tool runs | ~15% | A line or two in a CSS selector or attribute-name list |
| Tool runs but misses unusual data location | ~10% | A small additive extractor, still not site-specific |
| Hard fails (bot block, login wall) | ~5% | Out of scope without proxy or auth |

There is no domain branching anywhere in the codebase. The pipeline,
extractor, and matcher know nothing about specific suppliers. Removing a
supplier from the test suite changes nothing in the code.

## Code structure

Five files, ~1500 lines total:

| File | What it does |
|---|---|
| `fetcher.py` | Playwright launch, page render, click-each-swatch, network listener for image requests |
| `extractor.py` | DOM → 8 generic signal sources (no platform-specific parsers) |
| `matcher.py` | OpenRouter HTTP call, JSON-mode prompt, cost computation, JSON-parse with regex fallback |
| `cli.py` | Orchestration, variant-follow loop, per-hop timing, swatch-URL guard, argparse |
| `config.py` | API key loading (`.env` / env / CLI), model defaults, pricing table |

Every external call is wrapped. Fetch errors return actionable strings.
LLM JSON parse failures fall back to regex extraction. The chosen URL
must appear verbatim in the extracted data — the LLM is instructed never
to fabricate.

## What I'd do next

1. **Vision-LLM fallback.** When the text extraction comes up dry,
   render the page to a screenshot and send it to a vision model. Truly
   platform-agnostic; expensive (~$0.05/request) so only as a fallback.
2. **Two-pass LLM for harder pages.** First pass: "where in this page
   are color variants encoded?" Second pass: extract from there. Cleaner
   architecture, ~2× cost, fewer prompt-engineering rules.
3. **HEAD-check the returned URL** before responding, to catch the rare
   case of a stale or 404 CDN URL.
4. **Stealth fetcher** for the bot-blocked sites (`playwright-stealth`,
   residential proxy rotation).
5. **Image-quality verification** — fetch the image and check it's not
   a 1×1 pixel or a "missing image" placeholder.
