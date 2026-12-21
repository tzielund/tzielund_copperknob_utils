"""Browse the local music catalog built by `music_catalog.py`.

The page reads the per-song JSON records in `music_catalog/records/`, so it
shows partial results while a scan is still running. Scans run as a separate
background process (they take a while for a big collection) and keep going if
this page is closed.
"""

import os
import subprocess
import sys
import time
from pathlib import Path

import pandas as pd
import streamlit as st

import music_catalog as mc

st.set_page_config(page_title="Music Catalog", layout="wide")
st.title("Music Catalog")

LOG_PATH = mc.CATALOG_DIR / "scan.log"
DRIFT_SLIDER_MAX = 25  # percent; the right end of the drift slider means "no upper limit"
STALE_AFTER_S = 180  # a "running" status this old means the scanner died


# ─── scan control ───────────────────────────────────────────────────────────

def scan_is_running(status: dict) -> bool:
    return status.get("state") == "running" and time.time() - status.get("updated", 0) < STALE_AFTER_S


def start_scan(roots: list[str], workers: int, tags_only: bool) -> None:
    mc.CATALOG_DIR.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, "music_catalog.py", *roots, "--workers", str(workers)]
    if tags_only:
        cmd.append("--tags-only")
    log = open(LOG_PATH, "w", encoding="utf-8")
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, creationflags=flags,
                     env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    # Mark it running right away so a quick rerun doesn't start a second scan.
    mc.write_status(state="running", started=time.time(), updated=time.time(),
                    files=0, total=0, done=0, failed=0, current="starting…", roots=roots)


status = mc.read_status()
running = scan_is_running(status)

with st.expander("Scan", expanded=running or not mc.RECORDS_DIR.exists()):
    if running:
        total, done = status.get("total", 0), status.get("done", 0)
        elapsed = time.time() - status.get("started", time.time())
        eta = f", about {elapsed / done * (total - done) / 60:.0f} min left" if done else ""
        st.progress(done / total if total else 0.0,
                    text=f"Scanning: {done} of {total} files{eta}. Now: {status.get('current', '')}")
        if st.button("Refresh"):
            st.rerun()
    else:
        if status.get("state") == "finished":
            st.caption(f"Last scan finished {time.strftime('%Y-%m-%d %H:%M', time.localtime(status['updated']))}: "
                       f"{status.get('done', 0)} file(s) processed, {status.get('failed', 0)} with errors.")
        elif status.get("state") == "running":
            st.warning("The last scan stopped without finishing. Starting a new one resumes where it left off.")
        roots_text = st.text_area("Folders to scan (one per line)",
                                  "\n".join(str(r) for r in mc.DEFAULT_ROOTS))
        c1, c2 = st.columns(2)
        workers = c1.number_input("Parallel workers", 1, os.cpu_count() or 1,
                                  max(1, (os.cpu_count() or 2) - 1))
        tags_only = c2.checkbox("Tags only (skip audio analysis)", False,
                                help="Fast. Audio analysis can be added by a later full scan.")
        st.caption("Only new or changed files are processed. A full analysis takes about 3–4 s per song "
                   "per worker the first time.")
        if st.button("Start scan", type="primary"):
            roots = [r.strip() for r in roots_text.splitlines() if r.strip()]
            start_scan(roots, int(workers), tags_only)
            st.rerun()
    if LOG_PATH.exists():
        with st.popover("Scan log"):
            st.code("\n".join(LOG_PATH.read_text(encoding="utf-8", errors="replace").splitlines()[-30:]))


# ─── catalog ────────────────────────────────────────────────────────────────

@st.cache_data(ttl=15, show_spinner="Loading catalog…")
def load_catalog() -> pd.DataFrame:
    records = mc.load_all_records()
    df = pd.DataFrame(records, columns=[*mc.CSV_COLUMNS, "beats"])
    df = df[[Path(p).exists() for p in df["path"]]] if len(df) else df
    for col in ["duration_s", "bpm", "tempo_drift", "tempo_min_bpm", "tempo_max_bpm",
                "tempo_variation", "beat_count", "first_beat_s",
                "key_confidence", "rms_db", "peak_db", "dynamic_range_db", "bitrate_kbps"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df["year"] = pd.to_numeric(df["year"], errors="coerce").astype("Int64")
    for col in ["artist", "title", "album", "albumartist", "genre", "key", "error"]:
        df[col] = df[col].fillna("")
    return df.sort_values(["artist", "album", "tracknumber", "title"], key=lambda s: s.astype(str).str.lower())


df = load_catalog()
if df.empty:
    st.info("No catalog yet. Start a scan above.")
    st.stop()

analyzed = df[df["analyzed"] == True]  # noqa: E712 - column may hold NaN
m1, m2, m3, m4 = st.columns(4)
m1.metric("Songs", f"{len(df):,}")
m2.metric("Analyzed", f"{len(analyzed):,}")
m3.metric("Artists", f"{df['artist'].replace('', pd.NA).nunique():,}")
m4.metric("Total time", f"{df['duration_s'].sum() / 3600:.1f} h")

# Filters
with st.sidebar:
    st.header("Filter")
    query = st.text_input("Search title / artist / album")
    artists = st.multiselect("Artist", sorted(a for a in df["artist"].unique() if a))
    genres = st.multiselect("Genre", sorted(g for g in df["genre"].unique() if g))
    keys = st.multiselect("Key", sorted(k for k in df["key"].unique() if k))
    bpm_range = st.slider("BPM", 40, 220, (40, 220))
    half_double = st.checkbox("Also match half / double time", True,
                              help="Beat trackers often report half or double the felt tempo.")
    drift_range = st.slider(
        "Tempo drift (%)", 0, DRIFT_SLIDER_MAX, (0, DRIFT_SLIDER_MAX),
        help="How far the tempo moves between the slowest and fastest stretches of the song "
             "(32-beat windows). A typical song is ~3%; over 10% has real tempo changes, a "
             "free-time intro or distinct sections. Drag the left end up to find variable-tempo "
             "songs, or the right end down to keep only steady ones. "
             f"{DRIFT_SLIDER_MAX}% at the right end means no upper limit.")
    max_var = st.slider("Max tempo variation", 0.0, 0.3, 0.3, 0.01,
                        help="Beat-to-beat jitter in the beat spacing. It is high for fast songs "
                             "even at a steady tempo, so prefer Tempo drift for finding tempo changes.")
    show = st.radio("Show", ["All", "Analyzed only", "Not analyzed", "Errors"], horizontal=True)

view = df
if query:
    q = query.lower()
    view = view[view[["title", "artist", "album"]].apply(
        lambda r: any(q in str(v).lower() for v in r), axis=1)]
if artists:
    view = view[view["artist"].isin(artists)]
if genres:
    view = view[view["genre"].isin(genres)]
if keys:
    view = view[view["key"].isin(keys)]
if bpm_range != (40, 220):
    lo, hi = bpm_range
    in_range = view["bpm"].between(lo, hi)
    if half_double:
        in_range |= (view["bpm"] * 2).between(lo, hi) | (view["bpm"] / 2).between(lo, hi)
    view = view[in_range]
if drift_range != (0, DRIFT_SLIDER_MAX):
    drift_pct = view["tempo_drift"] * 100
    keep = drift_pct >= drift_range[0]
    if drift_range[1] < DRIFT_SLIDER_MAX:
        keep &= drift_pct <= drift_range[1]
    view = view[keep]
if max_var < 0.3:
    view = view[view["tempo_variation"] <= max_var]
if show == "Analyzed only":
    view = view[view["analyzed"] == True]  # noqa: E712
elif show == "Not analyzed":
    view = view[view["analyzed"] != True]  # noqa: E712
elif show == "Errors":
    view = view[view["error"] != ""]

st.caption(f"{len(view):,} of {len(df):,} songs match. "
           "Click the box at the left of a row to play that song.")

event = st.dataframe(
    view.drop(columns=["beats", "analyzed", "sample_rate", "albumartist", "composer", "discnumber"]),
    hide_index=True,
    width="stretch",
    on_select="rerun",
    selection_mode="single-row",
    column_config={
        "duration_s": st.column_config.NumberColumn("Length (s)", format="%.0f"),
        "bpm": st.column_config.NumberColumn("BPM", format="%.1f"),
        "bpm_tag": "BPM (tag)",
        "tempo_drift": st.column_config.NumberColumn(
            "Tempo drift", format="percent",
            help="Spread between the slowest and fastest 32-beat stretches."),
        "tempo_min_bpm": st.column_config.NumberColumn("Slowest BPM", format="%.0f"),
        "tempo_max_bpm": st.column_config.NumberColumn("Fastest BPM", format="%.0f"),
        "tempo_variation": st.column_config.NumberColumn("Tempo var.", format="%.3f"),
        "first_beat_s": st.column_config.NumberColumn("First beat (s)", format="%.2f"),
        "key_confidence": st.column_config.NumberColumn("Key conf.", format="%.2f"),
        "rms_db": st.column_config.NumberColumn("Loudness (dB)", format="%.1f"),
        "peak_db": st.column_config.NumberColumn("Peak (dB)", format="%.1f"),
        "dynamic_range_db": st.column_config.NumberColumn("Dyn. range (dB)", format="%.1f"),
        "bitrate_kbps": "kbps",
        "year": st.column_config.NumberColumn("Year", format="%d"),
    },
)

# Selected song: the player sits right under the table so it's in view.
rows = event.selection.rows if event and event.selection else []
if rows:
    song = view.iloc[rows[0]]
    with st.container(border=True):
        st.markdown(f"**▶ {song['title']}** — {song['artist']}"
                    + (f" · *{song['album']}*" if song["album"] else ""))
        st.audio(song["path"], autoplay=True)
        details = [song["path"]]
        if pd.notna(song["bpm"]):
            details.insert(0, f"{song['bpm']:.1f} BPM · first beat {song['first_beat_s']:.2f} s")
        st.caption(" · ".join(details))
        if song["error"]:
            st.error(song["error"])

st.download_button("Download filtered CSV",
                   view[mc.CSV_COLUMNS].to_csv(index=False).encode("utf-8-sig"),
                   file_name="music_catalog.csv", mime="text/csv")

# BPM distribution
if len(analyzed):
    st.subheader("BPM distribution")
    chart_df = view.dropna(subset=["bpm"])
    st.vega_lite_chart(
        chart_df[["bpm"]],
        {
            "mark": "bar",
            "encoding": {
                "x": {"field": "bpm", "type": "quantitative", "bin": {"step": 5}, "title": "BPM"},
                "y": {"aggregate": "count", "type": "quantitative", "title": "Songs"},
            },
        },
        width="stretch",
    )
