"""Find new songs for the catalog on CopperKnob and music4dance, and buy them through music4dance's links.

1. Find a dance on CopperKnob (copperknob_api.py): search dances by title, music
   or choreographer, or list the most popular. Each result links to its
   CopperKnob page, as the API terms require. "Buy this song" splits the dance's
   music line into song and artist, finds it on music4dance (one artist page),
   and shows the buy links. "Find similar" starts a swap search from it.
2. Find a swap song on music4dance: start from a catalog song (or a dance style
   and tempo) and open music4dance's song search for that style and tempo range
   in your browser. The app only builds the link: music4dance's robots.txt keeps
   automated clients out of its search (see m4d_lookup.py). For a catalog song
   you can also list the CopperKnob dances that use it.
3. Buy a song: from step 1, or paste the link of a music4dance song page. You can
   hear its 30 s iTunes preview and see the BPM, meter, feel and key measured from
   it (song_previews.py) before buying. The buy links carry music4dance's own
   Apple and Amazon affiliate tags, the same as the buttons on its site, so the
   purchase credits music4dance.
"""

import streamlit as st

import copperknob_api as ck
import m4d_lookup as m4d
import music_catalog as mc
import song_previews as sp

st.set_page_config(page_title="Find New Songs", layout="wide")
st.title("Find New Songs")

TEMPO_RANGE = (40, 220)
TEMPO_TOLERANCE = 0.06  # ± around the reference song's BPM, as in the medley splicer
CK_TYPES = {"Dance title": "title", "Music": "music", "Choreographer": "choreographer", "Anything": "all"}


@st.cache_data(ttl=60, show_spinner="Loading catalog…")
def load_catalog() -> dict[str, dict]:
    """Catalog song label -> title, artist, bpm, meter, feel, top music4dance dance code."""
    matches = m4d.load_matches()
    labels = {p: label for label, p in mc.song_choices().items()}
    songs = {}
    for r in mc.load_all_records():
        if r.get("path") not in labels:
            continue
        match = matches.get(r["path"], {})
        votes = match.get("votes", {}) if match.get("status") == "found" else {}
        songs[labels[r["path"]]] = {
            "title": r.get("title") or "", "artist": r.get("artist") or "",
            "bpm": r.get("bpm"), "meter": r.get("meter") or "", "feel": r.get("feel") or "",
            "dance": next(iter(votes), None), "votes": votes,
            "norm_title": m4d.norm_title(r.get("title") or ""),
        }
    return songs


@st.cache_data(ttl=3600, show_spinner="Reading the music4dance song page…")
def details(song_id: str):
    return m4d.song_details(song_id)


@st.cache_data(ttl=3600, show_spinner="Looking the song up on music4dance…")
def resolve(title: str, artist: str) -> dict:
    """A title and artist (e.g. from a CopperKnob music line) -> song_details(), or a
    bare {title, artist} when music4dance doesn't have it (Amazon search link only)."""
    match = m4d.lookup_record({"title": title, "artist": artist, "path": ""})
    if match.get("status") == "found":
        song = details(match["m4d_id"])
        if song:
            return song
    return {"id": "", "title": title, "artist": artist, "tempo": None, "votes": {}, "albums": [], "url": ""}


catalog = load_catalog()
dances = m4d.dance_names()

for _k, _default in [("fn_dance", None), ("fn_tempo", TEMPO_RANGE), ("ck_results", None), ("fn_buy", None)]:
    st.session_state.setdefault(_k, _default)


def _set_swap_search(dance, bpm):
    if dance in dances:
        st.session_state["fn_dance"] = dance
    if bpm:
        lo, hi = round(bpm * (1 - TEMPO_TOLERANCE)), round(bpm * (1 + TEMPO_TOLERANCE))
        st.session_state["fn_tempo"] = (max(lo, TEMPO_RANGE[0]), min(hi, TEMPO_RANGE[1]))


def _fill_from_reference():
    ref = catalog.get(st.session_state.get("fn_ref"))
    if ref:
        _set_swap_search(ref["dance"], ref["bpm"])


def _owned(title: str, artist: str) -> list[str]:
    nt, artist = m4d.norm_title(title), artist.lower()
    return [label for label, s in catalog.items()
            if s["norm_title"] == nt and artist and (artist in s["artist"].lower() or s["artist"].lower() in artist)]


def _ck_search(query: str, kind: str, label: str):
    try:
        st.session_state["ck_results"] = {"label": label, "hits": ck.search(query, kind)}
    except Exception as e:  # noqa: BLE001 - network, token or API change; show it
        st.session_state["ck_results"] = {"label": label, "hits": [], "error": str(e)}


def _render_preview(title: str, artist: str):
    """The song's 30 s iTunes preview, with BPM / meter / feel / key measured from it (song_previews.py)."""
    entry = sp.cached(title, artist)
    if entry is None or entry.get("status") == "error":
        if entry:
            st.caption(f"Last iTunes preview attempt failed: {entry['error']}")
        if not st.button("Hear and analyze the iTunes preview", key=f"fn_prev_{sp.cache_key(title, artist)}",
                         help="Fetches Apple's 30-second preview, measures it like a catalog song, "
                              "and keeps only the numbers."):
            return
        with st.spinner("Fetching and analyzing the 30-second iTunes preview…"):
            entry = sp.preview_features(title, artist, refresh=True)
    if entry["status"] == "not found":
        st.caption("No iTunes preview found for this song.")
        return
    if entry["status"] == "error":
        st.warning(f"iTunes preview failed: {entry['error']}")
        return
    track, f = entry["track"], entry["features"]
    st.audio(track["preview_url"])
    bits = [f"{f['bpm']:.0f} BPM" if f.get("bpm") else "", f.get("meter") or "meter unclear",
            f.get("feel") or "", f.get("key") or ""]
    st.caption("Measured from the 30-second iTunes preview: " + " · ".join(b for b in bits if b)
               + f"  ({track['artist']}, *{track['album']}*). A short clip, so check it by ear.")


def render_buy(song: dict, source: str = ""):
    with st.container(border=True):
        st.subheader(f"{song['title']} — {song['artist']}")
        if source:
            st.caption(source)
        if song["url"]:
            bits = [f"{song['tempo']:.0f} BPM on music4dance" if song["tempo"] else "",
                    m4d.styles_text(song["votes"], dances) if song["votes"] else "no style votes"]
            st.caption("  ·  ".join(b for b in bits if b))
            if song["albums"]:
                st.caption("On: " + "; ".join(a["album"] for a in song["albums"][:4]))
        else:
            st.caption("Not found on music4dance under this artist, so only the Amazon search link is available.")
        if owned := _owned(song["title"], song["artist"]):
            st.warning("You may already have this: " + "; ".join(owned[:3]))
        _render_preview(song["title"], song["artist"])
        links = m4d.purchase_links(song)
        if song["url"]:
            links.append(("music4dance page", song["url"]))
        cols = st.columns(max(len(links), 1))
        for col, (label, url) in zip(cols, links):
            col.link_button(f"{label} ↗", url, width="stretch")
        st.caption("The Apple and Amazon links carry music4dance's own affiliate tags (as on its site), "
                   "so buying through them credits music4dance. Amazon opens an MP3 search for the song.")
        if song["url"] and not any(label.startswith("Apple") for label, _ in links):
            st.caption("music4dance has no Apple store id for this song, so there's no direct Apple link.")
    st.caption("After buying, put the MP3 in your music folders and scan from the Music Catalog page.")


# ─── 1. find a dance on CopperKnob ──────────────────────────────────────────
st.header("1. Find a dance on CopperKnob")
if not ck.token():
    st.info("Add a CopperKnob API token to copperknob_api_token.txt (or COPPERKNOB_API_TOKEN) to search CopperKnob.")
else:
    with st.form("ck_search", border=False):
        q_col, type_col, go_col = st.columns([3, 3, 1], vertical_alignment="bottom")
        query = q_col.text_input("Search CopperKnob", placeholder="Dance name, song or choreographer…")
        kind = type_col.radio("Search in", list(CK_TYPES), horizontal=True)
        searched = go_col.form_submit_button("Search", type="primary", width="stretch")
    if searched and query.strip():
        _ck_search(query, CK_TYPES[kind], f'CopperKnob {kind.lower()} search: "{query.strip()}"')
    if st.button("Most popular dances"):
        try:
            st.session_state["ck_results"] = {"label": "CopperKnob's most popular dances",
                                              "hits": ck.most_popular()}
        except Exception as e:  # noqa: BLE001
            st.session_state["ck_results"] = {"label": "Most popular", "hits": [], "error": str(e)}

results = st.session_state["ck_results"]
if results:
    st.subheader(results["label"])
    if results.get("error"):
        st.error(results["error"])
    elif not results["hits"]:
        st.info("No CopperKnob dances found.")
    st.caption("Dance information from [CopperKnob](https://www.copperknob.co.uk). "
               "Open a dance's CopperKnob page for its stepsheet.")
    for n, hit in enumerate(results["hits"]):
        title, artist = ck.split_music(hit.get("music", ""))
        with st.container(border=True):
            info_col, buy_col, swap_col = st.columns([6, 1, 1], vertical_alignment="center")
            info_col.markdown(f"**[{hit['title']}]({hit['url']})** · {hit.get('choreographer', '')}  \n"
                              f"{hit.get('count', '?')} counts · {hit.get('wall', '?')} wall · "
                              f"{hit.get('level', '')}  \n🎵 {hit.get('music', '') or 'music not listed'}"
                              + ("  ·  ✓ in your catalog" if _owned(title, artist) else ""))
            if buy_col.button("Buy this song", key=f"ck_buy_{n}", disabled=not artist, width="stretch",
                              help="Find it on music4dance and show the buy links (step 3)."):
                st.session_state["fn_buy"] = {"title": title, "artist": artist,
                                              "source": f"Music for {hit['title']} on CopperKnob"}
            if swap_col.button("Find similar", key=f"ck_swap_{n}", disabled=not artist, width="stretch",
                               help="Set up a music4dance search (step 2) for songs in the same style and tempo."):
                song = resolve(title, artist)
                if song["url"]:
                    _set_swap_search(next(iter(song["votes"]), None), song["tempo"])
                    st.toast(f"Step 2 set from {song['title']}: {m4d.styles_text(song['votes'], dances, 1) or 'no style'}"
                             f"{', %.0f BPM' % song['tempo'] if song['tempo'] else ''}")
                else:
                    st.toast("That song isn't on music4dance, so there's no style or tempo to start from.")

# ─── 2. find a swap song ────────────────────────────────────────────────────
st.header("2. Find a swap song on music4dance")
st.selectbox("Start from a catalog song (optional)", list(catalog), index=None, key="fn_ref",
             placeholder="Search your catalog by artist or title…", on_change=_fill_from_reference)
ref = catalog.get(st.session_state.get("fn_ref"))
if ref:
    rhythm = " · ".join(b for b in [f"{ref['bpm']:.0f} BPM" if ref["bpm"] else "", ref["meter"], ref["feel"]] if b)
    styles = m4d.styles_text(ref["votes"], dances) if ref["votes"] else "no music4dance match yet"
    st.caption(f"{rhythm}  ·  music4dance: {styles}")
    if not ref["dance"]:
        st.caption("Pick a dance style below: this song has no music4dance style votes to start from.")
    if ck.token() and st.button("CopperKnob dances to this song",
                                help="Lists them in step 1, with links to their CopperKnob pages."):
        _ck_search(ref["title"], "music", f"CopperKnob dances to {ref['title']}")
        artist = ref["artist"].lower()
        res = st.session_state["ck_results"]
        if not res.get("error") and artist:
            res["hits"] = [h for h in res["hits"]
                           if (a := ck.split_music(h.get("music", ""))[1].lower()) and (a in artist or artist in a)
                           ] or res["hits"]
        st.rerun()

dance_col, tempo_col = st.columns([1, 2])
dance_col.selectbox("Dance style", list(dances), format_func=lambda c: dances[c], index=None,
                    key="fn_dance", placeholder="Any style")
tempo_col.slider("Tempo (BPM)", *TEMPO_RANGE, step=1, key="fn_tempo",
                 help="music4dance's tempo for the song. The full range means any tempo.")
if not dances:
    st.info("The dance style list comes from music4dance with the first artist lookup "
            "(music4dance Review page), so it's empty until then.")

lo, hi = st.session_state["fn_tempo"]
tempo_set = (lo, hi) != TEMPO_RANGE
if st.session_state["fn_dance"] or tempo_set:
    st.link_button("Search music4dance ↗",
                   m4d.search_url(st.session_state["fn_dance"] or "",
                                  lo if tempo_set else None, hi if tempo_set else None),
                   type="primary")
    st.caption("Opens in your browser. A dance style implies its meter (waltzes are 3/4). "
               "When you find a song you like, copy its music4dance page link into step 3.")
else:
    st.caption("Pick a dance style or a tempo range to build the search.")

# ─── 3. buy it ──────────────────────────────────────────────────────────────
st.header("3. Buy a song through music4dance")
pick = st.session_state["fn_buy"]
if pick:
    render_buy(resolve(pick["title"], pick["artist"]), pick["source"])
    if st.button("Clear"):
        st.session_state["fn_buy"] = None
        st.rerun()

link = st.text_input("music4dance song link", placeholder="https://www.music4dance.net/song/details/…")
song_id = m4d.song_id_from(link)
if link and not song_id:
    st.error("That doesn't look like a music4dance song link (…/song/details/<id>).")
if song_id:
    try:
        song = details(song_id)
    except Exception as e:  # noqa: BLE001 - network or page change; show it
        st.error(f"Couldn't read the music4dance page: {e}")
        song = None
    if song is None:
        st.warning("music4dance has no song at that link.")
    else:
        render_buy(song)
