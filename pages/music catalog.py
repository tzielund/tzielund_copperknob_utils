"""Browse the local music catalog built by `music_catalog.py`.

The page reads the per-song JSON records in `music_catalog/records/`, so it
shows partial results while a scan is still running. Scans run as a separate
background process (they take a while for a big collection) and keep going if
this page is closed. music4dance dance-style votes (`m4d_lookup.py`, checked
artist by artist on the music4dance Review page) are joined onto the table.
"""

import os
import subprocess
import sys
import time
from pathlib import Path

import pandas as pd
import streamlit as st

import m4d_lookup as m4d
import music_catalog as mc
import popularity as pop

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


@st.fragment(run_every=3)
def scan_progress() -> None:
    """Progress bar that updates itself every few seconds while a scan runs.

    Only this fragment reruns, so the table and a playing song aren't disturbed.
    When the scan ends, the whole page reruns once to load the new songs.
    """
    status = mc.read_status()
    if not scan_is_running(status):
        st.rerun()
    total, done = status.get("total", 0), status.get("done", 0)
    elapsed = time.time() - status.get("started", time.time())
    eta = f", about {elapsed / done * (total - done) / 60:.0f} min left" if done else ""
    st.progress(done / total if total else 0.0,
                text=f"Scanning: {done} of {total} files{eta}. Now: {status.get('current', '')}")
    st.caption("New songs appear in the table when the scan finishes.")


status = mc.read_status()
running = scan_is_running(status)

with st.expander("Scan", expanded=running or not mc.RECORDS_DIR.exists()):
    if running:
        scan_progress()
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
def load_catalog(scan_key: tuple, m4d_key: float, pop_key: tuple) -> pd.DataFrame:
    # scan_key changes when a scan ends and m4d_key when lookups are saved, so new data loads right away.
    records = mc.load_all_records()
    df = pd.DataFrame(records, columns=[*mc.CSV_COLUMNS, "beats"])
    df = df[[Path(p).exists() for p in df["path"]]] if len(df) else df
    for col in ["duration_s", "bpm", "tempo_drift", "tempo_min_bpm", "tempo_max_bpm",
                "tempo_variation", "beat_count", "first_beat_s",
                "meter_confidence", "swing_8th", "swing_16th", "key_confidence", "rms_db", "peak_db", "dynamic_range_db", "bitrate_kbps"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df["year"] = pd.to_numeric(df["year"], errors="coerce").astype("Int64")
    for col in ["artist", "title", "album", "albumartist", "genre", "key", "meter", "feel", "error"]:
        df[col] = df[col].fillna("")
    matches, names = m4d.load_matches(), m4d.dance_names()
    found = [matches.get(p) if matches.get(p, {}).get("status") == "found" else None for p in df["path"]]
    df["m4d_styles"] = [m4d.styles_text(m["votes"], names) if m else "" for m in found]
    df["m4d_dances"] = [[names.get(k, k) for k in m["votes"]] if m else [] for m in found]
    df["m4d_tempo"] = pd.to_numeric(pd.Series([m.get("tempo") if m else None for m in found], index=df.index),
                                    errors="coerce")
    df["m4d_url"] = [m["url"] if m else "" for m in found]
    df["m4d_status"] = [matches.get(p, {}).get("status", "") for p in df["path"]]
    df["m4d_review"] = [matches.get(p, {}).get("review", "") for p in df["path"]]
    popularity, ratings = pop.load_popularity(), pop.load_ratings()
    tiers = [ratings.get(p, {}).get("tier") for p in df["path"]]
    df["priority"] = [f"{t} · {pop.TIERS[t]}" if isinstance(t, int) else (pop.TIERS[t] if t else "") for t in tiers]
    df["familiarity"] = pd.to_numeric(pd.Series([pop.familiarity(popularity.get(p)) for p in df["path"]],
                                                index=df.index), errors="coerce")
    bb = [(popularity.get(p) or {}).get("billboard") for p in df["path"]]
    lf = [(popularity.get(p) or {}).get("lastfm") for p in df["path"]]
    df["billboard_peak"] = pd.to_numeric(pd.Series([b["peak"] if b else None for b in bb], index=df.index), errors="coerce")
    df["lastfm_listeners"] = pd.to_numeric(pd.Series([x["listeners"] if x else None for x in lf], index=df.index),
                                           errors="coerce")
    return df.sort_values(["artist", "album", "tracknumber", "title"], key=lambda s: s.astype(str).str.lower())


df = load_catalog(("running",) if running else (status.get("state"), status.get("updated")),
                  m4d.MATCHES_PATH.stat().st_mtime if m4d.MATCHES_PATH.exists() else 0.0,
                  tuple(f.stat().st_mtime if f.exists() else 0.0 for f in (pop.POPULARITY_PATH, pop.RATINGS_PATH)))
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
    priorities = st.multiselect(
        "Priority", [f"{t} · {l}" if isinstance(t, int) else l for t, l in pop.TIERS.items()] + ["Not rated"],
        help="Your own tiers, set on the Rate Songs page.")
    min_familiarity = st.slider("Min familiarity", 0.0, 1.0, 0.0, 0.05,
                                help="0–1 from Billboard Hot 100 history (weighted to 1975–95) and Last.fm listeners.")
    artists = st.multiselect("Artist", sorted(a for a in df["artist"].unique() if a))
    genres = st.multiselect("Genre", sorted(g for g in df["genre"].unique() if g))
    keys = st.multiselect("Key", sorted(k for k in df["key"].unique() if k))
    m4d_dances = st.multiselect(
        "Dance style (music4dance)", sorted({d for ds in df["m4d_dances"] for d in ds}),
        help="Songs with at least one music4dance vote for any of these styles.")
    m4d_match = st.radio("music4dance match", ["Any", "Matched", "No match", "Not checked"], horizontal=True,
                         help="No match: looked up, but not found on music4dance (or the lookup failed).")
    meters = st.multiselect("Meter", ["3/4", "4/4", "uncertain"],
                            help="Beats per bar, from how accents and chord changes group. "
                                 "12/8 songs tracked on their triplet pulse show as 3/4.")
    feels = st.multiselect("Feel", ["straight", "swung 8ths", "swung 16ths", "triplet", "uncertain"],
                           help="Swung 8ths: shuffle / swing (ECS, jive, blues). Swung 16ths: funk-style "
                                "swing, or swung 8ths with the BPM detected at half speed.")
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
if priorities:
    view = view[view["priority"].replace("", "Not rated").isin(priorities)]
if min_familiarity > 0:
    view = view[view["familiarity"] >= min_familiarity]
if m4d_dances:
    wanted = set(m4d_dances)
    view = view[view["m4d_dances"].apply(lambda ds: bool(wanted.intersection(ds)))]
if m4d_match == "Matched":
    view = view[view["m4d_status"] == "found"]
elif m4d_match == "No match":
    view = view[~view["m4d_status"].isin(["found", ""])]
elif m4d_match == "Not checked":
    view = view[view["m4d_status"] == ""]
if meters:
    view = view[view["meter"].replace("", "uncertain").isin(meters) & (view["analyzed"] == True)]  # noqa: E712
if feels:
    view = view[view["feel"].replace("", "uncertain").isin(feels) & (view["analyzed"] == True)]  # noqa: E712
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
    view.drop(columns=["beats", "m4d_dances", "m4d_status", "m4d_review", "analyzed", "sample_rate", "albumartist", "composer", "discnumber"]),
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
        "meter": "Meter",
        "meter_confidence": st.column_config.NumberColumn(
            "Meter conf.", format="%.2f", help="0–1: how clearly 3 or 4 beat grouping wins."),
        "feel": "Feel",
        "swing_8th": st.column_config.NumberColumn(
            "Swing (8ths)", format="%.2f", help="Long:short ratio of 8th notes. 1.0 straight, 2.0 full triplet swing."),
        "swing_16th": st.column_config.NumberColumn(
            "Swing (16ths)", format="%.2f", help="Long:short ratio at the 16th-note level."),
        "key_confidence": st.column_config.NumberColumn("Key conf.", format="%.2f"),
        "rms_db": st.column_config.NumberColumn("Loudness (dB)", format="%.1f"),
        "peak_db": st.column_config.NumberColumn("Peak (dB)", format="%.1f"),
        "dynamic_range_db": st.column_config.NumberColumn("Dyn. range (dB)", format="%.1f"),
        "bitrate_kbps": "kbps",
        "priority": "Priority",
        "familiarity": st.column_config.ProgressColumn("Familiarity", min_value=0.0, max_value=1.0, format="%.2f"),
        "billboard_peak": st.column_config.NumberColumn("Hot 100 peak", format="#%d"),
        "lastfm_listeners": st.column_config.NumberColumn("Last.fm listeners", format="localized"),
        "m4d_styles": st.column_config.TextColumn(
            "music4dance styles", help="Net votes per dance style on music4dance.net (top 4)."),
        "m4d_tempo": st.column_config.NumberColumn("m4d BPM", format="%.0f"),
        "m4d_url": st.column_config.LinkColumn("m4d", display_text="open"),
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
            details.insert(0, f"{song['bpm']:.1f} BPM · first beat {song['first_beat_s']:.2f} s"
                              + (f" · {song['meter']}" if song["meter"] else "")
                              + (f" · {song['feel']}" if song["feel"] else ""))
        st.caption(" · ".join(details))
        if song["m4d_styles"]:
            st.markdown(f"**music4dance:** {song['m4d_styles']} · [song page]({song['m4d_url']})")
        elif song["m4d_status"]:
            st.caption({"not_found": "Not found on music4dance (artist is there, this title isn't).",
                        "no_artist": "Artist not found on music4dance.",
                        "rejected": "Not on music4dance (automatic match rejected on the music4dance review page).",
                        "error": "music4dance lookup failed; try again."}.get(song["m4d_status"], ""))
        if song["m4d_review"]:
            st.caption("music4dance match reviewed by hand; change it on the music4dance Review page.")
        elif st.button("Look up on music4dance" if not song["m4d_status"] else "Look up again",
                     help="Checks just this song. To check and review an artist's songs together, "
                          "use the music4dance Review page."):
            with st.spinner("Checking music4dance…"):
                m4d.save_match(song["path"], m4d.lookup_record(song.to_dict(), refresh=True))
            st.rerun()
        if song["error"]:
            st.error(song["error"])

st.download_button("Download filtered CSV",
                   view[[*mc.CSV_COLUMNS, "priority", "familiarity", "billboard_peak", "lastfm_listeners",
                         "m4d_styles", "m4d_tempo", "m4d_url"]].to_csv(index=False).encode("utf-8-sig"),
                   file_name="music_catalog.csv", mime="text/csv")

# Distribution of one metric across the filtered songs
def _rhythm(row) -> str:
    return f"{row['meter'] or '?'} · {row['feel'] or 'uncertain'}"


# label -> (kind, function of the filtered view returning a Series of values, axis title / bin step)
DISTRIBUTIONS = {
    "Dance style (music4dance)": ("cat", lambda v: v["m4d_dances"].explode().dropna()),
    "Rhythm (meter · feel)": ("cat", lambda v: v[v["analyzed"] == True].apply(_rhythm, axis=1)),  # noqa: E712
    "Feel": ("cat", lambda v: v[v["analyzed"] == True]["feel"].replace("", "uncertain")),  # noqa: E712
    "Meter": ("cat", lambda v: v[v["analyzed"] == True]["meter"].replace("", "uncertain")),  # noqa: E712
    "Priority": ("cat", lambda v: v["priority"].replace("", "Not rated")),
    "Key": ("cat", lambda v: v["key"][v["key"] != ""]),
    "Genre": ("cat", lambda v: v["genre"][v["genre"] != ""]),
    "Decade": ("cat", lambda v: (v["year"].dropna() // 10 * 10).astype(int).astype(str) + "s"),
    "BPM": ("num", lambda v: v["bpm"].dropna(), 5),
    "music4dance tempo": ("num", lambda v: v["m4d_tempo"].dropna(), 5),
    "Swing ratio (8ths)": ("num", lambda v: v["swing_8th"].dropna(), 0.1),
    "Tempo drift (%)": ("num", lambda v: (v["tempo_drift"] * 100).dropna(), 1),
    "Familiarity": ("num", lambda v: v["familiarity"].dropna(), 0.05),
    "Length (min)": ("num", lambda v: (v["duration_s"] / 60).dropna(), 0.5),
}
CATEGORY_LIMIT = 25  # longer category lists (genre) keep the most common and fold the rest into "Other"

st.subheader("Distribution")
metric = st.selectbox("Show the distribution of", list(DISTRIBUTIONS), index=list(DISTRIBUTIONS).index("BPM"))
kind, values_of, *rest = DISTRIBUTIONS[metric]
values = values_of(view)
if metric == "Dance style (music4dance)":
    with_data = int((view["m4d_dances"].str.len() > 0).sum())
    st.caption(f"{with_data:,} of {len(view):,} filtered songs have music4dance votes; "
               "a song counts once under each style it has votes for.")
else:
    st.caption(f"{len(values):,} of {len(view):,} filtered songs have a value.")

if values.empty:
    st.info("No data for this metric among the filtered songs.")
elif kind == "cat":
    counts = values.value_counts()
    if len(counts) > CATEGORY_LIMIT:
        counts = pd.concat([counts.iloc[:CATEGORY_LIMIT - 1],
                            pd.Series({"Other": counts.iloc[CATEGORY_LIMIT - 1:].sum()})])
    chart_df = counts.rename_axis("value").reset_index(name="songs")
    chart_df["share"] = chart_df["songs"] / len(view)
    st.vega_lite_chart(
        chart_df,
        {
            "height": max(120, 26 * len(chart_df)),
            "mark": {"type": "bar", "cornerRadiusEnd": 4, "tooltip": True},
            "encoding": {
                "y": {"field": "value", "type": "nominal", "title": None,
                      "sort": {"field": "songs", "order": "descending"}},
                "x": {"field": "songs", "type": "quantitative", "title": "Songs"},
                "tooltip": [{"field": "value", "title": metric},
                            {"field": "songs", "title": "Songs"},
                            {"field": "share", "title": "Share of filtered", "format": ".0%"}],
            },
        },
        width="stretch",
    )
else:
    step = rest[0]
    st.vega_lite_chart(
        pd.DataFrame({"value": values.astype(float)}),
        {
            "mark": {"type": "bar", "cornerRadiusEnd": 4, "tooltip": True},
            "encoding": {
                "x": {"field": "value", "type": "quantitative", "bin": {"step": step}, "title": metric},
                "y": {"aggregate": "count", "type": "quantitative", "title": "Songs"},
            },
        },
        width="stretch",
    )
