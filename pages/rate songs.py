"""Rate catalog songs into priority tiers, one quick click per song.

Songs come most familiar first (Billboard Hot 100 + Last.fm, see popularity.py),
so the "everyone knows it" tier fills fast and the deep tracks come later. Each
song plays a clip from about a third of the way in, where the chorus often is.
Ratings are saved to music_catalog/ratings.json right away.
"""

import random
from pathlib import Path

import streamlit as st

import m4d_lookup as m4d
import music_catalog as mc
import popularity as pop

st.set_page_config(page_title="Rate Songs", layout="wide")
st.title("Rate Songs")

CLIP_START_FRACTION = 0.3
LIKELY_KNOWN = 0.6  # familiarity at or above this gets a "probably well known" hint


@st.cache_data(ttl=60, show_spinner="Loading catalog…")
def load_songs() -> list[dict]:
    popularity, matches = pop.load_popularity(), m4d.load_matches()
    names = m4d.dance_names()
    songs = []
    for r in mc.load_all_records():
        if not Path(r["path"]).exists():
            continue
        entry = popularity.get(r["path"])
        match = matches.get(r["path"], {})
        songs.append({
            "path": r["path"], "title": r.get("title", ""), "artist": r.get("artist", ""),
            "album": r.get("album", ""), "year": r.get("year", ""), "duration": r.get("duration_s") or 0,
            "familiarity": pop.familiarity(entry), "billboard": (entry or {}).get("billboard"),
            "lastfm": (entry or {}).get("lastfm"),
            "styles": m4d.styles_text(match.get("votes", {}), names) if match.get("status") == "found" else "",
        })
    return songs


songs = load_songs()
ratings = pop.load_ratings()
ss = st.session_state
ss.setdefault("rate_skipped", set())
ss.setdefault("rate_history", [])

with st.sidebar:
    order = st.radio("Order", ["Most familiar first", "Least familiar first", "Random"])
    if st.button("Bring back skipped songs", disabled=not ss.rate_skipped):
        ss.rate_skipped = set()
        st.rerun()

# Progress
counts = {t: 0 for t in pop.TIERS}
for r in ratings.values():
    counts[r["tier"]] = counts.get(r["tier"], 0) + 1
checked = sum(1 for s in songs if s["familiarity"] is not None)
cols = st.columns(len(pop.TIERS) + 1)
cols[0].metric("Rated", f"{len(ratings):,} / {len(songs):,}")
for col, (tier, label) in zip(cols[1:], pop.TIERS.items()):
    col.metric(label, counts.get(tier, 0))
if checked == 0:
    st.warning("No popularity data yet, so songs come in catalog order. Run `uv run python popularity.py` "
               "(add a Last.fm API key first for album tracks).")

queue = [s for s in songs if s["path"] not in ratings and s["path"] not in ss.rate_skipped]
if order == "Random":
    random.Random(len(ratings)).shuffle(queue)
else:
    known = lambda s: s["familiarity"] if s["familiarity"] is not None else -1  # noqa: E731
    queue.sort(key=lambda s: (known(s), str(s["artist"]).lower()), reverse=(order == "Most familiar first"))

if not queue:
    st.success("Every song is rated (or skipped for now).")
    st.stop()

song = queue[0]
with st.container(border=True):
    st.subheader(f"{song['title']} — {song['artist']}")
    meta = [x for x in (song["album"], str(song["year"] or "")) if x]
    st.caption(" · ".join(meta))
    evidence = []
    if song["billboard"]:
        b = song["billboard"]
        evidence.append(f"Billboard Hot 100 **#{b['peak']}** ({b['first'][:4]}, {b['weeks']} weeks)")
    if song["lastfm"]:
        evidence.append(f"Last.fm **{song['lastfm']['listeners']:,}** listeners")
    if song["styles"]:
        evidence.append(f"music4dance: {song['styles']}")
    if evidence:
        st.markdown(" · ".join(evidence))
    if song["familiarity"] is not None:
        hint = " — probably well known" if song["familiarity"] >= LIKELY_KNOWN else ""
        st.progress(song["familiarity"], text=f"Familiarity {song['familiarity']:.2f}{hint}")
    st.audio(song["path"], start_time=int(song["duration"] * CLIP_START_FRACTION), autoplay=True)


def rate(tier) -> None:
    pop.set_rating(song["path"], tier)
    ss.rate_history.append(song["path"])


buttons = st.columns(len(pop.TIERS))
for col, (tier, label) in zip(buttons, pop.TIERS.items()):
    prefix = f"{tier} · " if isinstance(tier, int) else ""
    if col.button(prefix + label, key=f"rate_{tier}", width="stretch",
                  type="primary" if tier == 1 and (song["familiarity"] or 0) >= LIKELY_KNOWN else "secondary"):
        rate(tier)
        st.rerun()

c1, c2, _ = st.columns([1, 1, 4])
if c1.button("Skip for now"):
    ss.rate_skipped.add(song["path"])
    st.rerun()
if c2.button("Undo last", disabled=not ss.rate_history):
    pop.set_rating(ss.rate_history.pop(), None)
    st.rerun()

with st.expander(f"Up next ({len(queue) - 1:,} more)"):
    for s in queue[1:11]:
        fam = f"{s['familiarity']:.2f}" if s["familiarity"] is not None else "–"
        st.write(f"{fam} · {s['title']} — {s['artist']}")
