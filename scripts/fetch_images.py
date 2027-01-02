#!/usr/bin/env python3
"""Find and download free-licence images for How We Know videos.

Reads one request file (requests/<slug>.json) and runs in one of two modes:

  search  For each search, query the image libraries, keep only results whose
          licence allows commercial use and changes (CC0, public domain,
          CC BY, CC BY-SA, Unsplash, Pexels), save their metadata to
          candidates/<slug>/<search_id>.json and a small preview of each to
          candidates/<slug>/<search_id>/<n>.jpg.

  fetch   For each chosen shot, look the pick up in the saved candidates,
          download the full-size image to images/<slug>/<shot>.<ext> and add a
          credit line to images/<slug>/CREDITS.md.

The licence is always taken from the library's own metadata, never from the
request, so a request can't smuggle in an image with a wrong licence.

Standard library only. Keys come from the environment:
  UNSPLASH_ACCESS_KEY, PEXELS_API_KEY  (optional; a source without a key is skipped)
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path

USER_AGENT = "howweknow-pipeline/1.0 (GitHub Actions image fetcher)"
TIMEOUT = 30
MAX_BYTES = 25 * 1024 * 1024
FULL_WIDTH = 2400
WIKIMEDIA_GAP = 2.0
ALLOWED_LICENCES = {"cc0", "pdm", "pd", "by", "by-sa", "unsplash", "pexels"}
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
ROOT = Path(__file__).resolve().parent.parent


class FetchError(Exception):
    pass


@dataclass
class Candidate:
    source: str
    source_id: str
    title: str
    creator: str
    licence: str
    licence_label: str
    licence_url: str
    page_url: str
    preview_url: str
    full_url: str
    width: int
    height: int
    download_ping: str = ""  # Unsplash asks for a ping when a photo is used


# ---------------------------------------------------------------- http

def _request(url: str, headers: dict[str, str] | None = None, limit: int = MAX_BYTES, attempts: int = 5) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    for attempt in range(attempts):
        if "upload.wikimedia.org" in url:
            time.sleep(WIKIMEDIA_GAP)  # Wikimedia rate-limits fast bulk downloads
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                data = resp.read(limit + 1)
                if len(data) > limit:
                    raise FetchError(f"response over {limit} bytes: {url}")
                return data
        except urllib.error.HTTPError as err:
            if err.code in (429, 500, 502, 503, 504) and attempt < attempts - 1:
                retry_after = err.headers.get("Retry-After", "")
                wait = int(retry_after) if retry_after.isdigit() else 5 * 2 ** attempt
                time.sleep(min(wait, 60))
                continue
            raise FetchError(f"HTTP {err.code} for {url}") from err
        except urllib.error.URLError as err:
            if attempt < attempts - 1:
                time.sleep(5 * 2 ** attempt)
                continue
            raise FetchError(f"network error for {url}: {err.reason}") from err
    raise FetchError(f"gave up on {url}")


def _json(url: str, headers: dict[str, str] | None = None) -> dict:
    return json.loads(_request(url, headers, limit=5 * 1024 * 1024))


# ---------------------------------------------------------------- sources

def search_openverse(query: str, limit: int, orientation: str) -> list[Candidate]:
    params = {
        "q": query,
        "license_type": "commercial,modification",
        "page_size": str(min(limit, 20)),
        "mature": "false",
    }
    if orientation in ("tall", "wide", "square"):
        params["aspect_ratio"] = orientation
    data = _json("https://api.openverse.org/v1/images/?" + urllib.parse.urlencode(params))
    out = []
    for r in data.get("results", []):
        lic = (r.get("license") or "").lower()
        version = r.get("license_version") or ""
        out.append(Candidate(
            source="openverse",
            source_id=str(r.get("id", "")),
            title=r.get("title") or "",
            creator=r.get("creator") or "unknown",
            licence=lic,
            licence_label=f"CC {lic.upper()} {version}".strip() if lic not in ("cc0", "pdm") else lic.upper(),
            licence_url=r.get("license_url") or "",
            page_url=r.get("foreign_landing_url") or "",
            preview_url=r.get("thumbnail") or r.get("url") or "",
            full_url=r.get("url") or "",
            width=int(r.get("width") or 0),
            height=int(r.get("height") or 0),
        ))
    return out


_WIKI_LICENCE = [
    (re.compile(r"^cc0"), "cc0"),
    (re.compile(r"^public domain|^pd\b|^pdm"), "pd"),
    (re.compile(r"^cc[- ]by[- ]sa\b"), "by-sa"),
    (re.compile(r"^cc[- ]by\b"), "by"),
]


def _wiki_licence(short_name: str) -> str:
    name = short_name.strip().lower()
    for pattern, code in _WIKI_LICENCE:
        if pattern.search(name):
            return code
    return name or "unknown"


def _strip_html(text: str) -> str:
    return re.sub(r"<[^>]+>", "", text or "").strip()


def search_wikimedia(query: str, limit: int, orientation: str) -> list[Candidate]:
    kind = "bitmap"
    for k in ("video", "audio"):  # "video: cloud chamber" / "audio: geiger counter" search moving footage or sound
        if query.startswith(k + ":"):
            kind, query = k, query[len(k) + 1:].strip()
    params = {
        "action": "query",
        "format": "json",
        "generator": "search",
        "gsrsearch": f"{query} filetype:{kind}",
        "gsrnamespace": "6",
        "gsrlimit": str(min(limit, 30)),
        "prop": "imageinfo",
        "iiprop": "url|size|mime|extmetadata",
        "iiurlwidth": "480",
    }
    if query.startswith("File:"):  # exact titles ("File:A.jpg|File:B.svg"): no CirrusSearch, so no too-busy errors
        for k in ("generator", "gsrsearch", "gsrnamespace", "gsrlimit"):
            params.pop(k)
        params["titles"] = query
    url = "https://commons.wikimedia.org/w/api.php?" + urllib.parse.urlencode(params)
    for attempt in range(4):  # the API answers throttling with an "error" body, not an HTTP error
        time.sleep(WIKIMEDIA_GAP)
        data = _json(url)
        if "error" not in data:
            break
        print(f"  wikimedia API said {data['error'].get('code', '?')}; waiting", file=sys.stderr)
        time.sleep(15 * (attempt + 1))
    out = []
    pages = sorted(data.get("query", {}).get("pages", {}).values(), key=lambda p: p.get("index", 0))
    for page in pages:
        info = (page.get("imageinfo") or [{}])[0]
        if not info.get("mime", "").startswith(("image/", "video/", "audio/", "application/ogg")):
            continue
        meta = info.get("extmetadata", {})
        short = meta.get("LicenseShortName", {}).get("value", "")
        width = int(info.get("width") or 0)
        full = info.get("url", "")
        thumb = info.get("thumburl", "")
        if info.get("mime") == "image/svg+xml" and "/480px-" in thumb:  # fetch a PNG rendering, not the SVG
            full = thumb.replace("/480px-", f"/{FULL_WIDTH}px-")
        elif width > FULL_WIDTH and "/480px-" in thumb:
            full = thumb.replace("/480px-", f"/{FULL_WIDTH}px-")
        out.append(Candidate(
            source="wikimedia",
            source_id=page.get("title", ""),
            title=page.get("title", "").removeprefix("File:"),
            creator=_strip_html(meta.get("Artist", {}).get("value", "")) or "unknown",
            licence=_wiki_licence(short),
            licence_label=short or "unknown",
            licence_url=meta.get("LicenseUrl", {}).get("value", ""),
            page_url=info.get("descriptionurl", ""),
            preview_url=thumb or full,
            full_url=full,
            width=width,
            height=int(info.get("height") or 0),
        ))
    return out


def search_unsplash(query: str, limit: int, orientation: str) -> list[Candidate]:
    key = os.environ.get("UNSPLASH_ACCESS_KEY", "").strip()
    if not key:
        return []
    params = {"query": query, "per_page": str(min(limit, 30))}
    if orientation in ("tall", "wide", "square"):
        params["orientation"] = {"tall": "portrait", "wide": "landscape", "square": "squarish"}[orientation]
    data = _json("https://api.unsplash.com/search/photos?" + urllib.parse.urlencode(params),
                 {"Authorization": f"Client-ID {key}", "Accept-Version": "v1"})
    out = []
    for r in data.get("results", []):
        urls = r.get("urls", {})
        raw = urls.get("raw", "")
        out.append(Candidate(
            source="unsplash",
            source_id=r.get("id", ""),
            title=r.get("alt_description") or r.get("description") or "",
            creator=(r.get("user") or {}).get("name") or "unknown",
            licence="unsplash",
            licence_label="Unsplash License",
            licence_url="https://unsplash.com/license",
            page_url=(r.get("links") or {}).get("html", ""),
            preview_url=urls.get("small", ""),
            full_url=f"{raw}&w={FULL_WIDTH}&fm=jpg&q=85" if raw else urls.get("full", ""),
            width=int(r.get("width") or 0),
            height=int(r.get("height") or 0),
            download_ping=(r.get("links") or {}).get("download_location", ""),
        ))
    return out


def search_pexels(query: str, limit: int, orientation: str) -> list[Candidate]:
    key = os.environ.get("PEXELS_API_KEY", "").strip()
    if not key:
        return []
    params = {"query": query, "per_page": str(min(limit, 40))}
    if orientation in ("tall", "wide", "square"):
        params["orientation"] = {"tall": "portrait", "wide": "landscape", "square": "square"}[orientation]
    data = _json("https://api.pexels.com/v1/search?" + urllib.parse.urlencode(params),
                 {"Authorization": key})
    out = []
    for r in data.get("photos", []):
        src = r.get("src", {})
        out.append(Candidate(
            source="pexels",
            source_id=str(r.get("id", "")),
            title=r.get("alt") or "",
            creator=r.get("photographer") or "unknown",
            licence="pexels",
            licence_label="Pexels License",
            licence_url="https://www.pexels.com/license/",
            page_url=r.get("url", ""),
            preview_url=src.get("medium", ""),
            full_url=src.get("large2x") or src.get("original", ""),
            width=int(r.get("width") or 0),
            height=int(r.get("height") or 0),
        ))
    return out


SOURCES = {
    "openverse": search_openverse,
    "wikimedia": search_wikimedia,
    "unsplash": search_unsplash,
    "pexels": search_pexels,
}


# ---------------------------------------------------------------- modes

def _ext_for(url: str, data: bytes) -> str:
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return "webm"
    if data[:4] == b"OggS":
        return "ogg"
    if data[4:8] == b"ftyp":
        return "mp4"
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "wav"
    if data[:4] == b"fLaC":
        return "flac"
    if data[:3] == b"ID3" or data[:2] == b"\xff\xfb":
        return "mp3"
    raise FetchError(f"not a JPEG, PNG, WebP image or a known video/audio file: {url}")


def run_search(slug: str, request: dict) -> int:
    global WIKIMEDIA_GAP
    WIKIMEDIA_GAP = 0.6  # previews are small thumbnails; full downloads keep the longer gap
    base = ROOT / "candidates" / slug
    base.mkdir(parents=True, exist_ok=True)
    failures = 0
    for search in request.get("searches", []):
        sid = search["id"]
        if not ID_RE.match(sid):
            raise FetchError(f"bad search id: {sid!r}")
        limit = max(1, min(int(search.get("limit", 12)), 30))
        orientation = search.get("orientation", "any")
        found: list[Candidate] = []
        for name in search.get("sources", ["openverse", "wikimedia", "unsplash", "pexels"]):
            fn = SOURCES.get(name)
            if fn is None:
                print(f"::warning::unknown source {name}")
                continue
            try:
                results = fn(search["query"], limit, orientation)
                wanted = set(search.get("licences", ALLOWED_LICENCES)) & ALLOWED_LICENCES
                allowed = [c for c in results if c.licence in wanted]
                dropped = sorted({c.licence for c in results if c.licence not in wanted})
                print(f"  {sid} / {name}: {len(results)} found, {len(allowed)} with an allowed licence"
                      + (f" (dropped: {', '.join(dropped)})" if dropped else ""))
                found += allowed
            except FetchError as err:
                failures += 1
                print(f"::warning::{name} failed for {sid}: {err}")
        folder = base / sid
        folder.mkdir(exist_ok=True)
        kept = []
        for n, cand in enumerate(found, start=1):
            data = None
            for url, cap in ((cand.preview_url, 3), (cand.full_url, 15)):
                if not url:
                    continue
                try:
                    # one try per preview: retries with back-off made a 60-search request outrun the job's 40 minutes
                    data = _request(url, limit=cap * 1024 * 1024, attempts=1)
                    ext = _ext_for(url, data)
                    break
                except FetchError as err:
                    data = None
                    last_err = err
            if data is None:
                print(f"::warning::preview failed ({cand.source} {cand.source_id}): {last_err}")
                continue
            (folder / f"{n:02d}.{ext}").write_bytes(data)
            kept.append({"n": n, "preview": f"{n:02d}.{ext}", **asdict(cand)})
        (base / f"{sid}.json").write_text(json.dumps(
            {"query": search["query"], "orientation": orientation, "candidates": kept}, indent=2) + "\n")
        print(f"{sid}: {len(kept)} candidates")
    return failures


def run_fetch(slug: str, request: dict) -> int:
    out_dir = ROOT / "images" / slug
    out_dir.mkdir(parents=True, exist_ok=True)
    source_slug = request.get("candidates_slug", slug)
    if not SLUG_RE.match(source_slug):
        raise FetchError(f"bad candidates_slug: {source_slug!r}")
    credits = []
    failures = 0
    for pick in request.get("fetch", []):
        shot, sid, n = pick["shot"], pick["search"], int(pick["n"])
        if not (ID_RE.match(shot) and ID_RE.match(sid)):
            raise FetchError(f"bad shot or search id: {shot!r} {sid!r}")
        listing = json.loads((ROOT / "candidates" / source_slug / f"{sid}.json").read_text())
        match = next((c for c in listing["candidates"] if c["n"] == n), None)
        if match is None:
            failures += 1
            print(f"::error::{shot}: no candidate {n} in {sid}")
            continue
        if match["licence"] not in ALLOWED_LICENCES:
            failures += 1
            print(f"::error::{shot}: licence {match['licence']} not allowed")
            continue
        try:
            url = match["full_url"]
            thumb0 = match.get("preview_url", "")
            if re.search(r"\.tiff?($|\?)", url, re.I) and re.search(r"\d+px-", thumb0):
                url = re.sub(r"\d+px-", "1280px-", thumb0, count=1)  # TIFF originals: take Wikimedia's JPEG rendition
            try:
                data = _request(url)
            except FetchError as err:
                # huge Wikimedia originals: take the 1920 px rendition from the same file instead
                thumb = match.get("preview_url", "")
                vid = re.match(r"(https://upload\.wikimedia\.org/wikipedia/commons)/(\w/\w\w)/([^/?]+\.(?:webm|ogv|mp4|mpg|mpeg))", url, re.I)
                if "response over" in str(err) and vid:  # big videos: Wikimedia's own 720p / 480p transcodes
                    for q in ("720p.vp9.webm", "480p.vp9.webm", "360p.vp9.webm"):
                        url = f"{vid[1]}/transcoded/{vid[2]}/{vid[3]}/{vid[3]}.{q}"
                        try:
                            data = _request(url, limit=80 * 1024 * 1024)  # long clips: allow up to 80 MB (GitHub's limit is 100 MB)
                            break
                        except FetchError:
                            data = None
                    if data is None:
                        raise
                elif "response over" not in str(err) or not re.search(r"/\d+px-", thumb):
                    raise
                else:
                    url = re.sub(r"/\d+px-", "/1920px-", thumb, count=1)  # Wikimedia serves only standard thumb widths
                    data = _request(url)
            ext = _ext_for(url, data)
            if match.get("download_ping"):
                key = os.environ.get("UNSPLASH_ACCESS_KEY", "")
                _request(match["download_ping"], {"Authorization": f"Client-ID {key}"}, limit=1024 * 1024)
        except FetchError as err:
            failures += 1
            print(f"::error::{shot}: {err}")
            continue
        for old in out_dir.glob(f"{shot}.*"):
            old.unlink()
        (out_dir / f"{shot}.{ext}").write_bytes(data)
        credits.append(f"- {shot}: \"{match['title'] or 'Untitled'}\" by {match['creator']}, "
                       f"{match['licence_label']} ({match['source']}) {match['page_url']}")
        print(f"{shot}: saved {len(data)} bytes")
    if credits:
        credits_file = out_dir / "CREDITS.md"
        merged: dict[str, str] = {}
        if credits_file.exists():
            for line in credits_file.read_text().splitlines():
                if line.startswith("- ") and ":" in line:
                    merged[line[2:].split(":", 1)[0]] = line
        for line in credits:
            merged[line[2:].split(":", 1)[0]] = line
        credits_file.write_text(f"# Image credits: {slug}\n\n" + "\n".join(merged[k] for k in sorted(merged)) + "\n")
    return failures


# Only models whose licence allows commercial use of outputs (Apache 2.0).
GEN_SPACES = {
    "z-image": "mcp-tools/Z-Image-Turbo",   # Tongyi-MAI/Z-Image-Turbo, Apache 2.0
}
# Sizes the Z-Image Space accepts, as "WxH ( ratio )" strings.
Z_SIZES = ["1024x1024 ( 1:1 )", "1152x896 ( 9:7 )", "896x1152 ( 7:9 )", "1152x864 ( 4:3 )",
           "864x1152 ( 3:4 )", "1248x832 ( 3:2 )", "832x1248 ( 2:3 )", "1280x720 ( 16:9 )",
           "720x1280 ( 9:16 )", "1344x576 ( 21:9 )", "576x1344 ( 9:21 )", "1280x1280 ( 1:1 )",
           "1536x1024 ( 3:2 )", "1024x1536 ( 2:3 )", "1536x864 ( 16:9 )", "864x1536 ( 9:16 )",
           "1680x720 ( 21:9 )", "720x1680 ( 9:21 )", "1536x1536 ( 1:1 )", "1872x1248 ( 3:2 )",
           "1248x1872 ( 2:3 )", "2048x1152 ( 16:9 )", "1152x2048 ( 9:16 )", "2016x864 ( 21:9 )",
           "864x2016 ( 9:21 )"]


def z_size(w: int, h: int) -> str:
    """Closest accepted size: same shape first, then nearest pixel count."""
    def key(opt):
        ow, oh = map(int, opt.split(" ")[0].split("x"))
        return (abs(ow / oh - w / h), abs(ow * oh - w * h))
    return min(Z_SIZES, key=key)


def api_image(token: str, prompt: str, size: str) -> str:
    """Z-Image-Turbo through HF Inference Providers; returns a saved file path."""
    import tempfile
    from huggingface_hub import InferenceClient
    w, h = map(int, size.split(" ")[0].split("x"))
    img = InferenceClient(provider="auto", api_key=token).text_to_image(
        prompt, model=GEN_MODEL_IDS["z-image"], width=w, height=h)
    out = tempfile.NamedTemporaryFile(suffix=".png", delete=False).name
    img.save(out)
    return out


GEN_MODEL_IDS = {"z-image": "Tongyi-MAI/Z-Image-Turbo"}


def run_generate(slug: str, request: dict) -> int:
    """Generate images with a free Hugging Face Space, on the repo's HF_TOKEN allowance."""
    import shutil
    from gradio_client import Client  # installed by the workflow only for generate requests

    token = os.environ.get("HF_TOKEN", "").strip()
    if not token:
        raise FetchError("HF_TOKEN secret is missing; add it under Settings > Secrets and variables > Actions")
    out_dir = ROOT / "images" / slug
    out_dir.mkdir(parents=True, exist_ok=True)
    clients: dict[str, Client] = {}
    log, failures = [], 0
    for item in request.get("generate", []):
        gid = item["id"]
        if not ID_RE.match(gid):
            raise FetchError(f"bad generate id: {gid!r}")
        model = item.get("model", "z-image")
        if model not in GEN_SPACES:
            raise FetchError(f"unknown model {model!r}; allowed: {sorted(GEN_SPACES)}")
        space = GEN_SPACES[model]
        if space not in clients:
            clients[space] = Client(space, token=token)  # gradio_client >= 2 renamed hf_token
        size = z_size(int(item.get("width", 864)), int(item.get("height", 1536)))
        try:
            result = clients[space].predict(
                prompt=item["prompt"], resolution=size, seed=int(item.get("seed", 42)),
                steps=int(item.get("steps", 8)), shift=float(item.get("shift", 3.0)),
                random_seed="seed" not in item, api_name="/generate")
        except Exception as err:  # Space errors (quota, queue) should not lose the other images
            if "quota" not in str(err).lower():
                failures += 1
                print(f"::error::{gid}: {err}")
                continue
            # free GPU time used up: same model through HF Inference Providers (free monthly credits)
            try:
                result = (api_image(token, item["prompt"], size), "via inference providers")
            except Exception as err2:
                failures += 1
                print(f"::error::{gid}: GPU quota used up, and the inference fallback failed: {err2}")
                continue
        path = result[0] if isinstance(result, (list, tuple)) else result
        if isinstance(path, dict):
            path = path.get("path") or path.get("url")
        seed_note = result[1] if isinstance(result, (list, tuple)) and len(result) > 1 else ""
        ext = Path(str(path)).suffix or ".webp"
        for old in out_dir.glob(f"{gid}.*"):
            old.unlink()
        shutil.copy(path, out_dir / f"{gid}{ext}")
        log.append(f"- {gid} ({size}, {space}, {seed_note}): {item['prompt']}")
        print(f"{gid}: saved {size}")
    if log:
        with open(out_dir / "PROMPTS.md", "a") as f:
            f.write("\n".join(log) + "\n")
    return failures


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: fetch_images.py requests/<slug>.json", file=sys.stderr)
        return 2
    path = (ROOT / argv[1]).resolve()
    if path.parent != ROOT / "requests" or path.suffix != ".json":
        print("request must be a .json file directly under requests/", file=sys.stderr)
        return 2
    request = json.loads(path.read_text())
    slug = request.get("slug", "")
    if not SLUG_RE.match(slug):
        print(f"bad slug: {slug!r}", file=sys.stderr)
        return 2
    mode = request.get("mode")
    if mode == "search":
        failures = run_search(slug, request)
    elif mode == "fetch":
        failures = run_fetch(slug, request)
    elif mode == "generate":
        failures = run_generate(slug, request)
    else:
        print(f"mode must be search, fetch or generate, got {mode!r}", file=sys.stderr)
        return 2
    print(f"done with {failures} failure(s)")
    if not failures or mode == "search":
        return 0
    total = len(request.get(mode, []))
    if failures < total:
        # Some items landed: warn (no red run, no failure mail) and let the rest be committed.
        print(f"::warning::{slug}: {failures} of {total} item(s) could not be fetched; see the errors above")
        return 0
    return 1


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except FetchError as err:
        print(f"::error::{err}", file=sys.stderr)
        sys.exit(1)
