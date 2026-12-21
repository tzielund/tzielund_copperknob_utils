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
ANALYSIS_VERSION = 1
ANALYSIS_SR = 22050

# Columns written to catalog.csv, in order. `beats` stays in the JSON only.
CSV_COLUMNS = [
    "artist", "title", "album", "albumartist", "year", "genre",
    "tracknumber", "discnumber", "composer",
    "duration_s", "bpm", "bpm_tag", "tempo_drift", "tempo_min_bpm", "tempo_max_bpm",
    "tempo_variation", "beat_count", "first_beat_s",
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


def add_derived(record: dict) -> dict:
    drift = tempo_drift(record["beats"]) if record.get("beats") else None
    record["tempo_drift"], record["tempo_min_bpm"], record["tempo_max_bpm"] = drift or (None, None, None)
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

    chroma = librosa.feature.chroma_cqt(y=y, sr=sr, hop_length=2048)
    out["key"], out["key_confidence"] = estimate_key(chroma)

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
