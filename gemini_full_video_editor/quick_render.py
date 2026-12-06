"""Quick render: cover burned-in text (blur / pixelate / black boxes), burn a new subtitle at a
chosen height, put a logo on top and replace (or mix) the audio — one ffmpeg pass per video.

Every position is stored as a fraction of the video's width/height, so one layout made on one
episode applies to every episode of the series even if the resolution differs.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import threading
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

from .media_utils import probe_media
from .models import Cue
from .srt_utils import read_srt


COVER_BLUR = "blur"
COVER_PIXEL = "pixel"
COVER_BLACK = "black"

LENGTH_VIDEO = "video"
LENGTH_AUDIO = "audio"

ENCODER_AUTO = "auto"
ENCODER_X264 = "libx264"
HW_ENCODERS = ("h264_nvenc", "h264_qsv", "h264_amf")


@dataclass
class Box:
    """Rectangle as fractions (0..1) of the frame."""

    x: float
    y: float
    w: float
    h: float

    def clamp(self) -> "Box":
        w = min(max(self.w, 0.005), 1.0)
        h = min(max(self.h, 0.005), 1.0)
        x = min(max(self.x, 0.0), 1.0 - w)
        y = min(max(self.y, 0.0), 1.0 - h)
        return Box(x, y, w, h)

    def pixels(self, width: int, height: int) -> tuple[int, int, int, int]:
        """Even pixel rectangle inside the frame (yuv420 needs even sizes)."""
        x = int(round(self.x * width)) // 2 * 2
        y = int(round(self.y * height)) // 2 * 2
        w = max(4, int(round(self.w * width)) // 2 * 2)
        h = max(4, int(round(self.h * height)) // 2 * 2)
        w = min(w, (width - x) // 2 * 2)
        h = min(h, (height - y) // 2 * 2)
        return x, y, w, h


@dataclass
class SubtitleStyle:
    enabled: bool = True
    # Bottom edge of the text block, fraction of the height (text grows upward).
    bottom: float = 0.92
    # Font size as a fraction of the video height.
    size: float = 0.055
    font: str = "Arial"
    color: str = "#FFFFFF"
    outline_color: str = "#000000"
    outline: float = 0.12  # fraction of the font size
    bold: bool = True
    box: bool = False  # dark box behind the text (also hides what is under it)
    box_opacity: int = 70  # percent
    max_width: float = 0.9  # fraction of the width a line may use


@dataclass
class LogoStyle:
    path: str = ""
    # Top-left corner and width as fractions; height follows the image aspect.
    x: float = 0.82
    y: float = 0.03
    w: float = 0.15
    opacity: int = 100


@dataclass
class Layout:
    boxes: list[Box] = field(default_factory=list)
    cover: str = COVER_BLUR
    strength: int = 20
    subtitle: SubtitleStyle = field(default_factory=SubtitleStyle)
    logo: LogoStyle = field(default_factory=LogoStyle)
    mute_original: bool = True
    original_volume: int = 100
    new_volume: int = 100
    length: str = LENGTH_VIDEO

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "Layout":
        layout = cls()
        if not isinstance(data, dict):
            return layout
        try:
            layout.boxes = [Box(**box).clamp() for box in data.get("boxes", []) if isinstance(box, dict)]
        except TypeError:
            layout.boxes = []
        for name in ("cover", "strength", "mute_original", "original_volume", "new_volume", "length"):
            if name in data:
                setattr(layout, name, data[name])
        for attr, kind in (("subtitle", SubtitleStyle), ("logo", LogoStyle)):
            raw = data.get(attr)
            if isinstance(raw, dict):
                known = {key: value for key, value in raw.items() if key in kind.__dataclass_fields__}
                setattr(layout, attr, kind(**known))
        return layout


@dataclass
class RenderJob:
    video: Path
    output: Path
    audio: Path | None = None
    srt: Path | None = None


# ---------- helpers ----------
def _ass_color(hex_color: str, alpha: int = 0) -> str:
    """#RRGGBB + alpha (0 opaque .. 255 transparent) -> &HAABBGGRR."""
    value = hex_color.strip().lstrip("#")
    if not re.fullmatch(r"[0-9a-fA-F]{6}", value):
        value = "FFFFFF"
    red, green, blue = value[0:2], value[2:4], value[4:6]
    return f"&H{alpha:02X}{blue}{green}{red}".upper()


def _ass_time(seconds: float) -> str:
    centis = max(0, int(round(seconds * 100)))
    hours, rest = divmod(centis, 360000)
    minutes, rest = divmod(rest, 6000)
    secs, centis = divmod(rest, 100)
    return f"{hours}:{minutes:02d}:{secs:02d}.{centis:02d}"


def _ass_text(text: str) -> str:
    text = text.replace("\r", "").strip().replace("{", "(").replace("}", ")")
    return "\\N".join(line.strip() for line in text.split("\n") if line.strip())


def font_pixels(style: SubtitleStyle, height: int) -> int:
    return max(8, int(round(style.size * height)))


def write_ass(cues: list[Cue], style: SubtitleStyle, width: int, height: int, path: Path) -> None:
    size = font_pixels(style, height)
    side = max(0, int(round(width * (1 - style.max_width) / 2)))
    margin_v = max(0, int(round((1 - style.bottom) * height)))
    outline = max(0.0, style.outline * size)
    if style.box:
        alpha = int(round(255 * (1 - style.box_opacity / 100)))
        border_style, outline_color = 3, _ass_color("#000000", alpha)
        outline = max(outline, size * 0.15)
    else:
        border_style, outline_color = 1, _ass_color(style.outline_color)
    font = style.font.replace(",", " ").strip() or "Arial"
    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {width}",
        f"PlayResY: {height}",
        "WrapStyle: 0",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Default,{font},{size},{_ass_color(style.color)},&H000000FF,{outline_color},&H00000000,"
        f"{-1 if style.bold else 0},0,0,0,100,100,0,0,{border_style},{outline:.1f},0,2,{side},{side},{margin_v},1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    for cue in cues:
        text = _ass_text(cue.text)
        if text and cue.end > cue.start:
            lines.append(f"Dialogue: 0,{_ass_time(cue.start)},{_ass_time(cue.end)},Default,,0,0,0,,{text}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")


def logo_size(logo: LogoStyle, width: int, height: int) -> tuple[int, int, int, int] | None:
    """Pixel x, y, w, h of the logo, or None when there is no usable logo."""
    if not logo.path or not Path(logo.path).is_file():
        return None
    try:
        from PIL import Image

        with Image.open(logo.path) as image:
            aspect = image.height / max(1, image.width)
    except Exception:
        return None
    w = max(2, int(round(logo.w * width)) // 2 * 2)
    h = max(2, int(round(w * aspect)) // 2 * 2)
    x = int(round(logo.x * width))
    y = int(round(logo.y * height))
    return x, y, w, h


@lru_cache(maxsize=1)
def available_encoders() -> tuple[str, ...]:
    """Hardware H.264 encoders that actually work on this machine, then libx264."""
    working: list[str] = []
    for encoder in HW_ENCODERS:
        try:
            result = subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                 "color=c=black:s=320x240:d=0.2", "-c:v", encoder, "-f", "null", "-"],
                capture_output=True, timeout=20,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if result.returncode == 0:
            working.append(encoder)
    working.append(ENCODER_X264)
    return tuple(working)


def resolve_encoder(choice: str) -> str:
    if choice == ENCODER_AUTO:
        return available_encoders()[0]
    return choice


def encoder_args(encoder: str, quality: int) -> list[str]:
    """quality: x264-style CRF (lower = better, 18..28)."""
    if encoder == "h264_nvenc":
        return ["-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr", "-cq", str(quality + 1), "-b:v", "0"]
    if encoder == "h264_qsv":
        return ["-c:v", "h264_qsv", "-preset", "faster", "-global_quality", str(quality + 2)]
    if encoder == "h264_amf":
        return ["-c:v", "h264_amf", "-quality", "speed", "-rc", "cqp",
                "-qp_i", str(quality), "-qp_p", str(quality + 2), "-qp_b", str(quality + 4)]
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", str(quality)]


# ---------- command ----------
def _cover_filters(layout: Layout, width: int, height: int, label: str) -> tuple[list[str], str]:
    parts: list[str] = []
    current = label
    strength = max(1, int(layout.strength))
    for index, box in enumerate(layout.boxes):
        x, y, w, h = box.clamp().pixels(width, height)
        if w < 4 or h < 4:
            continue
        out = f"cv{index}"
        if layout.cover == COVER_BLACK:
            parts.append(f"[{current}]drawbox=x={x}:y={y}:w={w}:h={h}:color=black@1:t=fill[{out}]")
        else:
            if layout.cover == COVER_PIXEL:
                block = max(2, strength)
                effect = (f"scale={max(1, w // block)}:{max(1, h // block)}:flags=area,"
                          f"scale={w}:{h}:flags=neighbor")
            else:
                # Two passes so even big text turns into a smooth smear.
                effect = f"gblur=sigma={strength},gblur=sigma={strength}"
            parts.append(
                f"[{current}]split=2[cb{index}][cc{index}];"
                f"[cc{index}]crop={w}:{h}:{x}:{y},{effect}[cx{index}];"
                f"[cb{index}][cx{index}]overlay={x}:{y}[{out}]"
            )
        current = out
    return parts, current


def build_command(
    job: RenderJob,
    layout: Layout,
    work_dir: Path,
    *,
    encoder: str = ENCODER_X264,
    quality: int = 20,
    preview_at: float | None = None,
    preview_path: Path | None = None,
) -> tuple[list[str], float]:
    """ffmpeg command (run with cwd=work_dir) and the output duration in seconds."""
    info = probe_media(job.video)
    width, height = info.width, info.height
    if width <= 0 or height <= 0:
        raise RuntimeError(f"Không đọc được kích thước video: {job.video.name}")
    preview = preview_at is not None

    audio_duration = 0.0
    if job.audio is not None and not preview:
        audio_duration = probe_media(job.audio).duration
    duration = info.duration
    if layout.length == LENGTH_AUDIO and audio_duration > 0:
        duration = audio_duration

    command = ["ffmpeg", "-hide_banner", "-y", "-loglevel", "error"]
    if preview:
        command += ["-ss", f"{max(0.0, preview_at):.3f}", "-copyts"]
    command += ["-i", str(job.video)]
    inputs = 1
    audio_index = logo_index = None
    if job.audio is not None and not preview:
        command += ["-i", str(job.audio)]
        audio_index, inputs = inputs, inputs + 1
    logo_rect = logo_size(layout.logo, width, height)
    if logo_rect is not None:
        command += ["-i", str(Path(layout.logo.path).resolve())]
        logo_index, inputs = inputs, inputs + 1

    filters, current = _cover_filters(layout, width, height, "0:v")

    if layout.subtitle.enabled and job.srt is not None:
        cues, _encoding, _repaired = read_srt(job.srt)
        write_ass(cues, layout.subtitle, width, height, work_dir / "subs.ass")
        filters.append(f"[{current}]ass=subs.ass[vs]")
        current = "vs"

    if logo_rect is not None:
        lx, ly, lw, lh = logo_rect
        alpha = max(0, min(100, int(layout.logo.opacity))) / 100
        filters.append(f"[{logo_index}:v]scale={lw}:{lh},format=rgba,colorchannelmixer=aa={alpha:.2f}[lg]")
        filters.append(f"[{current}][lg]overlay={lx}:{ly}:format=auto[vl]")
        current = "vl"

    extra = duration - info.duration
    if not preview and extra > 0.05:
        # New audio is longer than the video: hold the last frame.
        filters.append(f"[{current}]tpad=stop_mode=clone:stop_duration={extra:.3f}[vt]")
        current = "vt"
    filters.append(f"[{current}]format=yuv420p[vout]")

    audio_label = None
    if not preview:
        original = 0.0 if layout.mute_original or not info.has_audio else layout.original_volume / 100
        new = layout.new_volume / 100
        if audio_index is not None and original > 0:
            filters.append(f"[0:a]volume={original:.2f}[ao]")
            filters.append(f"[{audio_index}:a]volume={new:.2f}[an]")
            filters.append("[ao][an]amix=inputs=2:duration=longest:normalize=0,apad[aout]")
            audio_label = "aout"
        elif audio_index is not None:
            filters.append(f"[{audio_index}:a]volume={new:.2f},apad[aout]")
            audio_label = "aout"
        elif original > 0:
            filters.append(f"[0:a]volume={original:.2f},apad[aout]")
            audio_label = "aout"

    (work_dir / "filters.txt").write_text(";\n".join(filters), encoding="utf-8")
    command += ["-filter_complex_script", "filters.txt", "-map", "[vout]"]
    if preview:
        command += ["-frames:v", "1", "-update", "1", str(preview_path)]
        return command, 0.0
    if audio_label:
        command += ["-map", f"[{audio_label}]", "-c:a", "aac", "-b:a", "192k"]
    else:
        command += ["-an"]
    command += encoder_args(encoder, quality)
    command += ["-t", f"{duration:.3f}", "-movflags", "+faststart",
                "-progress", "pipe:1", "-nostats", str(job.output)]
    return command, duration


# ---------- run ----------
def grab_frame(video: Path, seconds: float, target: Path) -> None:
    """Plain frame of the source video at `seconds` (PNG)."""
    result = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{max(0.0, seconds):.3f}",
         "-i", str(video), "-frames:v", "1", "-update", "1", str(target)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if result.returncode != 0 or not target.exists():
        raise RuntimeError(result.stderr.strip() or "ffmpeg không lấy được khung hình")


def render_preview(job: RenderJob, layout: Layout, seconds: float, target: Path) -> None:
    """One frame at `seconds` with every effect applied, exactly as the render will look."""
    work = Path(tempfile.mkdtemp(prefix="quick_render_"))
    try:
        command, _ = build_command(job, layout, work, preview_at=seconds, preview_path=target.resolve())
        result = subprocess.run(command, cwd=work, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if result.returncode != 0 or not target.exists():
            raise RuntimeError(result.stderr.strip()[-1500:] or "ffmpeg lỗi khi xem trước")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def render(
    job: RenderJob,
    layout: Layout,
    *,
    encoder: str,
    quality: int,
    on_progress: Callable[[float], None],
    cancel: threading.Event,
) -> None:
    job.output.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="quick_render_"))
    partial = job.output.with_name(job.output.stem + ".part" + job.output.suffix)
    try:
        real_output = job.output
        job.output = partial
        try:
            command, duration = build_command(job, layout, work, encoder=encoder, quality=quality)
        finally:
            job.output = real_output
        process = subprocess.Popen(
            command, cwd=work, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
        )
        errors: list[str] = []
        reader = threading.Thread(target=lambda: errors.extend(process.stderr or []), daemon=True)
        reader.start()
        assert process.stdout is not None
        for line in process.stdout:
            if cancel.is_set():
                process.kill()
                break
            key, _, value = line.strip().partition("=")
            if key in ("out_time_us", "out_time_ms") and value.isdigit() and duration > 0:
                on_progress(min(1.0, int(value) / 1_000_000 / duration))
        process.wait()
        reader.join(timeout=5)
        if cancel.is_set():
            raise RuntimeError("Đã dừng")
        if process.returncode != 0:
            raise RuntimeError("".join(errors).strip()[-1500:] or f"ffmpeg lỗi (mã {process.returncode})")
        partial.replace(job.output)
        on_progress(1.0)
    finally:
        partial.unlink(missing_ok=True)
        shutil.rmtree(work, ignore_errors=True)
