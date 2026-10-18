"""Lay a looping background music track under a video that already has its own audio.

The picture is stream-copied (re-encoded only when the codec can't go into MP4), so a
batch of videos is fast. A music *folder* can be given: tracks are used in turn.
"""

from __future__ import annotations

import threading
from pathlib import Path

from .models import MediaInfo
from .silence_trim import MusicOptions, music_filter
from .voiceover import _run


MUSIC_EXTENSIONS = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}
OUTPUT_SUFFIX = "_music"


def music_tracks(source: Path) -> list[Path]:
    """One file, or every audio file in a folder (sorted by name)."""
    if source.is_file():
        return [source]
    if source.is_dir():
        return sorted(
            (path for path in source.iterdir() if path.suffix.lower() in MUSIC_EXTENSIONS),
            key=lambda path: path.name.lower(),
        )
    return []


def build_command(
    video: Path,
    output: Path,
    info: MediaInfo,
    music: MusicOptions,
    original_volume: float,
    *,
    copy_video: bool,
    audio_bitrate: str = "192k",
) -> list[str]:
    duration = info.duration
    inputs = ["-i", str(video)]
    if info.has_audio:
        source = f"[0:a]aresample=48000,volume={max(0.0, original_volume):.3f}[orig];"
        music_input = 1
    else:
        # Silent stand-in so the music still has a track to be mixed into.
        inputs += ["-f", "lavfi", "-t", f"{duration:.3f}", "-i", "anullsrc=r=48000:cl=stereo"]
        source = "[1:a]anull[orig];"
        music_input = 2
    inputs += ["-stream_loop", "-1", "-i", str(music.path)]
    graph = source + music_filter(music, music_input, duration, "[orig]", "[aout]")
    command = ["ffmpeg", "-y", "-hide_banner", *inputs, "-filter_complex", graph]
    command += ["-map", "0:v:0", "-map", "[aout]"]
    if copy_video:
        command += ["-c:v", "copy"]
    else:
        command += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p"]
    command += ["-c:a", "aac", "-b:a", audio_bitrate, "-t", f"{duration:.3f}"]
    command += ["-movflags", "+faststart", str(output)]
    return command


def add_background_music(
    video: Path,
    output: Path,
    info: MediaInfo,
    music: MusicOptions,
    original_volume: float = 1.0,
    cancel_event: threading.Event | None = None,
) -> Path:
    """Write `output` = video + (original audio mixed with the looping music)."""
    if info.duration <= 0:
        raise RuntimeError("Không đọc được độ dài video.")
    if not info.width:
        raise RuntimeError("File không có hình (chỉ gắn nhạc cho video).")
    output.parent.mkdir(parents=True, exist_ok=True)
    partial = output.with_name(output.stem + ".part" + output.suffix)
    last_error = "unknown error"
    try:
        for copy_video in (True, False):
            command = build_command(
                video, partial, info, music, original_volume, copy_video=copy_video
            )
            result = _run(command, cancel_event)
            if result.returncode == 0 and partial.is_file() and partial.stat().st_size > 0:
                partial.replace(output)
                return output
            last_error = ((result.stderr or "").strip().splitlines()[-1:] or [last_error])[0]
        raise RuntimeError(f"ffmpeg không gắn được nhạc nền: {last_error}")
    finally:
        partial.unlink(missing_ok=True)
