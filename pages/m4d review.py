"""Review music4dance matches one artist at a time.

music4dance is organized by artist (see m4d_lookup.py), so this page walks the
catalog artist by artist. For the selected artist it can run the automatic
lookup, then shows each song's match with a link to its music4dance page, and
lets you confirm it, reject it, or pick the right song from the artist's
music4dance list. Reviews are saved in music_catalog/m4d_matches.json, and
re-checking an artist leaves reviewed songs alone.
"""

import time
from pathlib import Path

import streamlit as st

import m4d_lookup as m4d
import music_catalog as mc

st.set_page_config(page_title="music4dance Review", layout="wide")
st.title("music4dance Review")

REVIEW_LABELS = {"confirmed": "✓ confirmed", "manual": "✓ picked by hand", "rejected": "✗ not on music4dance"}
STATUS_LABELS = {"not_found": "title not found", "no_artist": "artist not on music4dance",
                 "error": "lookup failed", "rejected": "not on music4dance"}
ARTIST_FILTERS = ["All", "Needs a check", "Has matches to review", "Has songs without a match"]


@st.cache_data(ttl=60, show_spinner="Loading catalog…")
def load_records() -> list[dict]:
    keep = ("path", "title", "artist", "albumartist", "album", "year", "bpm", "meter", "feel", "tracknumber")
    return [{k: r.get(k) for k in keep} for r in mc.load_all_records()
            if Path(r["path"]).exists() and (r.get("artist") or r.get("albumartist"))]


def song_state(match: dict | None) -> str:
    if not match:
        return "unchecked"
    if match.get("review"):
        return "reviewed"
    return "to_review" if match["status"] == "found" else "no_match"


records = load_records()
matches = m4d.load_matches()
names = m4d.dance_names()

by_artist: dict[str, list[dict]] = {}
for r in records:
    by_artist.setdefault(m4d.main_artist(r), []).append(r)
summary = {}
for artist, songs in by_artist.items():
    states = [song_state(matches.get(s["path"])) for s in songs]
    summary[artist] = {s: states.count(s) for s in ("unchecked", "to_review", "no_match", "reviewed")}
    summary[artist]["songs"] = len(songs)

# ─── artist picker ──────────────────────────────────────────────────────────

with st.sidebar:
    show = st.radio("Show artists", ARTIST_FILTERS)
    order = st.radio("Sort by", ["Name", "Most songs"], horizontal=True)
    wanted = {"Needs a check": "unchecked", "Has matches to review": "to_review",
              "Has songs without a match": "no_match"}.get(show)
    artists = [a for a in by_artist if not wanted or summary[a][wanted]]
    artists.sort(key=(lambda a: a.lower()) if order == "Name" else (lambda a: (-summary[a]["songs"], a.lower())))
    st.caption(f"{len(artists):,} of {len(by_artist):,} artists")

if not artists:
    st.info("No artists match this filter.")
    st.stop()

ss = st.session_state
if ss.get("m4d_artist") not in artists:
    ss.m4d_artist = artists[0]


def step(delta: int) -> None:
    i = artists.index(ss.m4d_artist) if ss.m4d_artist in artists else 0
    ss.m4d_artist = artists[(i + delta) % len(artists)]


def artist_label(a: str) -> str:
    s = summary[a]
    parts = [f"{s['songs']} song{'s' * (s['songs'] != 1)}"]
    parts += [f"{s[k]} {label}" for k, label in
              (("unchecked", "unchecked"), ("to_review", "to review"), ("no_match", "no match")) if s[k]]
    return f"{a}  ({', '.join(parts)})"


c1, c2, c3 = st.columns([1, 6, 1], vertical_alignment="bottom")
c1.button("◀ Previous", on_click=step, args=(-1,), width="stretch")
c2.selectbox("Artist", artists, key="m4d_artist", format_func=artist_label)
c3.button("Next ▶", on_click=step, args=(1,), width="stretch")

artist = ss.m4d_artist
songs = sorted(by_artist[artist], key=lambda r: (str(r.get("album") or "").lower(), str(r.get("title") or "").lower()))
s = summary[artist]
st.caption(f"{s['songs']} songs · {s['reviewed']} reviewed · {s['to_review']} matches to review · "
           f"{s['no_match']} without a match · {s['unchecked']} not checked yet")

# music4dance artist pages for every name the lookup would try
candidates: list[str] = []
for r in songs:
    for name in m4d.artist_candidates(r):
        if name.lower() not in (c.lower() for c in candidates):
            candidates.append(name)
links = []
for name in candidates[:6]:
    cached = m4d.cached_artist_songs(name)
    note = "" if cached is None else (" (not on music4dance)" if not cached else f" ({len(cached)} songs)")
    links.append(f"[{name}]({m4d.artist_page_url(name)}){note}")
st.markdown("**music4dance artist pages:** " + " · ".join(links))

# ─── automatic check ────────────────────────────────────────────────────────

c1, c2 = st.columns([2, 3], vertical_alignment="center")
refresh = c2.checkbox("Re-fetch artist pages (ignore the 30-day cache)",
                      help="Use when songs or votes were added on music4dance recently.")
todo = [r for r in songs if not (matches.get(r["path"]) or {}).get("review")]
if c1.button(f"Check {len(todo)} song{'s' * (len(todo) != 1)} on music4dance", type="primary",
             disabled=not todo,
             help="Reads this artist's music4dance pages (2 s apart) and matches titles. Reviewed songs are "
                  "skipped." if todo else "Every song by this artist has been reviewed."):
    bar = st.progress(0.0, text="Checking music4dance…")
    for i, r in enumerate(todo, 1):
        try:
            # refresh only the first time each artist page is needed, not once per song
            result = m4d.lookup_record(r, refresh=refresh and i == 1)
        except Exception as e:  # network trouble: record it and keep going
            result = {"status": "error", "error": str(e), "checked": time.time()}
        m4d.save_match(r["path"], result)
        bar.progress(i / len(todo), text=f"Checked {i} of {len(todo)}: {r.get('title')}")
    st.rerun()

exact = [r for r in songs if song_state(matches.get(r["path"])) == "to_review"
         and matches[r["path"]].get("score") == 1.0]
if exact and st.button(f"Confirm all {len(exact)} exact-title matches"):
    for r in exact:
        m4d.set_review(r["path"], "confirmed")
    st.rerun()

# ─── songs ──────────────────────────────────────────────────────────────────

pick_pool: dict[str, tuple[dict, str]] = {}  # m4d id -> (song, artist name) from cached artist pages
for name in candidates:
    for song in m4d.cached_artist_songs(name) or []:
        pick_pool.setdefault(song["id"], (song, name))
matched_ids = {(matches.get(r["path"]) or {}).get("m4d_id") for r in songs}


def pick_label(song_id: str) -> str:
    song, _ = pick_pool[song_id]
    tempo = f" · {song['tempo']:.0f} BPM" if song.get("tempo") else ""
    return f"{song['title']} — {song['artist']}{tempo}"


for r in songs:
    path = r["path"]
    match = matches.get(path)
    key = mc.record_path(Path(path)).stem[:12]
    with st.container(border=True):
        left, mid, right = st.columns([3, 4, 3])
        left.markdown(f"**{r.get('title') or Path(path).stem}**")
        mine = [r.get("album") or "", str(r.get("year") or "")]
        if r.get("bpm"):
            mine.append(f"{r['bpm']:.0f} BPM" + (f" · {r['meter']}" if r.get("meter") else "")
                        + (f" · {r['feel']}" if r.get("feel") else ""))
        left.caption(" · ".join(x for x in mine if x))

        if not match:
            mid.caption("Not checked yet.")
        elif match["status"] == "found":
            tempo = f" · {match['tempo']:.0f} BPM" if match.get("tempo") else ""
            score = match.get("score")
            title_note = "" if score in (None, 1.0) else f" · title similarity {score:.0%}"
            mid.markdown(f"[{match['m4d_title']} — {match['m4d_artist']}]({match['url']}){tempo}{title_note}")
            mid.caption(m4d.styles_text(match.get("votes", {}), names, limit=6) or "No dance votes yet.")
        else:
            tried = ", ".join(match.get("artists_tried") or [])
            mid.caption(STATUS_LABELS.get(match["status"], match["status"])
                        + (f" (tried: {tried})" if tried else "")
                        + (f" — {match['error']}" if match.get("error") else ""))

        review = (match or {}).get("review")
        if review:
            right.markdown(REVIEW_LABELS[review])
            if right.button("Undo review", key=f"undo_{key}"):
                m4d.set_review(path, None)
                st.rerun()
        elif match:
            b1, b2 = right.columns(2)
            if match["status"] == "found":
                if b1.button("✓ Correct", key=f"ok_{key}", width="stretch"):
                    m4d.set_review(path, "confirmed")
                    st.rerun()
                if b2.button("✗ Wrong", key=f"no_{key}", width="stretch",
                             help="Not this song; mark it as not on music4dance. Pick the right one below instead "
                                  "if it is there."):
                    m4d.set_review(path, "rejected")
                    st.rerun()
            elif b1.button("Not on m4d", key=f"no_{key}", width="stretch",
                           help="Confirm it isn't on music4dance, so lookups stop retrying it."):
                m4d.set_review(path, "rejected")
                st.rerun()
        if pick_pool:
            with right.popover("Pick the right song", width="stretch"):
                options = sorted(pick_pool, key=lambda i: pick_label(i).lower())
                choice = st.selectbox("music4dance song", options, format_func=pick_label, key=f"pick_{key}",
                                      index=options.index(match["m4d_id"])
                                      if (match or {}).get("m4d_id") in options else None,
                                      placeholder="Choose a song from the artist pages…")
                if st.button("Use this song", key=f"use_{key}", disabled=choice is None):
                    song, name = pick_pool[choice]
                    m4d.set_review(path, "manual", song=song, artist=name)
                    st.rerun()

unmatched = [i for i in pick_pool if i not in matched_ids]
if unmatched:
    with st.expander(f"music4dance songs by this artist not matched to your catalog ({len(unmatched)})"):
        for i in sorted(unmatched, key=lambda i: pick_label(i).lower()):
            song, _ = pick_pool[i]
            styles = m4d.styles_text(song.get("votes", {}), names, limit=3)
            st.markdown(f"[{pick_label(i)}]({m4d.DETAIL_URL + i})" + (f" — {styles}" if styles else ""))
