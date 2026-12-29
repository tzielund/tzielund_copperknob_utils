"""Client for the CopperKnob API (https://api.copperknob.co.uk/v1/docs).

Needs an API token in the COPPERKNOB_API_TOKEN environment variable or in
`copperknob_api_token.txt` in the repo root (gitignored).

Terms of use, which callers must keep to: the API serves dance metadata (title,
choreographer, count, wall, level, music, stepsheet URL). Never reproduce the
count-by-count stepsheet itself, always credit CopperKnob with a prominent link
to the dance's CopperKnob page, and don't bulk-download or mirror. So this only
caches the searches the user actually runs, in music_catalog/copperknob_cache/.

Older pages (wcldm_*, spotify_now_playing, stepsheet_util) read CopperKnob's web
pages directly instead; they predate the API.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path

import music_catalog as mc

BASE_URL = "https://api.copperknob.co.uk/v1/"
TOKEN_FILE = Path("copperknob_api_token.txt")
USER_AGENT = "copperknob-utils (personal use)"
CACHE_DIR = mc.CATALOG_DIR / "copperknob_cache"
CACHE_DAYS = 7
SEARCH_TYPES = ("all", "title", "music", "choreographer")


class CopperKnobError(RuntimeError):
    pass


def token() -> str:
    tok = os.environ.get("COPPERKNOB_API_TOKEN", "").strip()
    if not tok and TOKEN_FILE.exists():
        tok = TOKEN_FILE.read_text(encoding="utf-8").strip()
    return tok


def _get(path: str, params: dict | None = None) -> dict:
    import requests

    tok = token()
    if not tok:
        raise CopperKnobError("No CopperKnob API token (COPPERKNOB_API_TOKEN or copperknob_api_token.txt).")
    resp = requests.get(BASE_URL + path, params=params, timeout=20,
                        headers={"Authorization": f"Bearer {tok}", "User-Agent": USER_AGENT})
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if resp.status_code != 200:
        raise CopperKnobError(f"CopperKnob API {resp.status_code}: {body.get('error') or resp.reason}")
    return body


def _cached(key: str, fetch) -> list[dict]:
    path = CACHE_DIR / f"{hashlib.sha1(key.encode('utf-8')).hexdigest()}.json"
    if path.exists():
        cached = json.loads(path.read_text(encoding="utf-8"))
        if time.time() - cached["fetched"] < CACHE_DAYS * 86400:
            return cached["data"]
    data = fetch()
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"key": key, "fetched": time.time(), "data": data}), encoding="utf-8")
    return data


def search(q: str, type: str = "all", refresh: bool = False) -> list[dict]:
    """Stepsheets matching q (at most 50): ref, title, choreographer, count, wall, level, music, url."""
    if type not in SEARCH_TYPES:
        raise ValueError(f"type must be one of {SEARCH_TYPES}")
    q = q.strip()
    key = f"search|{type}|{q.lower()}"
    fetch = lambda: _get("stepsheets/search", {"q": q, "type": type}).get("data", [])  # noqa: E731
    if refresh:
        (CACHE_DIR / f"{hashlib.sha1(key.encode('utf-8')).hexdigest()}.json").unlink(missing_ok=True)
    return _cached(key, fetch)


def most_popular() -> list[dict]:
    return _cached("mostpopular", lambda: _get("stepsheets/mostpopular").get("data", []))


def split_music(music: str) -> tuple[str, str]:
    """CopperKnob's free-text music line -> (song title, artist).

    'Electric Boogie - Marcia Griffiths' -> ('Electric Boogie', 'Marcia Griffiths'), split
    on the last ' - ' (titles carry dashes more often than artists). Also the older
    '"Learning To Fly" by Haywireband - (Triple Two) 94 bpm' style, dropping the album
    and bpm tail. Returns (music, '') when there's no artist part."""
    music = re.sub(r"\s+", " ", music or "").strip()
    m = re.match(r'^["“](.+?)["”]\s+by\s+(.+)$', music, re.I)
    if m:
        title, artist = m.group(1), re.sub(r"\s+[-–—(\[].*$", "", m.group(2))
    else:
        m = re.match(r"^(.*\S)\s+[-–—]\s+(\S.*)$", music) or re.match(r"^(.+?)\s+by\s+(\S.*)$", music, re.I)
        if not m:
            return music, ""
        title, artist = m.group(1), m.group(2)
    artist = re.sub(r"\s*\(?\d+(\.\d+)?\s*bpm\)?.*$", "", artist, flags=re.I)
    artist = re.sub(r"\s*:\s*\(.*$", "", artist)  # ' : (iTunes, Amazon & Spotify)' notes
    return title.strip(' "\'“”'), artist.strip(' "\'“”')
