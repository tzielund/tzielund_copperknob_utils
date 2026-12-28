"""Catalog the local music collection: MP3 tags plus librosa audio analysis.

One JSON record per audio file is cached in `music_catalog/records/`, named by a
hash of the file's absolute path. A record is reused while the file's size,
mtime and ANALYSIS_VERSION are unchanged, so re-running only analyzes new or
modified files, and an interrupted scan resumes where it stopped.

Each record holds:
    path, size, mtime                       file identity
    title, artist, albumartist, album, year, genre, tracknumber, discnumber,
    composer, bpm_tag                       ID3 tags (via mutagen)
    duration_s, bitrate_kbps, sample_rate   MP3 stream info
    bpm, beat_count, first_beat_s,
    tempo_variation, beats                  librosa beat tracking
    (tempo_drift, tempo_min_bpm and tempo_max_bpm are derived from `beats`
    on load; see add_derived)
    key, key_confidence                     chroma + Krumhansl-Schmuckler profiles
    onset_profile, meter_scores             raw rhythm measurements (see rhythm_features);
    (meter, meter_confidence, feel, swing_8th and swing_16th are derived
    from them on load)
    rms_db, peak_db, dynamic_range_db       loudness
    error                                   set when tags or analysis failed

CLI (run from the repo root):
    uv run python music_catalog.py                     # scan DEFAULT_ROOTS
    uv run python music_catalog.py D:\\Music --workers 2
    uv run python music_catalog.py --tags-only         # skip audio analysis

Progress goes to `music_catalog/scan_status.json`, which the Streamlit page
polls, and `music_catalog/catalog.csv` is rewritten when the scan finishes.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

CATALOG_DIR = Path("music_catalog")
RECORDS_DIR = CATALOG_DIR / "records"
STATUS_PATH = CATALOG_DIR / "scan_status.json"
CSV_PATH    = CATALOG_DIR / "catalog.csv"

DEFAULT_ROOTS = [
    Path.home() / "Music",
    Path.home() / "OneDrive" / "Desktop" / "music",
]
AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".flac", ".ogg"}

# Bump when the analysis changes so existing records are recomputed.
ANALYSIS_VERSION = 2  # 2: onset_profile + meter_scores (swing, meter)
ANALYSIS_SR = 22050

# Columns written to catalog.csv, in order. `beats` stays in the JSON only.
CSV_COLUMNS = [
    "artist", "title", "album", "albumartist", "year", "genre",
    "tracknumber", "discnumber", "composer",
    "duration_s", "bpm", "bpm_tag", "tempo_drift", "tempo_min_bpm", "tempo_max_bpm",
    "tempo_variation", "beat_count", "first_beat_s",
    "meter", "meter_confidence", "feel", "swing_8th", "swing_16th",
    "key", "key_confidence", "rms_db", "peak_db", "dynamic_range_db",
    "bitrate_kbps", "sample_rate", "analyzed", "error", "path",
]

_TAG_KEYS = {
    "title": "title", "artist": "artist", "albumartist": "albumartist",
    "album": "album", "date": "year", "genre": "genre",
    "tracknumber": "tracknumber", "discnumber": "discnumber",
    "composer": "composer", "bpm": "bpm_tag",
}

# Krumhansl-Kessler key profiles, index 0 = tonic.
_MAJOR_PROFILE = [6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88]
_MINOR_PROFILE = [6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17]
_PITCHES = ["C", "C#", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B"]


# ─── discovery and caching ──────────────────────────────────────────────────

def find_audio_files(roots: list[Path]) -> list[Path]:
    files = []
    for root in roots:
        if not root.exists():
            continue
        for dirpath, _dirs, names in os.walk(root):
            for name in names:
                if Path(name).suffix.lower() in AUDIO_EXTS:
                    files.append(Path(dirpath) / name)
    return sorted(files)


def record_path(audio_path: Path) -> Path:
    digest = hashlib.sha1(str(audio_path.resolve()).lower().encode("utf-8")).hexdigest()
    return RECORDS_DIR / f"{digest}.json"


def load_record(audio_path: Path) -> dict | None:
    rp = record_path(audio_path)
    if not rp.exists():
        return None
    try:
        return json.loads(rp.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def is_current(record: dict | None, audio_path: Path, want_analysis: bool) -> bool:
    if not record:
        return False
    st = audio_path.stat()
    if record.get("size") != st.st_size or record.get("mtime") != int(st.st_mtime):
        return False
    if record.get("analysis_version") != ANALYSIS_VERSION:
        return False
    return record.get("analyzed", False) or not want_analysis


def load_all_records() -> list[dict]:
    records = []
    if RECORDS_DIR.exists():
        for rp in RECORDS_DIR.glob("*.json"):
            try:
                records.append(add_derived(json.loads(rp.read_text(encoding="utf-8"))))
            except (OSError, json.JSONDecodeError):
                pass
    return records


def song_choices() -> dict[str, str]:
    """"Artist — Title" label -> path for analyzed songs that still exist, sorted.

    For search-as-you-type song pickers (st.selectbox) on other pages.
    """
    songs = {}
    for r in load_all_records():
        if r.get("analyzed") and Path(r["path"]).exists():
            label = f"{r.get('artist') or '?'} — {r.get('title') or Path(r['path']).stem}"
            if label in songs:
                label += f"  ({r.get('album', '')})"
            songs[label] = r["path"]
    return dict(sorted(songs.items(), key=lambda kv: kv[0].lower()))


# ─── derived fields ─────────────────────────────────────────────────────────
# Computed from stored data on load rather than saved, so changing them never
# needs a re-scan.

DRIFT_WINDOW_BEATS = 32


def tempo_drift(beats: list[float]) -> tuple[float, float, float] | None:
    """How much the tempo actually moves over the song.

    Takes the median beat spacing over a rolling 32-beat window (immune to the
    beat-to-beat jitter that dominates `tempo_variation`), then compares the
    5th and 95th percentile of those local tempos. Returns (drift, min_bpm,
    max_bpm) where drift = max/min - 1, e.g. 0.03 for a steady song and 0.15
    for one that speeds up 15%. None if the song has too few beats.
    """
    import numpy as np
    from numpy.lib.stride_tricks import sliding_window_view

    ibi = np.diff(np.asarray(beats, dtype=float))
    if len(ibi) < 2 * DRIFT_WINDOW_BEATS or (ibi <= 0).any():
        return None
    local_bpm = 60.0 / np.median(sliding_window_view(ibi, DRIFT_WINDOW_BEATS), axis=1)
    lo, hi = np.percentile(local_bpm, [5, 95])
    return round(float(hi / lo - 1), 4), round(float(lo), 1), round(float(hi), 1)


METER_MIN_SCORE = 0.01      # below this neither grouping explains the accents: "uncertain"
METER_MIN_MARGIN = 0.5      # (triple - duple) / (triple + duple) needed to call it
SWING_THRESHOLD = 1.25      # long:short ratio above which a subdivision counts as swung
PEAK_PROMINENCE = 0.08


def meter_from_scores(scores: dict) -> tuple[str, float | None]:
    """Call 3/4 vs 4/4 from the stored per-grouping scores (see rhythm_features).

    Compares grouping in 3 with grouping in 4. They share no factor, so a strong
    2- or 4-beat pattern can't masquerade as 3 or the reverse. Returns (meter,
    confidence) with meter "3/4", "4/4" or "" when the evidence is too weak.
    """
    if not scores:
        return "", None
    triple = sum(s["3"] for s in scores.values()) / len(scores)
    duple = sum(s["4"] for s in scores.values()) / len(scores)
    if triple + duple <= 0:
        return "", None
    margin = (triple - duple) / (triple + duple)
    if max(triple, duple) < METER_MIN_SCORE or abs(margin) < METER_MIN_MARGIN:
        return "", round(abs(margin), 3)
    return ("3/4" if margin > 0 else "4/4"), round(abs(margin), 3)


def _profile_peaks(profile: list[float]) -> list[tuple[float, float]]:
    """(phase, height) of the peaks of a beat-folded onset profile, rotated so
    the strongest pulse is at phase 0. Phases run 0..1 across one beat."""
    import numpy as np
    from scipy.signal import find_peaks

    prof = np.asarray(profile, dtype=float)
    if prof.max() <= 0:
        return []
    prof = np.roll(prof / prof.max(), -int(np.argmax(prof)))
    n = len(prof)
    padded = np.concatenate([prof[-1:], prof, prof[:1]])  # circular, so phase 0 can't be lost
    idx, _ = find_peaks(padded, prominence=PEAK_PROMINENCE)
    peaks = []
    for i in idx:
        j = i - 1
        if 0 < j < n:  # skip the main pulse itself
            # parabolic interpolation for a sub-bin phase
            a, b, c = padded[i - 1], padded[i], padded[i + 1]
            d = 0.5 * (a - c) / (a - 2 * b + c) if (a - 2 * b + c) else 0.0
            peaks.append(((j + d) / n, float(b)))
    return peaks


def _long_short(p: float) -> float:
    """Off-beat position within a pulse -> long:short ratio. 0.5 -> 1.0, 2/3 -> 2.0.
    Symmetric, so a beat grid locked onto the off-beats reads the same."""
    p = min(max(p, 1 - p), 0.95)
    return p / (1 - p)


def feel_from_profile(profile: list[float]) -> tuple[str, float | None, float | None]:
    """Classify the rhythmic feel from the beat-folded onset profile.

    Returns (feel, swing_8th, swing_16th):
      feel: "triplet" (12/8-style, onsets at 1/3 and 2/3 but not 1/2),
            "swung 8ths", "swung 16ths", "straight", or "" if unclear.
      swing_8th / swing_16th: long:short ratios at the beat and half-beat level.
    Swung 16ths can also be swung 8ths with the tempo detected at half speed.
    """
    if not profile:
        return "", None, None
    peaks = _profile_peaks(profile)
    if not peaks:
        return "", None, None
    near = lambda x, tol=0.05: [h for p, h in peaks if abs(p - x) <= tol]  # noqa: E731
    if near(1 / 3) and near(2 / 3) and not near(0.5, 0.04):
        return "triplet", 2.0, None

    eighth = max(((p, h) for p, h in peaks if 0.25 <= p <= 0.75), key=lambda ph: ph[1], default=None)
    swing_8th = round(_long_short(eighth[0]), 2) if eighth else None
    sixteenths = [(p % 0.5) / 0.5 for p, h in peaks if 0.06 < p % 0.5 < 0.44]
    swing_16th = round(sum(_long_short(q) for q in sixteenths) / len(sixteenths), 2) if sixteenths else None

    if swing_8th is not None and swing_8th >= SWING_THRESHOLD:
        return "swung 8ths", swing_8th, swing_16th
    if swing_16th is not None and swing_16th >= SWING_THRESHOLD and (swing_8th or 1.0) < SWING_THRESHOLD:
        return "swung 16ths", swing_8th, swing_16th
    if swing_8th is not None or swing_16th is not None:
        return "straight", swing_8th, swing_16th
    return "", None, None


def add_derived(record: dict) -> dict:
    drift = tempo_drift(record["beats"]) if record.get("beats") else None
    record["tempo_drift"], record["tempo_min_bpm"], record["tempo_max_bpm"] = drift or (None, None, None)
    record["meter"], record["meter_confidence"] = meter_from_scores(record.get("meter_scores") or {})
    record["feel"], record["swing_8th"], record["swing_16th"] = feel_from_profile(record.get("onset_profile") or [])
    return record


# ─── tags ───────────────────────────────────────────────────────────────────

def read_tags(audio_path: Path) -> dict:
    import mutagen

    out: dict = {v: "" for v in _TAG_KEYS.values()}
    f = mutagen.File(audio_path, easy=True)
    if f is None:
        raise ValueError("unrecognized audio format")
    for src, dest in _TAG_KEYS.items():
        values = (f.tags or {}).get(src) if f.tags else None
        if values:
            out[dest] = "; ".join(str(v).strip() for v in values if str(v).strip())
    if out["year"]:
        out["year"] = out["year"][:4]
    info = f.info
    out["duration_s"]   = round(float(getattr(info, "length", 0) or 0), 2)
    bitrate             = getattr(info, "bitrate", 0) or 0
    out["bitrate_kbps"] = int(bitrate // 1000) if bitrate else None
    out["sample_rate"]  = getattr(info, "sample_rate", None)
    return out


# ─── audio analysis ─────────────────────────────────────────────────────────

def estimate_key(chroma) -> tuple[str, float]:
    """Correlate mean chroma with the 24 rotated major/minor key profiles."""
    import numpy as np

    profile = chroma.mean(axis=1)
    best_name, best_r, scores = "", -2.0, []
    for mode, template in (("major", _MAJOR_PROFILE), ("minor", _MINOR_PROFILE)):
        for tonic in range(12):
            r = float(np.corrcoef(profile, np.roll(template, tonic))[0, 1])
            scores.append(r)
            if r > best_r:
                best_name, best_r = f"{_PITCHES[tonic]} {mode}", r
    scores.sort(reverse=True)
    # Confidence: how far the best key stands above the runner-up.
    confidence = scores[0] - scores[1] if len(scores) > 1 else 0.0
    return best_name, round(confidence, 3)


CHROMA_HOP = 512     # fine enough to sync chroma to beats for meter detection
ONSET_HOP = 128      # ~6 ms, so swing positions within a beat are resolvable
PROFILE_BINS = 96    # phases per beat in onset_profile
HIGH_BAND_HZ = 3000  # hi-hats and cymbals carry the swing
BASS_BAND_HZ = 200   # kick and bass mark downbeats


def rhythm_features(y, sr: int, beats, chroma) -> dict:
    """Raw measurements behind meter and swing, stored so the calls made from
    them (meter_from_scores, feel_from_profile) can be tuned without a re-scan.

    onset_profile: high-band onset strength averaged across every
        beat at PROFILE_BINS phases. Off-beat peaks show straight (1/2) vs
        swung (~2/3) subdivisions.
    meter_scores: for bass hits, all onsets and chord changes, the
        share of their beat-to-beat variance explained by position in a bar of
        2, 3 or 4 beats.
    """
    import librosa
    import numpy as np

    # No harmonic/percussive separation: it cost ~15 s a song and didn't change the results.
    mel = librosa.feature.melspectrogram(y=y, sr=sr, hop_length=ONSET_HOP, n_mels=128)
    mel_db = librosa.power_to_db(mel)
    freqs = librosa.mel_frequencies(n_mels=128, fmax=sr / 2)
    env_high = librosa.onset.onset_strength(S=mel_db[freqs >= HIGH_BAND_HZ], sr=sr, hop_length=ONSET_HOP)
    env_bass = librosa.onset.onset_strength(S=mel_db[freqs <= BASS_BAND_HZ], sr=sr, hop_length=ONSET_HOP)
    env_all = librosa.onset.onset_strength(S=mel_db, sr=sr, hop_length=ONSET_HOP)

    # Swing: fold the high-band onsets onto one beat.
    t = librosa.frames_to_time(np.arange(len(env_high)), sr=sr, hop_length=ONSET_HOP)
    phases = (np.arange(PROFILE_BINS) + 0.5) / PROFILE_BINS
    rows = [np.interp(a + phases * (b - a), t, env_high) for a, b in zip(beats[:-1], beats[1:])]
    profile = np.mean(rows, axis=0)
    profile = profile / profile.max() if profile.max() > 0 else profile

    # Meter: per-beat accents and chord changes, grouped in bars of 2, 3 and 4.
    onset_frames = librosa.time_to_frames(beats, sr=sr, hop_length=ONSET_HOP)
    w = 3
    def at_beats(env):
        return np.array([env[max(0, f - w): f + w + 1].max() for f in onset_frames if f + w < len(env)])
    chroma_frames = librosa.time_to_frames(beats, sr=sr, hop_length=CHROMA_HOP)
    bc = librosa.util.sync(chroma, chroma_frames, aggregate=np.median)
    bc = bc / (np.linalg.norm(bc, axis=0, keepdims=True) + 1e-9)
    chord_change = np.r_[0.0, 1 - np.sum(bc[:, 1:] * bc[:, :-1], axis=0)]

    def grouping_share(x, m):
        n = len(x) // m * m
        if n < 4 * m or x[:n].var() == 0:
            return 0.0
        return float(x[:n].reshape(-1, m).mean(axis=0).var() / x[:n].var())

    scores = {}
    for name, x in (("bass", at_beats(env_bass)), ("onset", at_beats(env_all)), ("chord", chord_change)):
        scores[name] = {str(m): round(grouping_share(np.asarray(x, dtype=float), m), 4) for m in (2, 3, 4)}
    return {"onset_profile": [round(float(v), 3) for v in profile], "meter_scores": scores}


def analyze_audio(audio_path: Path) -> dict:
    import librosa
    import numpy as np

    y, sr = librosa.load(str(audio_path), sr=ANALYSIS_SR, mono=True)
    out: dict = {}

    tempo, beat_frames = librosa.beat.beat_track(y=y, sr=sr)
    beats = librosa.frames_to_time(beat_frames, sr=sr)
    out["bpm"]          = round(float(np.atleast_1d(tempo)[0]), 2)
    out["beat_count"]   = int(len(beats))
    out["first_beat_s"] = round(float(beats[0]), 3) if len(beats) else None
    out["beats"]        = [round(float(b), 4) for b in beats]
    if len(beats) > 2:
        ibi = np.diff(beats)
        # Coefficient of variation of the beat spacing. Mostly measures
        # beat-to-beat jitter (frame quantization makes fast songs look
        # jittery); use tempo_drift for real tempo changes.
        out["tempo_variation"] = round(float(ibi.std() / ibi.mean()), 4)
    else:
        out["tempo_variation"] = None

    chroma = librosa.feature.chroma_cqt(y=y, sr=sr, hop_length=CHROMA_HOP)
    out["key"], out["key_confidence"] = estimate_key(chroma)
    if len(beats) >= 16:
        out.update(rhythm_features(y, sr, beats, chroma))

    rms = librosa.feature.rms(y=y)[0]
    rms_db = librosa.amplitude_to_db(rms, ref=1.0)
    audible = rms_db[rms_db > -60] if (rms_db > -60).any() else rms_db
    out["rms_db"]           = round(float(librosa.amplitude_to_db([np.sqrt(np.mean(rms ** 2))], ref=1.0)[0]), 2)
    out["peak_db"]          = round(float(librosa.amplitude_to_db([np.max(np.abs(y))], ref=1.0)[0]), 2)
    out["dynamic_range_db"] = round(float(np.percentile(audible, 95) - np.percentile(audible, 10)), 2)
    return out


def build_record(audio_path: Path, want_analysis: bool) -> dict:
    """Read tags and (optionally) analyze one file. Runs in a worker process."""
    st = audio_path.stat()
    record = {
        "path": str(audio_path.resolve()),
        "size": st.st_size,
        "mtime": int(st.st_mtime),
        "analysis_version": ANALYSIS_VERSION,
        "analyzed": False,
        "error": "",
    }
    errors = []
    try:
        record.update(read_tags(audio_path))
    except Exception as e:  # noqa: BLE001 - keep scanning past bad files
        errors.append(f"tags: {e}")
    if not record.get("title"):
        record["title"] = audio_path.stem
    if want_analysis:
        try:
            record.update(analyze_audio(audio_path))
            record["analyzed"] = True
        except Exception as e:  # noqa: BLE001
            errors.append(f"analysis: {e}")
    record["error"] = "; ".join(errors)

    rp = record_path(audio_path)
    rp.parent.mkdir(parents=True, exist_ok=True)
    tmp = rp.with_suffix(".tmp")
    tmp.write_text(json.dumps(record), encoding="utf-8")
    tmp.replace(rp)
    return record


# ─── output ─────────────────────────────────────────────────────────────────

def write_csv(records: list[dict], path: Path = CSV_PATH) -> None:
    import csv

    path.parent.mkdir(parents=True, exist_ok=True)
    rows = sorted(records, key=lambda r: (str(r.get("artist", "")).lower(),
                                          str(r.get("album", "")).lower(),
                                          str(r.get("path", "")).lower()))
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({c: ("" if r.get(c) is None else r.get(c)) for c in CSV_COLUMNS})


def write_status(**fields) -> None:
    STATUS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATUS_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(fields), encoding="utf-8")
    tmp.replace(STATUS_PATH)


def read_status() -> dict:
    try:
        return json.loads(STATUS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


# ─── scan ───────────────────────────────────────────────────────────────────

def scan(roots: list[Path], workers: int, want_analysis: bool = True) -> None:
    started = time.time()
    files = find_audio_files(roots)
    todo = [p for p in files if not is_current(load_record(p), p, want_analysis)]
    total, done, failed = len(todo), 0, 0
    print(f"{len(files)} audio files; {total} need {'analysis' if want_analysis else 'tags'}.")

    def status(state: str, current: str = "") -> None:
        write_status(state=state, pid=os.getpid(), started=started, updated=time.time(),
                     files=len(files), total=total, done=done, failed=failed,
                     current=current, roots=[str(r) for r in roots])

    status("running")
    if todo:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(build_record, p, want_analysis): p for p in todo}
            for fut in as_completed(futures):
                p = futures[fut]
                try:
                    if fut.result().get("error"):
                        failed += 1
                except Exception as e:  # noqa: BLE001 - worker crashed on this file
                    failed += 1
                    print(f"FAILED {p}: {e}")
                done += 1
                elapsed = time.time() - started
                eta = elapsed / done * (total - done)
                print(f"[{done}/{total}] {p.name}  (eta {eta / 60:.0f} min)", flush=True)
                status("running", current=p.name)

    # Only keep records for files still present under the scanned roots.
    present = {str(p.resolve()) for p in files}
    write_csv([r for r in load_all_records() if r.get("path") in present])
    status("finished")
    print(f"Done in {(time.time() - started) / 60:.1f} min; {failed} with errors. Wrote {CSV_PATH}.")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("roots", nargs="*", type=Path, help="folders to scan (default: ~/Music and OneDrive Desktop music)")
    ap.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) - 1))
    ap.add_argument("--tags-only", action="store_true", help="read tags without audio analysis")
    args = ap.parse_args()
    scan(args.roots or DEFAULT_ROOTS, args.workers, want_analysis=not args.tags_only)


if __name__ == "__main__":
    main()
