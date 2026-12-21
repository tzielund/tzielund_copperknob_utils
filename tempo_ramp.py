"""Gradually change a song's tempo without changing its pitch.

The song is split into segments on beat boundaries (every N beats), and each
segment gets a slightly different speed factor along a ramp, e.g. 1.00 at the
start to 1.20 at the end. Rendering is a single ffmpeg pass through the Rubber
Band time-stretcher, with `asendcmd` changing its tempo at each segment
boundary, so there are no splice seams to crossfade.

Uses the ffmpeg binary bundled with imageio-ffmpeg (a moviepy dependency),
which includes the rubberband filter, so no system ffmpeg is needed.

Timing model: a speed factor f plays the original audio f times faster, so a
stretch of original time d lasts d / f in the output. `warp_times` applies the
same piecewise mapping to beat positions, so the output's beat grid is known
without re-detecting it.
"""

from __future__ import annotations

import subprocess
import tempfile
from bisect import bisect_right
from dataclasses import dataclass
from pathlib import Path

MIN_FACTOR, MAX_FACTOR = 0.5, 2.0


def ffmpeg_exe() -> str:
    import imageio_ffmpeg

    return imageio_ffmpeg.get_ffmpeg_exe()


@dataclass
class RampPlan:
    boundaries: list[float]  # segment start times in the ORIGINAL audio; boundaries[0] == 0
    factors: list[float]     # speed factor for each segment (same length as boundaries)

    def factor_at(self, t: float) -> float:
        return self.factors[max(0, bisect_right(self.boundaries, t) - 1)]


def plan_ramp(
    beats: list[float],
    duration: float,
    start_factor: float,
    end_factor: float,
    beats_per_step: int = 8,
    ramp_start_s: float = 0.0,
    ramp_end_s: float | None = None,
) -> RampPlan:
    """Build segment boundaries on every `beats_per_step`-th beat and a linear ramp.

    Before `ramp_start_s` the song plays at `start_factor`; after `ramp_end_s`
    (default: the last beat) at `end_factor`. Between them, each segment's
    factor is interpolated at the segment's midpoint, so the first and last
    ramp segments sit just inside the requested range.
    """
    for f in (start_factor, end_factor):
        if not MIN_FACTOR <= f <= MAX_FACTOR:
            raise ValueError(f"A speed of {f:.0%} is out of range")
    if ramp_end_s is None:
        ramp_end_s = beats[-1] if beats else duration
    if ramp_end_s <= ramp_start_s:
        raise ValueError("ramp end must be after ramp start")

    step_beats = [b for b in beats[::max(1, beats_per_step)] if 0 < b < duration]
    boundaries = [0.0] + step_beats
    ends = boundaries[1:] + [duration]

    factors = []
    for start, end in zip(boundaries, ends):
        mid = (start + end) / 2
        frac = min(1.0, max(0.0, (mid - ramp_start_s) / (ramp_end_s - ramp_start_s)))
        factors.append(round(start_factor + frac * (end_factor - start_factor), 5))

    # Merge neighbouring segments with the same factor (the held parts).
    merged_b, merged_f = [boundaries[0]], [factors[0]]
    for b, f in zip(boundaries[1:], factors[1:]):
        if f != merged_f[-1]:
            merged_b.append(b)
            merged_f.append(f)
    return RampPlan(merged_b, merged_f)


def warp_times(times: list[float], plan: RampPlan) -> list[float]:
    """Map original-audio times to output times under the plan."""
    # Output time at each boundary.
    out_at = [0.0]
    for i in range(1, len(plan.boundaries)):
        seg = plan.boundaries[i] - plan.boundaries[i - 1]
        out_at.append(out_at[-1] + seg / plan.factors[i - 1])
    result = []
    for t in times:
        i = max(0, bisect_right(plan.boundaries, t) - 1)
        result.append(out_at[i] + (t - plan.boundaries[i]) / plan.factors[i])
    return result


def output_duration(duration: float, plan: RampPlan) -> float:
    return warp_times([duration], plan)[0]


def render(
    in_path: str | Path,
    out_path: str | Path,
    plan: RampPlan,
    mp3_bitrate: str = "192k",
) -> None:
    """Render the ramped song with ffmpeg + Rubber Band. Output format from the extension."""
    out_path = Path(out_path).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    codec = ["-codec:a", "libmp3lame", "-b:a", mp3_bitrate] if out_path.suffix.lower() == ".mp3" else []
    with tempfile.TemporaryDirectory() as tmp:
        # asendcmd timestamps are input-side (before rubberband), i.e. original-audio time.
        # The command file is referenced by a bare name with cwd=tmp, which sidesteps
        # escaping Windows drive colons inside the filter graph.
        cmds = "".join(f"{b:.4f} rubberband tempo {f};\n"
                       for b, f in zip(plan.boundaries, plan.factors))
        (Path(tmp) / "cmds.txt").write_text(cmds, encoding="ascii")
        afilter = (f"asendcmd=f=cmds.txt,"
                   f"rubberband=tempo={plan.factors[0]}:pitchq=quality:transients=crisp")
        cmd = [ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y",
               "-i", str(Path(in_path).resolve()), "-vn", "-af", afilter, *codec, str(out_path)]
        result = subprocess.run(cmd, cwd=tmp, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {result.stderr.strip()[:800]}")


def encode_mp3(samples, sr: int, out_path: str | Path, mp3_bitrate: str = "192k") -> None:
    """Write a float sample array to MP3 via the bundled ffmpeg."""
    import soundfile as sf

    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        wav = Path(tmp) / "in.wav"
        sf.write(wav, samples, sr, format="WAV")
        cmd = [ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y", "-i", str(wav),
               "-codec:a", "libmp3lame", "-b:a", mp3_bitrate, str(Path(out_path).resolve())]
        result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"MP3 encoding failed: {result.stderr.strip()[:800]}")
