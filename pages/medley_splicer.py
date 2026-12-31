"""Splice multiple songs into a medley by stitching them on beat boundaries.

For each input audio file, pick a start beat and an end beat. The output is the
concatenation of those slices, with an optional short crossfade at each splice
so the join doesn't click, and an optional sound effect at each join.

MP3 output is encoded with the ffmpeg bundled with imageio-ffmpeg
(tempo_ramp.ffmpeg_exe()), so no system ffmpeg is needed.
"""

import http.server
import io
import json
import os
import socket
import socketserver
import subprocess
import tempfile
import threading
import urllib.parse
from io import BytesIO

import qrcode

import librosa
import numpy as np
import soundfile as sf
import streamlit as st

import file_picker
import music_catalog as mc
import tempo_ramp
import popularity as pop

MEDLEY_OUTPUT_DIR = "medley_output/"
TARGET_SR = 44100
TRANSITION_STYLES = ["Linear", "Equal-power", "S-curve", "Hard cut", "Long fade with silence"]
SHARE_PORT = 8765


def _get_local_ip():
    """Return the Mac's LAN IP (the interface that would reach the internet)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))  # No packets sent — just forces interface selection
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


@st.cache_resource(show_spinner=False)
def _ensure_share_server():
    """Start a background HTTP server serving MEDLEY_OUTPUT_DIR. Cached so it runs once."""
    abs_dir = os.path.abspath(MEDLEY_OUTPUT_DIR)
    os.makedirs(abs_dir, exist_ok=True)

    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=abs_dir, **kwargs)
        def log_message(self, *a, **k):
            pass  # silence stderr

    server = socketserver.ThreadingTCPServer(("0.0.0.0", SHARE_PORT), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _make_qr_png(url):
    qr = qrcode.QRCode(box_size=10, border=2)
    qr.add_data(url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()

st.set_page_config(page_title="Medley Splicer", layout="wide")
st.title("Medley Splicer")


@st.cache_data(show_spinner="Loading audio…")
def _load_audio_samples(audio_path):
    """Decode audio at TARGET_SR mono. In-memory cache only (audio is large)."""
    return librosa.load(audio_path, sr=TARGET_SR, mono=True)


@st.cache_data(show_spinner="Detecting beats…", persist="disk")
def _detect_beats(audio_path):
    """Return (tempo, beat_times). Persisted to disk so beat positions are
    stable across server restarts without keeping the audio array in the cache.
    """
    y, sr = _load_audio_samples(audio_path)
    tempo, beat_frames = librosa.beat.beat_track(y=y, sr=sr)
    beat_times = librosa.frames_to_time(beat_frames, sr=sr).tolist()
    tempo_val = float(tempo) if np.isscalar(tempo) else float(np.asarray(tempo).flatten()[0])
    return tempo_val, beat_times


def analyze_for_medley(audio_path):
    """Combined accessor: returns (y, sr, tempo, beat_times). The audio reload
    is fast and stays in memory for the session; the beats come from disk cache.
    """
    y, sr = _load_audio_samples(audio_path)
    tempo, beat_times = _detect_beats(audio_path)
    return y, sr, tempo, beat_times


def pick_audio_file():
    """Open the native file picker and return the selected audio path (or None)."""
    return file_picker.pick_file("Choose audio file", ["mp3", "wav", "m4a", "flac"], "Audio files")


def beat_to_sample(beat, beat_times, sr, total_samples):
    """Convert a 1-indexed beat number to a sample index, clamped to [0, total_samples]."""
    if beat < 1:
        return 0
    idx = beat - 1
    if idx >= len(beat_times):
        return total_samples
    return min(int(beat_times[idx] * sr), total_samples)


def _apply_cuts_data(cuts_data, source_label):
    """Write a parsed cuts dict into session_state."""
    segs = cuts_data.get("segments", [])
    st.session_state["n_segments"] = int(len(segs)) if segs else 2
    st.session_state["crossfade_ms"] = int(cuts_data.get("crossfade_ms", 80))
    loaded_style = cuts_data.get("transition_style", "Linear")
    if loaded_style in TRANSITION_STYLES:
        st.session_state["transition_style"] = loaded_style
    loaded_fmt = cuts_data.get("output_format", "MP3")
    if loaded_fmt in ("MP3", "WAV"):
        st.session_state["output_format"] = loaded_fmt
    st.session_state["preview_clicks"] = bool(cuts_data.get("preview_clicks", True))
    st.session_state["preview_click_volume"] = float(cuts_data.get("preview_click_volume", 0.5))
    for i, seg in enumerate(segs):
        st.session_state[f"medley_path_{i}"] = seg.get("path", "")
        st.session_state[f"start_unit_{i}"] = seg.get("start_unit", "Beat")
        if "start_beat" in seg:
            st.session_state[f"start_beat_{i}"] = int(seg["start_beat"])
        if "start_time" in seg:
            st.session_state[f"start_time_{i}"] = float(seg["start_time"])
        st.session_state[f"duration_{i}"] = int(seg.get("duration_beats", 32))
    fx = cuts_data.get("sound_effect")
    if fx is None:  # files saved while effects were per join: use the first join's
        joins = cuts_data.get("joins") or {}
        fx = joins[min(joins, key=int)] if joins else {}
        fx.setdefault("fx_on", bool(fx))
    if not fx:  # saved before effects existed: no effect, as it was made
        fx = {"fx_on": False}
    for key in FX_KEYS:
        st.session_state[key] = fx.get(key, FX_DEFAULTS[key])
    st.session_state["_load_success"] = f"Loaded {source_label} ({len(segs)} segments)"


def _load_cuts_from_path(cuts_path):
    try:
        with open(cuts_path) as f:
            cuts_data = json.load(f)
    except Exception as e:
        st.session_state["_load_error"] = f"Couldn't read cut-points file: {e}"
        return
    _apply_cuts_data(cuts_data, cuts_path)


def _do_load_cuts():
    """Run the file picker, parse the chosen JSON, and apply it into session_state.

    Uses Streamlit's on_click callback timing so session_state updates are guaranteed
    to be picked up by widgets on the next rerun (which Streamlit performs automatically
    after the callback returns).
    """
    path = file_picker.pick_file("Choose cut points JSON", ["json"], "Cut points")
    if path:
        _load_cuts_from_path(path)


def _do_load_selected():
    name = st.session_state.get("cuts_dropdown")
    if name and name != "—":
        _load_cuts_from_path(os.path.join(MEDLEY_OUTPUT_DIR, name))


# Find cuts files in the canonical output dir for the dropdown
os.makedirs(MEDLEY_OUTPUT_DIR, exist_ok=True)
existing_cuts = sorted(
    f for f in os.listdir(MEDLEY_OUTPUT_DIR) if f.endswith(".cuts.json")
)

dd_col, dd_btn_col, pick_col = st.columns([4, 1, 2])
dd_col.selectbox(
    "Load saved cuts",
    ["—"] + existing_cuts,
    key="cuts_dropdown",
    label_visibility="collapsed",
)
dd_btn_col.button("Load", on_click=_do_load_selected, disabled=not existing_cuts)
pick_col.button("Pick another file…", on_click=_do_load_cuts)

if msg := st.session_state.pop("_load_success", None):
    st.success(msg)
if err := st.session_state.pop("_load_error", None):
    st.error(err)

# Defaults via session_state so Load can override them. Specifying `value=` on a
# widget AND modifying its session_state from elsewhere is a conflict Streamlit
# resolves by ignoring the session_state assignment — so we avoid `value=` on
# anything we want to load into.
for _k, _default in [
    ("n_segments", 2),
    ("crossfade_ms", 80),
    ("transition_style", "Linear"),
    ("output_format", "MP3"),
    ("preview_clicks", True),
    ("preview_click_volume", 0.5),
]:
    if _k not in st.session_state:
        st.session_state[_k] = _default

n_segments = st.number_input(
    "Number of segments", min_value=2, max_value=12, step=1, key="n_segments"
)
transition_style = st.selectbox("Transition style", TRANSITION_STYLES, key="transition_style")
output_format = st.radio(
    "Output format", ["MP3", "WAV"], horizontal=True, key="output_format"
)
crossfade_ms = st.slider(
    "Crossfade between segments (ms)", 0, 500, step=10, key="crossfade_ms"
)
preview_clicks = st.checkbox(
    "Add click track to previews (helps verify beat detection)", key="preview_clicks"
)
preview_click_volume = st.slider(
    "Preview click volume", 0.0, 2.0, step=0.1,
    disabled=not preview_clicks, key="preview_click_volume",
)


def crossfade_pieces(a, b, style, crossfade_samples):
    """Join two audio arrays with the chosen transition style.

    - Linear / Equal-power / S-curve: tail of `a` and head of `b` overlap with
      curves designed for different perceived loudness behaviour.
    - Hard cut: no overlap.
    - Long fade with silence: tail fades fully out, a gap of crossfade_samples
      of silence, then head fades fully in.
    """
    if style == "Hard cut" or crossfade_samples <= 0:
        return np.concatenate([a, b])
    if style == "Long fade with silence":
        if len(a) < crossfade_samples or len(b) < crossfade_samples:
            return np.concatenate([a, b])
        fade_out = np.linspace(1.0, 0.0, crossfade_samples)
        fade_in = np.linspace(0.0, 1.0, crossfade_samples)
        silence = np.zeros(crossfade_samples, dtype=a.dtype)
        return np.concatenate([
            a[:-crossfade_samples],
            a[-crossfade_samples:] * fade_out,
            silence,
            b[:crossfade_samples] * fade_in,
            b[crossfade_samples:],
        ])
    if len(a) <= crossfade_samples or len(b) <= crossfade_samples:
        return np.concatenate([a, b])
    if style == "Equal-power":
        angles = np.linspace(0.0, np.pi / 2, crossfade_samples)
        fade_out = np.cos(angles)
        fade_in = np.sin(angles)
    elif style == "S-curve":
        t = np.linspace(0.0, 1.0, crossfade_samples)
        fade_in = 3 * t * t - 2 * t * t * t
        fade_out = 1.0 - fade_in
    else:  # Linear
        fade_out = np.linspace(1.0, 0.0, crossfade_samples)
        fade_in = np.linspace(0.0, 1.0, crossfade_samples)
    overlap = a[-crossfade_samples:] * fade_out + b[:crossfade_samples] * fade_in
    return np.concatenate([a[:-crossfade_samples], overlap, b[crossfade_samples:]])


def mix_clicks(slice_y, beat_times, slice_start_t, sr, click_volume):
    """Return slice_y with clicks overlaid at any beat times falling inside the slice."""
    slice_duration = len(slice_y) / sr
    rel_times = [
        bt - slice_start_t
        for bt in beat_times
        if 0.0 <= bt - slice_start_t < slice_duration
    ]
    if not rel_times:
        return slice_y
    clicks = librosa.clicks(times=np.asarray(rel_times), sr=sr, length=len(slice_y))
    mixed = slice_y + click_volume * clicks
    peak = float(np.max(np.abs(mixed)))
    if peak > 1.0:
        mixed = mixed / peak
    return mixed

# ─── sound effect at the joins ──────────────────────────────────────────────
# One optional effect file (whoosh, record scratch, horn…) for the whole medley,
# mixed in at every join, at the point where the next segment's start beat lands.
FX_ALIGNS = ["Starts on the join", "Ends on the join", "Centered on the join"]
DEFAULT_FX_PATH = os.path.abspath("medley_sfx/dragon-studio-simple-whoosh-382724.mp3")
FX_DEFAULTS = {"fx_on": os.path.exists(DEFAULT_FX_PATH), "fx_path": DEFAULT_FX_PATH, "fx_volume": 1.5,
               "fx_align": "Centered on the join", "fx_duck": 9.0}
FX_KEYS = tuple(FX_DEFAULTS)


def join_offset(len_a, len_b, style, crossfade_samples):
    """Where b's first sample (its start beat) lands in crossfade_pieces(a, b)'s output.
    Mirrors crossfade_pieces' cases."""
    if style == "Hard cut" or crossfade_samples <= 0:
        return len_a
    if style == "Long fade with silence":
        if len_a < crossfade_samples or len_b < crossfade_samples:
            return len_a
        return len_a + crossfade_samples  # after the fade-out and the gap
    if len_a <= crossfade_samples or len_b <= crossfade_samples:
        return len_a
    return len_a - crossfade_samples


def join_effect():
    """(path, volume, align) of the medley's sound effect, or None if it's off or has no usable file."""
    if not st.session_state.get("fx_on"):
        return None
    path = (st.session_state.get("fx_path") or "").strip()
    if not path or not os.path.exists(path):
        return None
    return (path, float(st.session_state.get("fx_volume", 1.0)), st.session_state.get("fx_align", FX_ALIGNS[0]),
            float(st.session_state.get("fx_duck", 0.0)))


FX_RAMP = 1024  # samples (~23 ms) to ease the music down and back up around an effect


def _rms(x):
    return float(np.sqrt(np.mean(np.square(x)))) if len(x) else 0.0


def mix_effects(y, events):
    """Mix effects into y. events: [(sample, path, volume, align, duck_db)], positions in y.
    Volume 1.0 makes the effect as loud (RMS) as the music it lands on, so a quiet
    effect file isn't buried; the music is lowered by duck_db while it plays.
    Extends y with silence if an effect runs past its end; normalizes if it clips."""
    y = np.array(y, dtype=np.float32, copy=True)
    for at, path, volume, align, duck_db in events:
        fx, _ = _load_audio_samples(path)
        start = at if align == FX_ALIGNS[0] else at - len(fx) if align == FX_ALIGNS[1] else at - len(fx) // 2
        if start < 0:
            fx, start = fx[-start:], 0
        end = start + len(fx)
        if end > len(y):
            y = np.concatenate([y, np.zeros(end - len(y), dtype=y.dtype)])
        music_rms, fx_rms = _rms(y[start:end]), _rms(fx)
        gain = volume * (max(music_rms, 0.05) / fx_rms if fx_rms > 0 else 1.0)
        if duck_db > 0:
            duck = 10 ** (-duck_db / 20)
            env = np.full(len(fx), duck, dtype=np.float32)
            ramp = min(FX_RAMP, len(fx) // 2)
            if ramp:
                env[:ramp] = np.linspace(1.0, duck, ramp)
                env[-ramp:] = np.linspace(duck, 1.0, ramp)
            y[start:end] *= env
        # Keep the peak under full scale here, so a loud effect doesn't make the final
        # clip-normalization turn the whole medley down.
        for _ in range(3):
            peak = float(np.max(np.abs(y[start:end] + gain * fx)))
            if peak <= 0.99:
                break
            gain *= 0.99 / peak
        y[start:end] += gain * fx
    peak = float(np.max(np.abs(y))) if len(y) else 0.0
    return y / peak if peak > 1.0 else y


def _pick_effect():
    path = file_picker.pick_file("Choose a sound effect", ["wav", "mp3", "m4a", "flac", "ogg"], "Audio files")
    if path:
        st.session_state["fx_path"] = path


SEGMENT_KEY_BASES = ("medley_path", "start_unit", "start_beat", "start_time", "duration")


@st.cache_data(ttl=60, show_spinner=False)
def _catalog_songs():
    return mc.song_choices()


def _use_catalog_song(i):
    """Copy the song picked in segment i's catalog search into its path, then clear the search."""
    label = st.session_state.get(f"catalog_pick_{i}")
    if label:
        st.session_state[f"medley_path_{i}"] = _catalog_songs().get(label, "")
    st.session_state[f"catalog_pick_{i}"] = None


def _delete_segment(i):
    """Remove segment i: shift every later segment's values up by one, then drop the
    last slot. At the 2-segment minimum the emptied slot stays, blank."""
    n = int(st.session_state.get("n_segments", 2))
    for j in range(i, n - 1):
        for base in SEGMENT_KEY_BASES:
            nxt = st.session_state.get(f"{base}_{j + 1}")
            if nxt is not None:
                st.session_state[f"{base}_{j}"] = nxt
            elif f"{base}_{j}" in st.session_state:
                del st.session_state[f"{base}_{j}"]
    for base in SEGMENT_KEY_BASES:
        st.session_state.pop(f"{base}_{n - 1}", None)
    if n > 2:
        st.session_state["n_segments"] = n - 1


def _swap_segments(i, j):
    """Swap all per-segment session_state values between indices i and j."""
    for base in SEGMENT_KEY_BASES:
        a = f"{base}_{i}"
        b = f"{base}_{j}"
        av = st.session_state.get(a)
        bv = st.session_state.get(b)
        if bv is not None:
            st.session_state[a] = bv
        elif a in st.session_state:
            del st.session_state[a]
        if av is not None:
            st.session_state[b] = av
        elif b in st.session_state:
            del st.session_state[b]


# ─── "Similar songs" sidebar filters ────────────────────────────────────────
# Narrow the catalog search for segments 2+ to songs that splice well with the
# first one: similar BPM, same meter and feel, similar swing. They're filled in
# from segment 1's song whenever it changes, then can be adjusted by hand.
BPM_RANGE = (40, 220)
SWING_RANGE = (1.0, 3.0)
FEELS = ["straight", "swung 8ths", "swung 16ths", "triplet", "uncertain"]
METERS = ["4/4", "3/4", "uncertain"]
PRIORITIES = [f"{t} · {l}" if isinstance(t, int) else l for t, l in pop.TIERS.items()] + ["Not rated"]


def _priority_label(tier):
    if tier is None:
        return "Not rated"
    return f"{tier} · {pop.TIERS[tier]}" if isinstance(tier, int) else pop.TIERS[tier]


@st.cache_data(ttl=60, show_spinner=False)
def _catalog_rhythm():
    """path -> {bpm, meter, feel, swing, priority} for the analyzed songs in the search."""
    paths = set(_catalog_songs().values())
    ratings = pop.load_ratings()
    return {
        r["path"]: {
            "bpm": r.get("bpm"),
            "meter": r.get("meter") or "uncertain",
            "feel": r.get("feel") or "uncertain",
            "swing": r.get("swing_8th"),
            "priority": _priority_label(ratings.get(r["path"], {}).get("tier")),
        }
        for r in mc.load_all_records()
        if r.get("path") in paths
    }


def _fill_filters_from(path):
    ref = _catalog_rhythm().get(path)
    if not ref:
        return False
    if ref["bpm"]:
        lo, hi = round(ref["bpm"] * 0.94), round(ref["bpm"] * 1.06)
        st.session_state["sim_bpm"] = (max(lo, BPM_RANGE[0]), min(hi, BPM_RANGE[1]))
    st.session_state["sim_meter"] = [] if ref["meter"] == "uncertain" else [ref["meter"]]
    st.session_state["sim_feel"] = [] if ref["feel"] == "uncertain" else [ref["feel"]]
    if ref["swing"] and ref["feel"] != "triplet":
        s = min(max(float(ref["swing"]), SWING_RANGE[0]), SWING_RANGE[1])
        st.session_state["sim_swing"] = (round(max(s - 0.15, SWING_RANGE[0]), 2),
                                         round(min(s + 0.15, SWING_RANGE[1]), 2))
    else:
        st.session_state["sim_swing"] = SWING_RANGE
    return True


def _clear_filters():
    st.session_state["sim_bpm"] = BPM_RANGE
    st.session_state["sim_meter"] = []
    st.session_state["sim_feel"] = []
    st.session_state["sim_swing"] = SWING_RANGE
    st.session_state["sim_half_double"] = False
    st.session_state["sim_priority"] = []


def _matches_filters(info):
    lo, hi = st.session_state["sim_bpm"]
    if (lo, hi) != BPM_RANGE:
        bpm = info["bpm"]
        if not bpm:
            return False
        candidates = [bpm, bpm * 2, bpm / 2] if st.session_state["sim_half_double"] else [bpm]
        if not any(lo <= b <= hi for b in candidates):
            return False
    if st.session_state["sim_meter"] and info["meter"] not in st.session_state["sim_meter"]:
        return False
    if st.session_state["sim_feel"] and info["feel"] not in st.session_state["sim_feel"]:
        return False
    if st.session_state["sim_priority"] and info["priority"] not in st.session_state["sim_priority"]:
        return False
    s_lo, s_hi = st.session_state["sim_swing"]
    if (s_lo, s_hi) != SWING_RANGE and not (info["swing"] and s_lo <= info["swing"] <= s_hi):
        return False
    return True


if "sim_bpm" not in st.session_state:
    _clear_filters()
st.session_state.setdefault("sim_priority", [])
# Re-fill the filters when segment 1's song changes (search pick, Pick…, typed
# path, a loaded cuts file, or a reorder).
_first_path = st.session_state.get("medley_path_0", "")
if _first_path != st.session_state.get("_sim_ref_path"):
    st.session_state["_sim_ref_path"] = _first_path
    _fill_filters_from(_first_path)

with st.sidebar:
    st.header("Similar songs")
    st.caption("Narrows the catalog search for segments 2 and up. "
               "Filled in from segment 1's song; adjust as you like.")
    st.slider("BPM", *BPM_RANGE, step=1, key="sim_bpm")
    st.checkbox("Also match half / double time", key="sim_half_double",
                help="Count a song at half or double this BPM range as a match, e.g. 64 BPM for 128.")
    st.multiselect("Meter", METERS, key="sim_meter", placeholder="Any meter")
    st.multiselect("Feel", FEELS, key="sim_feel", placeholder="Any feel",
                   help="Swung 8ths: shuffle / swing. Swung 16ths: funk-style swing, or swung 8ths "
                        "with the BPM detected at half speed.")
    st.slider("Swing ratio (8ths)", *SWING_RANGE, step=0.05, key="sim_swing",
              help="Long:short ratio of 8th notes. 1.0 straight, 2.0 full triplet swing. "
                   "The full range means any.")
    st.multiselect("Priority", PRIORITIES, key="sim_priority", placeholder="Any priority",
                   help="Your own tiers, set on the Rate Songs page. Not filled in from segment 1.")
    ref_col, clear_col = st.columns(2)
    ref_col.button("Reset to segment 1", on_click=_fill_filters_from, args=(_first_path,),
                   disabled=_first_path not in _catalog_rhythm(), width="stretch")
    clear_col.button("Clear filters", on_click=_clear_filters, width="stretch")
    _rhythm = _catalog_rhythm()
    _similar = {label: p for label, p in _catalog_songs().items()
                if p in _rhythm and p != _first_path and _matches_filters(_rhythm[p])}
    st.caption(f"{len(_similar)} of {len(_rhythm)} catalog songs match.")
    if _first_path and _first_path not in _rhythm:
        st.caption("Segment 1's song isn't an analyzed catalog song, so the filters weren't filled in.")


def _song_label(label, path):
    info = _catalog_rhythm().get(path)
    if not info:
        return label
    bits = [f"{info['bpm']:.0f} BPM" if info["bpm"] else None,
            info["meter"] if info["meter"] != "uncertain" else None,
            info["feel"] if info["feel"] != "uncertain" else None]
    bits = [b for b in bits if b]
    return f"{label}  ·  {' · '.join(bits)}" if bits else label


for key in FX_KEYS:
    # Re-set every run: Streamlit drops a widget's value on runs where it isn't
    # drawn, and the effect settings are hidden while the toggle is off.
    st.session_state[key] = st.session_state.get(key, FX_DEFAULTS[key])
# A toggle rather than an expander: expander arrows are an icon font, which
# doesn't render in the user's browser (its name shows over the label).
if st.toggle("Sound effect at every join", key="fx_on",
             help="Mixes one short sound into each transition, in the previews and the stitched medley."):
    with st.container(border=True):
        fx_path_col, fx_pick_col = st.columns([6, 1], vertical_alignment="bottom")
        fx_path = fx_path_col.text_input(
            "Effect file", key="fx_path", placeholder="A short WAV or MP3: whoosh, record scratch, air horn…")
        fx_pick_col.button("Pick…", key="fx_pick", on_click=_pick_effect, width="stretch")
        fx_align_col, fx_vol_col = st.columns(2)
        fx_align_col.radio(
            "Timing", FX_ALIGNS, key="fx_align",
            help="The join is where the next segment's start beat lands. 'Ends on the join' suits "
                 "a rising whoosh; 'Starts on the join' a hit or horn on the downbeat.")
        fx_vol_col.slider("Effect volume", 0.0, 3.0, step=0.1, key="fx_volume",
                          help="1.0 = as loud as the music at the join, whatever the effect file's own level.")
        fx_vol_col.slider("Lower the music under the effect (dB)", 0.0, 24.0, step=1.0, key="fx_duck",
                          help="Ducks the music while the effect plays so it cuts through. 0 = off; "
                               "6 dB halves the music's level.")
        if fx_path and not os.path.exists(fx_path.strip()):
            st.warning(f"Effect file not found: {fx_path}")

segments = []
for i in range(int(n_segments)):
    title_col, up_col, dn_col, del_col = st.columns([8, 1, 1, 1])
    title_col.subheader(f"Segment {i + 1}")
    up_col.button(
        "↑",
        key=f"move_up_{i}",
        disabled=(i == 0),
        on_click=_swap_segments,
        args=(i, i - 1),
    )
    dn_col.button(
        "↓",
        key=f"move_dn_{i}",
        disabled=(i == int(n_segments) - 1),
        on_click=_swap_segments,
        args=(i, i + 1),
    )
    del_col.button(
        "✕",
        key=f"delete_{i}",
        help="Remove this segment from the medley; later segments move up.",
        on_click=_delete_segment,
        args=(i,),
    )
    path_key = f"medley_path_{i}"
    if path_key not in st.session_state:
        st.session_state[path_key] = ""

    catalog_songs = _catalog_songs()
    if catalog_songs:
        # Segment 1 searches the whole catalog; later ones only the songs that
        # pass the sidebar's similar-song filters.
        options = catalog_songs if i == 0 else _similar
        if i == 0:
            placeholder = "Search the music catalog by artist or title…"
        elif options:
            placeholder = f"Search {len(options)} similar songs by artist or title…"
        else:
            placeholder = "No catalog songs match the sidebar filters"
        st.selectbox(
            "Search the music catalog",
            list(options),
            index=None,
            format_func=lambda label: _song_label(label, catalog_songs[label]),
            placeholder=placeholder,
            key=f"catalog_pick_{i}",
            on_change=_use_catalog_song,
            args=(i,),
            label_visibility="collapsed",
        )
    path_col, pick_col = st.columns([5, 1])
    if pick_col.button("Pick…", key=f"pick_{i}"):
        picked = pick_audio_file()
        if picked:
            st.session_state[path_key] = picked
            st.rerun()
    path = path_col.text_input("Audio path", key=path_key)

    if not path:
        st.info("Search the catalog or enter a path to enable this segment.")
        continue
    if not os.path.exists(path):
        st.error(f"File not found: {path}")
        continue

    y, sr, tempo, beat_times = analyze_for_medley(path)
    duration = len(y) / sr
    n_beats = len(beat_times)
    info_col, redetect_col = st.columns([5, 1])
    info_col.caption(
        f"Duration: {duration:.1f}s  ·  BPM ≈ {tempo:.1f}  ·  Beats detected: {n_beats}"
    )

    def _redetect_beats(p=path):
        try:
            _detect_beats.clear(p)
        except TypeError:
            # Older Streamlit: .clear() takes no args; nuke the whole beat cache instead.
            _detect_beats.clear()

    redetect_col.button(
        "Re-detect beats",
        key=f"redetect_{i}",
        on_click=_redetect_beats,
    )

    # Per-segment widget defaults via session_state so Load can set them without
    # conflicting with widget `value=` parameters.
    for _k, _default in [
        (f"start_unit_{i}", "Beat"),
        (f"start_beat_{i}", 1),
        (f"start_time_{i}", 0.0),
        (f"duration_{i}", 32),
    ]:
        if _k not in st.session_state:
            st.session_state[_k] = _default

    start_unit = st.radio(
        "Start by", ["Beat", "Time (s)"], horizontal=True, key=f"start_unit_{i}"
    )
    sb_col, dur_col = st.columns(2)
    if start_unit == "Beat":
        start_beat = int(
            sb_col.number_input(
                "Start beat",
                min_value=1,
                max_value=n_beats,
                step=1,
                key=f"start_beat_{i}",
            )
        )
        seg_start_t = beat_times[start_beat - 1] if start_beat - 1 < n_beats else 0.0
    else:
        typed_time = float(
            sb_col.number_input(
                "Start (seconds)",
                min_value=0.0,
                max_value=float(duration),
                step=0.5,
                format="%.2f",
                key=f"start_time_{i}",
            )
        )
        # Snap to the preceding beat (largest beat_time <= typed_time)
        preceding_idx = -1
        for k, t in enumerate(beat_times):
            if t <= typed_time:
                preceding_idx = k
            else:
                break
        if preceding_idx >= 0:
            start_beat = preceding_idx + 1
            seg_start_t = beat_times[preceding_idx]
        else:
            start_beat = 1
            seg_start_t = 0.0

    # No max_value: changing start_beat would shrink the bound and clamp the user's typed
    # value. Slice math handles overflow by clamping to the song's last sample.
    duration_beats = int(
        dur_col.number_input(
            "Duration (beats)",
            min_value=1,
            step=1,
            key=f"duration_{i}",
        )
    )
    end_beat = start_beat + duration_beats  # exclusive; beat_to_sample clamps to total
    beats_available = max(0, n_beats - start_beat + 1)
    if duration_beats > beats_available:
        st.caption(
            f"⚠ Requested {duration_beats} beats but only ~{beats_available} remain "
            "from this start — slice will end at the song's last sample."
        )

    seg_end_t = beat_times[end_beat - 1] if end_beat - 1 < n_beats else duration
    if start_unit == "Beat":
        st.caption(
            f"Slice: beat {start_beat} ({seg_start_t:.2f}s) for {duration_beats} beats "
            f"→ {seg_end_t:.2f}s, {seg_end_t - seg_start_t:.2f}s of audio"
        )
    else:
        st.caption(
            f"Slice: {typed_time:.2f}s snapped to beat {start_beat} ({seg_start_t:.2f}s) "
            f"for {duration_beats} beats → {seg_end_t:.2f}s, "
            f"{seg_end_t - seg_start_t:.2f}s of audio"
        )

    # Both modes snap the start to a beat boundary (Time mode rounds down to the preceding beat).
    slice_start_idx = max(0, min(int(seg_start_t * sr), len(y)))
    slice_end_idx = beat_to_sample(end_beat, beat_times, sr, len(y))
    if slice_end_idx > slice_start_idx:
        slice_y = y[slice_start_idx:slice_end_idx]
        if preview_clicks:
            slice_y = mix_clicks(slice_y, beat_times, slice_start_idx / sr, sr, preview_click_volume)
        st.audio(slice_y, sample_rate=sr)
    else:
        st.warning("Empty slice — adjust start/end beats.")

    segments.append({
        "path": path,
        "y": y,
        "sr": sr,
        "beat_times": beat_times,
        "start_idx": slice_start_idx,
        "end_idx": slice_end_idx,
        "start_beat": start_beat,
        "end_beat": end_beat,
        "index": i,
    })

    # Inline transition preview: shows up under the *second* of the two contributing
    # segments so each preview sits next to its splice point.
    if len(segments) >= 2:
        a = segments[-2]
        b = segments[-1]
        TRANSITION_PREVIEW_BEATS = 16
        tail_start_beat = max(a["start_beat"], a["end_beat"] - TRANSITION_PREVIEW_BEATS)
        tail_start_idx = beat_to_sample(tail_start_beat, a["beat_times"], a["sr"], len(a["y"]))
        tail = a["y"][tail_start_idx:a["end_idx"]]
        head_end_beat = min(b["end_beat"], b["start_beat"] + TRANSITION_PREVIEW_BEATS)
        head_end_idx = beat_to_sample(head_end_beat, b["beat_times"], b["sr"], len(b["y"]))
        head = b["y"][b["start_idx"]:head_end_idx]
        cf_samples = int(crossfade_ms / 1000 * b["sr"])
        if len(tail) == 0 or len(head) == 0:
            st.caption(
                f"Transition from segment {len(segments) - 1}: empty slice, nothing to preview"
            )
        else:
            snippet = crossfade_pieces(tail, head, transition_style, cf_samples)
            if fx := join_effect():
                snippet = mix_effects(snippet, [(join_offset(len(tail), len(head), transition_style, cf_samples), *fx)])
            st.caption(
                f"Transition from segment {len(segments) - 1}: "
                f"end of `{os.path.basename(a['path'])}` "
                f"→ start of `{os.path.basename(b['path'])}` "
                f"({len(tail) / b['sr']:.2f}s + {len(head) / b['sr']:.2f}s)"
            )
            st.audio(snippet, sample_rate=b["sr"])

st.subheader("Stitch")
if len(segments) < 2:
    st.info("Configure at least two segments to stitch.")
    st.stop()

# Output paths derived from the first segment's filename
os.makedirs(MEDLEY_OUTPUT_DIR, exist_ok=True)
first_base = os.path.splitext(os.path.basename(segments[0]["path"]))[0]
out_ext = "mp3" if output_format == "MP3" else "wav"
out_path = os.path.abspath(os.path.join(MEDLEY_OUTPUT_DIR, f"{first_base}.medley.{out_ext}"))
cuts_path = os.path.abspath(os.path.join(MEDLEY_OUTPUT_DIR, f"{first_base}.cuts.json"))
st.caption(f"Output path: `{out_path}`")
st.caption(f"Cut-points path: `{cuts_path}`")

save_col, stitch_col = st.columns(2)
if save_col.button("Save cut points"):
    cuts_data = {
        "crossfade_ms": int(crossfade_ms),
        "transition_style": transition_style,
        "output_format": output_format,
        "preview_clicks": bool(preview_clicks),
        "preview_click_volume": float(preview_click_volume),
        "segments": [],
    }
    for i, seg in enumerate(segments):
        unit = st.session_state.get(f"start_unit_{i}", "Beat")
        seg_record = {
            "path": seg["path"],
            "start_unit": unit,
            "duration_beats": int(st.session_state.get(f"duration_{i}", 32)),
        }
        if unit == "Beat":
            seg_record["start_beat"] = int(st.session_state.get(f"start_beat_{i}", 1))
        else:
            seg_record["start_time"] = float(st.session_state.get(f"start_time_{i}", 0.0))
        cuts_data["segments"].append(seg_record)
    cuts_data["sound_effect"] = {key: st.session_state.get(key, FX_DEFAULTS[key]) for key in FX_KEYS}
    with open(cuts_path, "w") as f:
        json.dump(cuts_data, f, indent=2)
    st.success(f"Saved {cuts_path}")

if stitch_col.button("Stitch medley"):
    sr = segments[0]["sr"]  # all loaded at TARGET_SR, so this matches
    crossfade_samples = int(crossfade_ms / 1000 * sr)

    pieces = []
    for s in segments:
        if s["end_idx"] > s["start_idx"]:
            pieces.append((s["index"], s["y"][s["start_idx"]:s["end_idx"]]))

    if not pieces:
        st.error("All segments resolved to empty slices.")
        st.stop()

    output = pieces[0][1]
    fx_events = []  # positions stay valid: later joins only change the output's tail
    for _, nxt in pieces[1:]:
        at = join_offset(len(output), len(nxt), transition_style, crossfade_samples)
        output = crossfade_pieces(output, nxt, transition_style, crossfade_samples)
        if fx := join_effect():
            fx_events.append((at, *fx))
    if fx_events:
        output = mix_effects(output, fx_events)

    peak = float(np.max(np.abs(output)))
    if peak > 1.0:
        output = output / peak

    if output_format == "WAV":
        sf.write(out_path, output, sr, format="WAV")
    else:
        # Encode to MP3 via ffmpeg: WAV is a smaller-than-network detour through a tempfile
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
            tmp_wav_path = tmp.name
        try:
            sf.write(tmp_wav_path, output, sr, format="WAV")
            result = subprocess.run(
                [
                    tempo_ramp.ffmpeg_exe(), "-y", "-i", tmp_wav_path,
                    "-codec:a", "libmp3lame", "-b:a", "192k",
                    out_path,
                ],
                capture_output=True, text=True,
            )
            if result.returncode != 0:
                st.error(f"MP3 encoding failed:\n{result.stderr[:500]}")
                st.stop()
        finally:
            try:
                os.unlink(tmp_wav_path)
            except OSError:
                pass
    st.session_state["medley_out_path"] = out_path
    st.success(f"Wrote {out_path} ({len(output) / sr:.1f}s)")

medley_path = st.session_state.get("medley_out_path")
if medley_path and os.path.exists(medley_path):
    st.audio(medley_path)

    if st.button("Share to phone (QR)"):
        _ensure_share_server()  # idempotent; cache_resource keeps it alive
        url = (
            f"http://{_get_local_ip()}:{SHARE_PORT}/"
            f"{urllib.parse.quote(os.path.basename(medley_path))}"
        )
        st.image(_make_qr_png(url), caption=f"Scan with your phone — {url}", width=300)
        st.caption(
            "Phone must be on the same Wi-Fi network. macOS firewall may prompt the first "
            "time the server starts."
        )
