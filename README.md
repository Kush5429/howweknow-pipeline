# howweknow-pipeline

Finds and downloads free-licence images for How We Know videos. Claude writes a
request file, this repo's GitHub Action does the downloading, and Claude reads
the results back to build the video. Nothing here uploads or posts anywhere.

## How it works

1. A request file lands in `requests/<slug>.json`.
2. The **Fetch images** workflow runs on that push.
3. `mode: "search"` saves candidates to `candidates/<slug>/` (one JSON listing and
   small previews per search). `mode: "fetch"` downloads the chosen picks at full
   size to `images/<slug>/` and writes `images/<slug>/CREDITS.md`.
4. The workflow commits the results back to `main`.

Only these licences are kept, checked from each library's own metadata:
CC0, public domain, CC BY, CC BY-SA, Unsplash License and Pexels License.
NC and ND licences are always dropped. Credits go in each video's description.

## Sources

| Source    | Key needed | Secret name           |
|-----------|-----------|-----------------------|
| Openverse | no        |                       |
| Wikimedia | no        |                       |
| Unsplash  | free key  | `UNSPLASH_ACCESS_KEY` |
| Pexels    | free key  | `PEXELS_API_KEY`      |

A source with no key is skipped, so the job works with no keys at all.

Add a key under **Settings → Secrets and variables → Actions → New repository secret**.

## Request format

Search:

```json
{
  "slug": "s2-flores",
  "mode": "search",
  "searches": [
    {"id": "liang-bua-cave", "query": "Liang Bua cave Flores",
     "sources": ["wikimedia", "openverse"], "limit": 12, "orientation": "any"}
  ]
}
```

`orientation` is `any`, `tall`, `wide` or `square`.

Fetch (a pick is a search id plus the candidate number `n`):

```json
{
  "slug": "s2-flores-pick",
  "mode": "fetch",
  "candidates_slug": "s2-flores",
  "fetch": [
    {"shot": "shot01", "search": "liang-bua-cave", "n": 3}
  ]
}
```

A fetch request uses its own slug for the output folder, and reads candidates
from the folder of the search slug it names in `candidates_slug` if given, or
from its own slug otherwise.

## Run by hand

Actions → Fetch images → Run workflow → enter `requests/<slug>.json`.

Locally: `python3 -I scripts/fetch_images.py requests/<slug>.json`.

## Generate images (Z-Image-Turbo, free)

Needs the repo secret `HF_TOKEN` (a free Hugging Face **Read** token); generation uses that account's
free daily GPU allowance. Model: Tongyi-MAI/Z-Image-Turbo, Apache 2.0, so outputs can be used on a
monetised channel. (FLUX.1 dev / Krea are deliberately not offered: non-commercial licence.)

```json
{
  "slug": "z1-gen",
  "mode": "generate",
  "generate": [
    {"id": "zircon-macro", "prompt": "Macro photograph of a tiny zircon crystal ...", "width": 864, "height": 1536},
    {"id": "early-earth", "prompt": "...", "width": 1536, "height": 864, "seed": 7}
  ]
}
```

Push it as `requests/<slug>.json`; images land in `images/<slug>/<id>.png` (or .webp) with every prompt
and seed logged in `images/<slug>/PROMPTS.md`. Size snaps to the nearest the model accepts (up to
2048x1152 / 1152x2048). Leave out `seed` for a random one. If the free allowance runs out, the job
stops with a quota error and keeps what it already made.
