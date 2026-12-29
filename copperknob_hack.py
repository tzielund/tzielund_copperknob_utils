"""Entry point: groups the pages in pages/ under sidebar headings.

Using st.navigation turns off Streamlit's automatic pages/ discovery, so a new
page only appears once it's added to PAGES below.
"""

import streamlit as st

st.set_page_config(page_title="copperknob_hack", layout="wide")


def home():
    st.title("copperknob_hack")
    st.markdown("Personal Streamlit tooling for line-dance utilities — see the **sidebar** for the "
                "available pages.")


def page(file: str, title: str, **kwargs) -> st.Page:
    return st.Page(f"pages/{file}", title=title, **kwargs)


PAGES = {
    "": [st.Page(home, title="Home", default=True)],
    "Music catalog": [
        page("music catalog.py", "Music Catalog"),
        page("rate songs.py", "Rate Songs"),
        page("m4d review.py", "music4dance Review"),
        page("find new songs.py", "Find New Songs"),
    ],
    "Audio tools": [
        page("medley_splicer.py", "Medley Splicer"),
        page("tempo ramp.py", "Tempo Ramp"),
        page("mp3_beat_detector.py", "MP3 Beat Detector"),
        page("midi_parser.py", "MIDI Parser"),
        page("abc_notation.py", "ABC Notation"),
        page("watermelon_crawl_midi_modification.py", "Watermelon Crawl MIDI"),
        page("come on eileen analysis.py", "Come On Eileen Analysis"),
        page("dance_video_generator.py", "Dance Video Generator"),
    ],
    "Beat Tapper": [
        page("beat_tapper_builder.py", "Beat Tapper Builder"),
    ],
    "Spotify": [
        page("spotify_now_playing.py", "Now Playing"),
        page("spotify_count_it_out.py", "Count It Out"),
        page("spotify_count_it_out_now_playing.py", "Count It Out (Now Playing)"),
        page("song_swap_builder.py", "Song Swap Builder"),
        page("spotify_cacher.py", "Spotify Cacher"),
        # Spotify's OAuth redirect URI points at this path (pages/spotify_oauth.py).
        page("spotify_oauth.py", "Spotify OAuth", url_path="spotify_oauth"),
    ],
    "CopperKnob & stepsheets": [
        page("stepsheet_parser.py", "Stepsheet Parser"),
        page("stepsheet_cacher.py", "Stepsheet Cacher"),
        page("stepsheet_top_100_scanner.py", "Top 100 Scanner"),
        page("wcldm_match_curator.py", "WCLDM Match Curator"),
        page("compare sheet to favourites.py", "Compare Sheet to Favourites"),
        page("view_exported_favourites.py", "View Exported Favourites"),
        page("check_google_sheet.py", "Check Google Sheet"),
    ],
    "music4dance (older)": [
        page("music4dance_linker.py", "music4dance Linker"),
        page("music4dance_style_miner.py", "music4dance Style Miner"),
        page("m4d_pattern_backfill.py", "m4d Pattern Backfill"),
    ],
    "Newsletters & social": [
        page("newsletter_scan.py", "Newsletter Scan"),
        page("BringTheFun comparator.py", "BringTheFun Comparator"),
        page("facebook_scan.py", "Facebook Scan"),
    ],
    "Old / tests": [
        page("newsletter_scan_old.py", "Newsletter Scan (old)"),
        page("stepsheet_parse_test.py", "Stepsheet Parse Test"),
        page("test_spotify_streamlit_util.py", "Test Spotify Streamlit Util"),
    ],
}

st.navigation(PAGES).run()
