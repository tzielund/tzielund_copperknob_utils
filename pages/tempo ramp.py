"""Tempo Ramp — make a song gradually speed up (or slow down) without changing pitch.

Pick a song from the music catalog (or any audio path), choose a start and end
speed, and how often the speed steps (every N beats). Rendering is done by
`tempo_ramp.py` with ffmpeg's Rubber Band filter. Output goes to
`tempo_ramp_output/` as an MP3 plus a `.beats.json` with the ramped beat grid.
"""

import json
import tempfile
from pathlib import Path

import librosa
import numpy as np
import pandas as pd
import streamlit as st

import music_catalog as mc
import tempo_ramp as tr

OUTPUT_DIR = Path("tempo_ramp_output")
STEP_CHOICES = [1, 2, 4, 8, 16, 32]

st.set_page_config(page_title="Tempo Ramp", layout="wide")
st.title("Tempo Ramp")
st.caption("Gradually change a song's tempo, segment by segment, without changing its pitch.")


# ─── song selection ─────────────────────────────────────────────────────────

@st.cache_data(ttl=60, show_spinner=False)
def catalog_songs() -> dict[str, str]:
    """Label -> path for analyzed catalog songs that still exist."""
    songs = {}
    for r in mc.load_all_records():
        if r.get("analyzed") and Path(r["path"]).exists():
            label = f"{r.get('artist') or '?'} — {r.get('title') or Path(r['path']).stem}"
            if label in songs:
                label += f"  ({r.get('album', '')})"
            songs[label] = r["path"]
    return dict(sorted(songs.items(), key=lambda kv: kv[0].lower()))


@st.cache_data(show_spinner="Detecting beats…", persist="disk")
def detect_beats(path: str) -> tuple[float, list[float], float]:
    y, sr = librosa.load(path, sr=22050, mono=True)
    tempo, frames = librosa.beat.beat_track(y=y, sr=sr)
    beats = librosa.frames_to_time(frames, sr=sr).tolist()
    return float(np.atleast_1d(tempo)[0]), beats, len(y) / sr


def song_analysis(path: str) -> tuple[float, list[float], float]:
    """(bpm, beats, duration), from the catalog when it is current, else detected now."""
    p = Path(path)
    rec = mc.load_record(p)
    if mc.is_current(rec, p, want_analysis=True) and rec.get("beats"):
        return rec["bpm"], rec["beats"], rec["duration_s"]
    return detect_beats(path)


songs = catalog_songs()
source = st.radio("Song", ["From music catalog", "Audio file path"], horizontal=True,
                  index=0 if songs else 1)
if source == "From music catalog":
    label = st.selectbox("Song", list(songs), index=None, placeholder="Type to search…",
                         label_visibility="collapsed")
    path = songs.get(label) if label else None
else:
    path = st.text_input("Path to audio file").strip().strip('"') or None
    if path and not Path(path).is_file():
        st.error("File not found.")
        path = None

if not path:
    st.stop()

bpm, beats, duration = song_analysis(path)
if len(beats) < 8:
    st.error("Too few beats detected in this song to plan a ramp.")
    st.stop()


# ─── original song with beat clicks ─────────────────────────────────────────

PREVIEW_SR = 22050


@st.cache_data(show_spinner="Mixing beat clicks…", max_entries=2)
def click_preview(path: str, beats: tuple[float, ...], accent_every: int, first_accent: int,
                  volume: float) -> np.ndarray:
    """The original song with a click on every detected beat; every Nth beat accented."""
    y, sr = librosa.load(path, sr=PREVIEW_SR, mono=True)
    times = np.asarray(beats)
    is_accent = np.zeros(len(times), dtype=bool)
    if accent_every:
        is_accent[first_accent - 1::accent_every] = True
    clicks = librosa.clicks(times=times[~is_accent], sr=sr, length=len(y), click_freq=1000)
    if is_accent.any():
        clicks += 1.6 * librosa.clicks(times=times[is_accent], sr=sr, length=len(y),
                                       click_freq=1800)
    mixed = y + volume * clicks
    return mixed / max(1.0, float(np.max(np.abs(mixed))))


st.subheader("Original song")
st.caption(
    f"Detected **{bpm:.1f} BPM**, {len(beats)} beats, first beat at **{beats[0]:.2f} s**. "
    "Play it with clicks to check the beats line up. If the clicks come twice per felt beat, "
    "the song's real tempo is half this (or double if they come every other beat).")
c1, c2, c3 = st.columns(3)
accent_every = c1.select_slider("Accent every N beats", [0, 4, 8, 16, 32], value=8,
                                format_func=lambda n: "Off" if n == 0 else str(n),
                                help="A higher click marks the 1 of each count, to help "
                                     "find where the intro ends and the phrases start.")
first_accent = c2.number_input("First accent on beat #", 1, max(1, len(beats)), 1,
                               disabled=accent_every == 0,
                               help="Shift the accents until they land on the 1 of the music.")
preview_volume = c3.slider("Click volume", 0.1, 2.0, 0.6, 0.1, key="preview_click_volume")
if accent_every:
    marks = beats[first_accent - 1::accent_every][:8]
    st.caption(f"Accented beats at: {', '.join(f'{t:.1f}' for t in marks)} s …")
if st.toggle("Play with beat clicks", value=False):
    st.audio(click_preview(path, tuple(beats), accent_every, int(first_accent), preview_volume),
             sample_rate=PREVIEW_SR)
else:
    st.audio(path)


# ─── ramp settings ──────────────────────────────────────────────────────────

st.subheader("Ramp")
mode = st.radio("Set the ramp by", ["Speed (%)", "BPM"], horizontal=True)
c1, c2, c3 = st.columns(3)
if mode == "Speed (%)":
    start_pct = c1.number_input("Start speed (%)", 50, 200, 100, step=1)
    end_pct = c2.number_input("End speed (%)", 50, 200, 120, step=1)
    start_f, end_f = start_pct / 100, end_pct / 100
    base_bpm = bpm
else:
    base_bpm = c3.number_input(
        "Song's BPM", 30.0, 300.0, float(round(bpm, 1)), step=0.5,
        help="Detected tempo. Beat trackers sometimes report double or half the tempo you "
             "feel; correct it here so the start and end BPM mean what you expect.")
    start_bpm = c1.number_input("Start BPM", 30.0, 300.0, float(round(base_bpm, 1)), step=1.0)
    end_bpm = c2.number_input("End BPM", 30.0, 300.0, float(round(base_bpm * 1.2, 1)), step=1.0)
    start_f, end_f = start_bpm / base_bpm, end_bpm / base_bpm

c1, c2 = st.columns(2)
beats_per_step = c1.select_slider(
    "Change speed every N beats", STEP_CHOICES, value=8,
    help="1 is a smooth continuous ramp. 8 changes on each 8-count phrase.")
ramp_window = c2.slider(
    "Ramp between (seconds in the original song)", 0.0, float(round(duration, 1)),
    (0.0, float(round(beats[-1], 1))), step=0.5,
    help="Before the window the song plays at the start speed, after it at the end speed.")

try:
    plan = tr.plan_ramp(beats, duration, start_f, end_f, beats_per_step,
                        ramp_start_s=ramp_window[0], ramp_end_s=ramp_window[1])
except ValueError as e:
    st.error(f"{e}: speeds must be between {tr.MIN_FACTOR:.0%} and {tr.MAX_FACTOR:.0%} "
             "of the original.")
    st.stop()

out_duration = tr.output_duration(duration, plan)
m1, m2, m3, m4 = st.columns(4)
m1.metric("Original tempo", f"{base_bpm:.1f} BPM")
m2.metric("Ramped tempo", f"{base_bpm * start_f:.1f} → {base_bpm * end_f:.1f} BPM")
mins, secs = divmod(round(out_duration), 60)
m3.metric("Length", f"{mins}:{secs:02d}",
          f"{out_duration - duration:+.0f} s", delta_color="off")
m4.metric("Speed steps", len(plan.factors))

# Tempo over output time, as a step chart.
out_starts = tr.warp_times(plan.boundaries, plan)
chart = pd.DataFrame({
    "time_s": out_starts + [out_duration],
    "bpm": [base_bpm * f for f in plan.factors] + [base_bpm * plan.factors[-1]],
})
st.vega_lite_chart(chart, {
    "mark": {"type": "line", "interpolate": "step-after"},
    "encoding": {
        "x": {"field": "time_s", "type": "quantitative", "title": "Time in ramped song (s)"},
        "y": {"field": "bpm", "type": "quantitative", "title": "BPM", "scale": {"zero": False}},
    },
    "height": 220,
}, width="stretch")


# ─── render ─────────────────────────────────────────────────────────────────

st.subheader("Render")
c1, c2 = st.columns(2)
add_clicks = c1.checkbox("Add click track on the beats", False,
                         help="Handy for checking the ramp lines up with the music.")
click_volume = c2.slider("Click volume", 0.1, 2.0, 0.5, 0.1, disabled=not add_clicks)

stem = Path(path).stem
if mode == "BPM":
    suffix = f".ramp_{base_bpm * start_f:.0f}-{base_bpm * end_f:.0f}bpm_every{beats_per_step}"
else:
    suffix = f".ramp_{start_f * 100:.0f}-{end_f * 100:.0f}pct_every{beats_per_step}"
out_path = (OUTPUT_DIR / f"{stem}{suffix}{'.clicks' if add_clicks else ''}.mp3").resolve()
st.caption(f"Output: `{out_path}`")

settings_key = (path, tuple(plan.boundaries), tuple(plan.factors), add_clicks, click_volume)
if st.button("Render ramped MP3", type="primary"):
    warped_beats = tr.warp_times(beats, plan)
    with st.spinner("Time-stretching (about 30 s for a 4-minute song)…"):
        try:
            if add_clicks:
                with tempfile.TemporaryDirectory() as tmp:
                    wav = Path(tmp) / "ramped.wav"
                    tr.render(path, wav, plan)
                    y, sr = librosa.load(str(wav), sr=None, mono=True)
                clicks = librosa.clicks(times=np.asarray(warped_beats), sr=sr, length=len(y))
                mixed = y + click_volume * clicks
                mixed /= max(1.0, float(np.max(np.abs(mixed))))
                tr.encode_mp3(mixed, sr, out_path)
            else:
                tr.render(path, out_path, plan)
        except RuntimeError as e:
            st.error(str(e))
            st.stop()
    out_path.with_suffix(".beats.json").write_text(json.dumps({
        "source": str(Path(path).resolve()),
        "start_factor": start_f, "end_factor": end_f, "beats_per_step": beats_per_step,
        "segments": [{"start_s": b, "factor": f} for b, f in zip(plan.boundaries, plan.factors)],
        "beats": [round(b, 4) for b in warped_beats],
    }, indent=1), encoding="utf-8")
    st.session_state["ramp_result"] = (settings_key, str(out_path))

result = st.session_state.get("ramp_result")
if result and result[0] == settings_key and Path(result[1]).exists():
    st.success(f"Wrote {result[1]}")
    data = Path(result[1]).read_bytes()
    st.audio(data, format="audio/mpeg")
    st.download_button("Download MP3", data, file_name=Path(result[1]).name, mime="audio/mpeg")
elif result:
    st.info("Settings changed since the last render. Render again to hear them.")

