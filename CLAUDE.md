# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Personal line-dance tooling: a multi-page Streamlit app (Spotify, Google Sheets, CopperKnob stepsheets, music4dance, audio/MIDI/video utilities) plus **Beat Tapper**, a standalone browser rhythm game. Beat Tapper is published on GitHub Pages from the repo root.

## Commands

```powershell
uv sync                                   # create .venv from uv.lock
uv run streamlit run copperknob_hack.py   # run from the repo root
uv add <pkg>                              # add a dependency (updates pyproject.toml + uv.lock)
```

- The project is virtual: `pyproject.toml` has no build system, so uv installs only the dependencies. Python is pinned to 3.14 in `.python-version`.

- Run from the repo root. Every module uses cwd-relative paths for caches, credentials and output dirs.
- `.streamlit/config.toml` turns on HTTPS with `cert.pem`/`key.pem` in the repo root (gitignored). The Spotify OAuth page redirects to `https://127.0.0.1:8501/spotify_oauth`, so those files need to exist for the app to serve over HTTPS.
- There is no real test suite, linter or build. `pages/test_spotify_streamlit_util.py` is a Streamlit page and pytest isn't a dependency. To verify a change, run the app and use the affected page. For Beat Tapper, open the HTML in a browser.

## Architecture

### Streamlit app
- `copperknob_hack.py` is the entry point. It builds the sidebar with `st.navigation`, grouping the pages under headings (`PAGES`). That turns off Streamlit's automatic `pages/` discovery, so **a new page file must be added to `PAGES`** or it won't appear. Each file in `pages/` is an independent page, and some filenames contain spaces. Spotify OAuth keeps `url_path="spotify_oauth"`, because Spotify's redirect URI points there.
- Shared helpers live as top-level modules in the repo root and are imported directly by pages, e.g. `import spotify_util`:
  - `spotify_util.py`: Spotify Web API calls with a JSON file cache under `spotify_cache/`. Functions take a `headers` dict.
  - `spotify_streamlit_util.py`: gets a token (cached in `spotify_web_token.txt` for 1 hour) and builds `get_headers()`. Also has count-it-out script helpers.
  - `google_sheet_util.py`: gspread service account authenticated **at import time** from a JSON key file. Defaults to the "Line Dance Origins" sheet. Pages can override the sheet through `render_sheet_selector_sidebar()`, which stores the choice in `st.session_state`.
  - `stepsheet_util.py`: the `Stepsheet` class, which fetches CopperKnob pages and caches them in `stepsheet_cache/`.
  - `wcldm_*.py`: parse, lookup and cleanup scripts behind `pages/wcldm_match_curator.py`.
  - `music_catalog.py`: scans local audio folders, reading tags with mutagen and analyzing with librosa (BPM, beats, key, loudness, meter, swing). It writes one cached JSON per file to `music_catalog/records/`, keyed by a hash of the path. A file is re-analyzed only when its size, mtime or `ANALYSIS_VERSION` changes. Fields derived from stored data (e.g. `tempo_drift` from `beats`) are computed in `add_derived()` on load rather than stored, so adding one needs no re-scan. Likewise meter and swing feel are derived from the stored raw `onset_profile` and `meter_scores`, so their thresholds can be tuned without re-scanning. It doubles as a CLI: `uv run python music_catalog.py [folders] [--workers N] [--tags-only]`. `pages/music catalog.py` browses the records and launches scans as a background subprocess, tracking progress through `music_catalog/scan_status.json`.
  - `m4d_lookup.py`: matches catalog songs to music4dance.net and records their dance-style votes. It reads one artist page per artist (`/song/artist?name=`), 2 s apart, because music4dance's robots.txt disallows `/song/filterSearch` and `/api/`. Don't switch it to search. Results go to `music_catalog/m4d_matches.json`, which the catalog page joins on. Lookups run one artist at a time from `pages/m4d review.py`, where matches are also confirmed, rejected or picked by hand (a `review` field that re-checks leave alone). The user removed the whole-catalog batch run on purpose, so don't add it back. `pages/find new songs.py` only *builds* music4dance search links for the user's browser (the tool must not fetch search). It reads single song pages for store ids and builds buy links with music4dance's own affiliate tags (`ITUNES_AFFILIATE`, `AMAZON_TAG`), so purchases credit the site.
  - `copperknob_api.py`: client for the CopperKnob API (`https://api.copperknob.co.uk/v1/docs`, Bearer token in `COPPERKNOB_API_TOKEN` or the gitignored `copperknob_api_token.txt`). It searches stepsheets by title, music or choreographer and lists the most popular, returning metadata only. Its terms forbid reproducing count-by-count steps or bulk mirroring, and require crediting CopperKnob with a link to each dance's page. Only searches the user runs are cached. `pages/find new songs.py` uses it, and older pages still read CopperKnob's web pages directly.
  - `song_previews.py`: looks songs up on the iTunes Search API (no key; keep to ~20 searches a minute, `SEARCH_DELAY_S`) and analyzes the 30 s preview with `music_catalog.analyze_audio` via the bundled ffmpeg. It keeps only the numbers (BPM, meter, feel, key, plus the raw `onset_profile`/`meter_scores`) in `music_catalog/previews.json` and deletes the clip. Spotify no longer serves previews or audio features to apps like this one (November 2024), so don't build on `preview_url` or `audio-features`. `pages/find new songs.py` plays the preview and shows its analysis in the buy panel.
  - `popularity.py`: a familiarity score from Billboard Hot 100 history (public mhollingshead dataset, era-weighted to 1975–95) and Last.fm listener counts (API key in `LASTFM_API_KEY` or the gitignored `lastfm_api_key.txt`). It also holds the user's priority tiers in `music_catalog/ratings.json`, which are set on `pages/rate songs.py`.
  - `tempo_ramp.py`: pitch-preserving tempo ramps. It renders in one ffmpeg pass through the Rubber Band filter, with `asendcmd` changing the tempo at each beat-aligned segment boundary, so there are no seams. `warp_times()` maps original beat times to output times. It uses the ffmpeg bundled with imageio-ffmpeg (`tempo_ramp.ffmpeg_exe()`), because there's no system ffmpeg on this machine. `pages/tempo ramp.py` is the UI.
  - `tempo_ramp_web.html` (repo root) is a standalone browser port for the public, meant for static hosting (e.g. zielund.com). It works on the visitor's own file, which is never uploaded. It ports librosa's beat tracker and `plan_ramp`/`warp_times` to JS, and stretches with Signalsmith Stretch (MIT), inlined at the end of the file and driven through its WASM exports (one added line exposes `SignalsmithStretchWasm`). MP3 output uses LAME compiled to WASM (wasm-media-encoders, MIT; LAME itself is LGPL, so keep its notice and source link), inlined as base64 and passed to `WasmMediaEncoder.createEncoder` so nothing is fetched from unpkg. WAV is the other option. Keep it a single self-contained file with no network access.
- A page file must not share its name with a root module (e.g. `pages/tempo_ramp.py` next to `tempo_ramp.py`): Streamlit puts `pages/` on the import path, so the page would import itself. Name pages with spaces instead.
- Secrets and local data are gitignored: `.environ.sh` (e.g. `SPOTIFY_SECRET`), `copperknob_api_token.txt`, `lastfm_api_key.txt`, the Google service-account JSON, `*.pem`, `.streamlit/secrets.toml`, and the cache and output dirs. Medley splicer sound effects (third-party MP3s, default record scratch) live in the gitignored `medley_sfx/`, never in `library/`, which GitHub Pages publishes. See `.gitignore` before adding new generated paths.

### Beat Tapper (most active area, see git log)
- `pages/beat_tapper_builder.py` is the Streamlit builder. It detects beats with librosa, lets you curate them in a textarea with a click-track preview, and manages the library. Its module docstring describes the file layout.
- Source HTML lives in the repo root: `beat_tapper_player.html` (the game) and `beat_tapper_recorder.html` (tap-along recorder). Both are single self-contained files with inline JS and no build step.
- There are two libraries:
  - `beat_tapper_html/library/` (gitignored, local): `{slug}.mp3`, `{slug}.json` (the editable source of truth: base beats, intro/outro skip, double_time), and the generated `{slug}.js` (base64 audio + effective beats). The builder copies the player HTML into `beat_tapper_html/`.
  - `library/` at the repo root (committed, served by GitHub Pages): a Spotify-only version with no audio. It is regenerated by the builder's "Publish Spotify library" button, then committed and pushed. Don't hand-edit it.
- Player loading contract:
  - `library/index.js` sets `window.CK_SONGS`.
  - Each `{slug}.js` calls `window.CK_LOAD(slug, data)`, which fills `window.CK_REGISTRY`.
  - A "phone bundle" (`build_phone_bundle`) inlines songs into a single HTML using `window.CK_BUNDLED`/`window.CK_PRELOAD`, so the player skips loading scripts dynamically.
  - Keep all three paths working when you change the data shape.
- `index.html` redirects to `beat_tapper_player.html` for Pages.
- Spotify in the player uses PKCE OAuth with a built-in default client ID. It keeps all client state in `localStorage` under `ck_*` keys: tokens, preferred device, per-device latency offsets and step threshold.

## Environment notes
- On Windows the default shell is PowerShell 5.1: no `&&`. Use `; if ($?) { ... }`.
- Commits follow the pattern `<Area>: <imperative summary>` for feature areas (e.g. `Beat Tapper: ...`, `Medley splicer: ...`).
