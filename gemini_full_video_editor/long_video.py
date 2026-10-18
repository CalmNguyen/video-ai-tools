"""One long narrated video from many short videos and their SRTs.

Gemini reads every transcript and writes a single script: a list of segments, each one
a clip (time range) of a source video plus the new narration spoken over it. Each
segment gets a slot on the timeline long enough for its narration; the clips are cut,
fitted into one frame size and joined, TTS For Free voices the narration at the slot
times, and the long pauses left after each sentence are cut out of picture and sound.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from .gemini_client import GeminiJsonClient
from .media_utils import escape_concat_path
from .models import Cue
from .silence_trim import fit_filter
from .video_metadata import LANGUAGE_AUTO
from .voiceover import _run


# Rough TTS speaking rate at speed 1.0 (Vietnamese and English are both close to this).
CHARS_PER_SECOND = 13.0
# Extra room so the voice never has to be squeezed; leftover silence is cut afterwards.
SLOT_MARGIN = 1.1
SLOT_PADDING = 0.4
MIN_CLIP_SECONDS = 1.0
MAX_TRANSCRIPT_CHARS = 400_000
FPS = 30.0

FRAME_LANDSCAPE = "landscape"
FRAME_PORTRAIT = "portrait"
FRAMES = {
    FRAME_LANDSCAPE: ("Ngang 16:9 (1920x1080) - YouTube video dài", (1920, 1080)),
    FRAME_PORTRAIT: ("Dọc 9:16 (1080x1920)", (1080, 1920)),
}
FIT_BLUR = "blur"
FIT_CROP = "crop"
FITS = {
    FIT_BLUR: "Giữ đủ hình, nền mờ",
    FIT_CROP: "Phóng to lấp đầy, cắt bớt",
}
ORDER_AUTO = "Gemini tự sắp xếp theo mạch nội dung"
ORDER_LIST = "Theo thứ tự trong danh sách"
ORDERS = (ORDER_AUTO, ORDER_LIST)

_SENTENCE_END = re.compile(r"(?<=[.!?…。！？])\s+")


@dataclass
class SourceVideo:
    key: str
    path: Path
    duration: float
    has_audio: bool
    cues: list[Cue]


@dataclass
class Segment:
    video: str
    start: float
    end: float
    narration: str = ""
    keep_original: bool = False

    @property
    def clip_length(self) -> float:
        return self.end - self.start


@dataclass
class LongScript:
    title: str
    segments: list[Segment] = field(default_factory=list)

    def to_dict(self, sources: Sequence[SourceVideo]) -> dict[str, Any]:
        names = {source.key: source.path.name for source in sources}
        return {
            "title": self.title,
            "segments": [
                {
                    "video": seg.video,
                    "file": names.get(seg.video, ""),
                    "start": round(seg.start, 2),
                    "end": round(seg.end, 2),
                    "keep_original": seg.keep_original,
                    "narration": seg.narration,
                }
                for seg in self.segments
            ],
        }

    def narration_text(self) -> str:
        return "\n".join(seg.narration for seg in self.segments if seg.narration)


@dataclass(frozen=True)
class Slot:
    """Where one segment sits on the output timeline and which source part fills it."""

    index: int
    segment: Segment
    source: SourceVideo
    start: float
    length: float
    src_start: float
    src_length: float

    @property
    def end(self) -> float:
        return self.start + self.length

    @property
    def freeze(self) -> float:
        return max(0.0, self.length - self.src_length)


@dataclass(frozen=True)
class RenderOptions:
    width: int
    height: int
    crop: bool = False
    # Original sound level under the narration; keep_original segments always play at 100%.
    narration_bed_volume: float = 0.0
    fps: float = FPS


# ---------- script ----------
def estimate_speech(text: str) -> float:
    return len(" ".join(text.split())) / CHARS_PER_SECOND


def parse_seconds(value: Any) -> float | None:
    """Accept 12.5, "12.5", "01:12.5" or "00:01:12,500"."""
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value or "").strip().replace(",", ".")
    if not text:
        return None
    try:
        parts = [float(part) for part in text.split(":")]
    except ValueError:
        return None
    seconds = 0.0
    for part in parts:
        seconds = seconds * 60 + part
    return seconds


def source_block(source: SourceVideo) -> str:
    lines = [f'=== {source.key} | "{source.path.name}" | {source.duration:.1f}s ===']
    lines += [f"[{cue.start:.1f}-{cue.end:.1f}] {cue.text}" for cue in source.cues]
    return "\n".join(lines)


def build_script_prompt(
    sources: Sequence[SourceVideo],
    language: str,
    target_minutes: float,
    order: str,
    extra: str,
) -> str:
    material = "\n\n".join(source_block(source) for source in sources)[:MAX_TRANSCRIPT_CHARS]
    total = sum(source.duration for source in sources)
    if language == LANGUAGE_AUTO:
        language_rule = "Write the narration in the same language as the transcripts."
    else:
        language_rule = f"Write the narration in {language}."
    order_rule = (
        "Follow the order in which the sources are listed below (you may pick any range inside each video)."
        if order == ORDER_LIST
        else "Arrange the material in the order that makes the strongest, most logical story."
    )
    extra_block = (
        f"\nEXTRA INSTRUCTIONS FROM THE CHANNEL OWNER (follow them):\n{extra.strip()}\n"
        if extra.strip()
        else ""
    )
    return f"""
You are a senior YouTube scriptwriter and video editor. Below are the transcripts of
{len(sources)} short videos (total {total:.0f}s of footage). Turn them into ONE long-form,
narrated video of about {target_minutes:g} minutes that is far more engaging and complete
than the separate shorts.

HOW THE VIDEO IS BUILT
- The video is a sequence of segments. Each segment shows one clip of ONE source video
  (video key + start/end in seconds, taken from the transcript timestamps) while a new
  narrator reads the segment's "narration" over it.
- Narration speed is about {CHARS_PER_SECOND:g} characters per second. The narration of a segment
  should roughly fill its clip: clip length ≈ len(narration) / {CHARS_PER_SECOND:g}. If you need to
  say more, choose a longer range or split it into several segments.
- Clips: 3-25 seconds each, inside the video's duration, matching what the narration talks
  about (show the action/moment being described). Prefer different ranges over repeating one.
- "keep_original": true plays the clip with its ORIGINAL sound and no narration (narration
  must be ""). Use it rarely (at most ~10% of the runtime) for a moment worth hearing as-is:
  a punchline, a reaction, a key quote, a demo sound. Keep those clips under 10 seconds.

SCRIPT RULES
- {language_rule}
- Structure: a strong hook in the first 10 seconds, a short intro of what the viewer will
  get, clear sections with smooth spoken transitions, a recap and a call to action at the end.
- Rewrite in your own words as a narrator: explain, connect and add context between the
  shorts. Do not read the transcripts verbatim. Use only facts present in the transcripts.
- Natural spoken sentences, no stage directions, no emoji, no markdown, no "[music]" notes.
- {order_rule}
- Use every source video at least once if it is relevant. Aim for a total runtime (sum of
  end - start) close to {target_minutes * 60:.0f}s; if the material is too thin, make it as long
  as the material honestly allows instead of padding.
- title: a strong long-form video title in the narration language, max 70 characters.
{extra_block}
Return JSON only:
{{"title":"...","segments":[{{"video":"V1","start":12.3,"end":20.5,"keep_original":false,"narration":"..."}}]}}

SOURCE TRANSCRIPTS (timestamps in seconds):
{material}
""".strip()


def parse_script(payload: Any, sources: Sequence[SourceVideo]) -> LongScript:
    """Validate a script from Gemini or from the editor: map videos, clamp time ranges."""
    if isinstance(payload, list):
        payload = {"title": "", "segments": payload}
    if not isinstance(payload, dict):
        raise RuntimeError("Kịch bản phải là JSON object có 'segments'.")
    by_key = {source.key.upper(): source for source in sources}
    by_name = {source.path.name.lower(): source for source in sources}
    segments: list[Segment] = []
    raw_segments = payload.get("segments")
    if not isinstance(raw_segments, list):
        raise RuntimeError("Kịch bản thiếu danh sách 'segments'.")
    for raw in raw_segments:
        if not isinstance(raw, dict):
            continue
        # The file name wins: keys shift when the video list is reordered.
        source = by_name.get(str(raw.get("file", "")).strip().lower()) or by_key.get(
            str(raw.get("video", "")).strip().upper()
        )
        start = parse_seconds(raw.get("start"))
        end = parse_seconds(raw.get("end"))
        if source is None or start is None or end is None:
            continue
        start = min(max(0.0, start), max(0.0, source.duration - MIN_CLIP_SECONDS))
        end = min(max(end, start + MIN_CLIP_SECONDS), source.duration)
        if end - start < 0.2:
            continue
        narration = " ".join(str(raw.get("narration", "")).split())
        keep_original = bool(raw.get("keep_original")) or not narration
        segments.append(
            Segment(source.key, start, end, "" if keep_original else narration, keep_original)
        )
    if not any(seg.narration for seg in segments):
        raise RuntimeError("Kịch bản không có đoạn lời dẫn hợp lệ nào.")
    return LongScript(" ".join(str(payload.get("title", "")).split()), segments)


def generate_script(
    client: GeminiJsonClient,
    sources: Sequence[SourceVideo],
    language: str,
    target_minutes: float,
    order: str,
    extra: str,
    label: str = "long video script",
) -> LongScript:
    if not sources:
        raise RuntimeError("Chưa có video nguồn.")
    prompt = build_script_prompt(sources, language, target_minutes, order, extra)
    payload = client.generate_json(prompt, label, max_output_tokens=60000)
    return parse_script(payload, sources)


# ---------- grouping a pile of shorts into several long videos ----------
GROUP_PREVIEW_CHARS = 1500
LEFTOVER_GROUP_NAME = "Khác"


@dataclass
class VideoGroup:
    name: str
    topic: str
    keys: list[str]


def build_group_prompt(
    sources: Sequence[SourceVideo],
    target_minutes: float,
    group_count: int,
    language: str,
    extra: str,
) -> str:
    previews = []
    for source in sources:
        text = " ".join(cue.text for cue in source.cues)
        if len(text) > GROUP_PREVIEW_CHARS:
            text = text[:GROUP_PREVIEW_CHARS] + "..."
        previews.append(f'=== {source.key} | "{source.path.name}" | {source.duration:.0f}s ===\n{text}')
    target = target_minutes * 60
    count_rule = (
        f"Make exactly {group_count} groups."
        if group_count > 0
        else "Choose the number of groups yourself from the topics and the amount of footage."
    )
    name_language = (
        "the same language as the transcripts" if language == LANGUAGE_AUTO else language
    )
    extra_block = (
        f"\nEXTRA INSTRUCTIONS FROM THE CHANNEL OWNER (follow them):\n{extra.strip()}\n"
        if extra.strip()
        else ""
    )
    return f"""
You organize a YouTube channel's library of {len(sources)} short videos into long-form videos.
Each group you make becomes ONE long video (about {target_minutes:g} minutes) that a narrator
tells as one coherent story, using clips from the shorts in the group.

RULES
- Every video key must appear in exactly one group.
- Videos in a group must share a clear topic, theme or storyline so one narration can connect
  them naturally. Never put unrelated topics together just to fill time.
- Size: the footage in a group should ideally total about {target * 0.6:.0f}-{target * 1.5:.0f}s.
  A coherent topic matters more than the exact size. Put stray videos into the closest group,
  or into one "mixed highlights / tips" style group if they fit nowhere.
- {count_rule}
- name: a short, specific title for the long video in {name_language}.
- topic: one sentence saying what that long video is about and its angle.
- List the videos of each group in the best viewing order.
{extra_block}
Return JSON only:
{{"groups":[{{"name":"...","topic":"...","videos":["V1","V4"]}}]}}

VIDEOS (key | file | duration, then the start of the transcript):
{chr(10).join(previews)}
""".strip()


def parse_groups(payload: Any, sources: Sequence[SourceVideo]) -> list[VideoGroup]:
    """Keep known keys, each video in one group only; leftovers go into a last group."""
    if isinstance(payload, dict):
        payload = payload.get("groups")
    if not isinstance(payload, list):
        raise RuntimeError("Gemini không trả về danh sách nhóm.")
    known = {source.key.upper(): source.key for source in sources}
    used: set[str] = set()
    groups: list[VideoGroup] = []
    for raw in payload:
        if not isinstance(raw, dict):
            continue
        keys = []
        for value in raw.get("videos") or []:
            key = known.get(str(value).strip().upper())
            if key and key not in used:
                used.add(key)
                keys.append(key)
        if keys:
            name = " ".join(str(raw.get("name", "")).split()) or f"Nhóm {len(groups) + 1}"
            groups.append(VideoGroup(name, " ".join(str(raw.get("topic", "")).split()), keys))
    leftovers = [source.key for source in sources if source.key not in used]
    if leftovers:
        groups.append(VideoGroup(LEFTOVER_GROUP_NAME, "", leftovers))
    return groups


def group_videos(
    client: GeminiJsonClient,
    sources: Sequence[SourceVideo],
    target_minutes: float,
    group_count: int,
    language: str,
    extra: str,
) -> list[VideoGroup]:
    if len(sources) < 2:
        return [VideoGroup(sources[0].path.stem if sources else "", "", [s.key for s in sources])]
    prompt = build_group_prompt(sources, target_minutes, group_count, language, extra)
    payload = client.generate_json(prompt, "group videos", max_output_tokens=16384)
    return parse_groups(payload, sources)


# ---------- timeline ----------
def build_timeline(
    script: LongScript, sources: Sequence[SourceVideo], fps: float = FPS
) -> list[Slot]:
    by_key = {source.key: source for source in sources}
    slots: list[Slot] = []
    cursor = 0.0
    for index, seg in enumerate(script.segments):
        source = by_key[seg.video]
        length = seg.clip_length
        if not seg.keep_original:
            length = max(length, estimate_speech(seg.narration) * SLOT_MARGIN + SLOT_PADDING)
        # Whole frames, so picture and sound of every part are exactly the same length.
        length = max(1, round(length * fps)) / fps
        # A longer slot shows more of the same video; near its end, start earlier instead.
        src_start = seg.start
        if src_start + length > source.duration:
            src_start = max(0.0, source.duration - length)
        src_length = min(length, source.duration - src_start)
        slots.append(Slot(index, seg, source, cursor, length, src_start, src_length))
        cursor += length
    return slots


def split_sentences(text: str) -> list[str]:
    return [part.strip() for part in _SENTENCE_END.split(text) if part.strip()]


def narration_cues(slots: Sequence[Slot]) -> list[Cue]:
    """One cue per sentence; the slot time is shared out by sentence length."""
    cues: list[Cue] = []
    for slot in slots:
        if slot.segment.keep_original:
            continue
        sentences = split_sentences(slot.segment.narration) or [slot.segment.narration]
        total_chars = sum(len(sentence) for sentence in sentences)
        cursor = slot.start
        for sentence in sentences:
            share = slot.length * len(sentence) / total_chars
            cues.append(Cue(len(cues) + 1, cursor, cursor + share, sentence))
            cursor += share
    return cues


def protected_ranges(slots: Sequence[Slot]) -> list[tuple[float, float]]:
    """Original-sound segments have no narration but must not be cut as silence."""
    return [(slot.start, slot.end) for slot in slots if slot.segment.keep_original]


def remap_time(value: float, keeps: Sequence[tuple[float, float]]) -> float:
    """Position of `value` after the cut ranges between `keeps` were removed."""
    elapsed = 0.0
    for start, end in keeps:
        if value < start:
            return elapsed
        if value <= end:
            return elapsed + value - start
        elapsed += end - start
    return elapsed


def remap_cues(cues: Sequence[Cue], keeps: Sequence[tuple[float, float]]) -> list[Cue]:
    result: list[Cue] = []
    for cue in cues:
        start, end = remap_time(cue.start, keeps), remap_time(cue.end, keeps)
        if end - start >= 0.05:
            result.append(Cue(len(result) + 1, start, end, cue.text))
    return result


# ---------- rendering ----------
# Bump when the part encoding changes, so parts cut by an older version are redone.
PART_VERSION = 2
# Every part gets the same colour tags: sources tagged differently (e.g. bt470bg vs untagged)
# would otherwise change the stream parameters mid-file after joining, and ffmpeg then
# rebuilds the filter graph and scrambles the timestamps of the final cut.
COLOR_FILTER = (
    "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p,"
    "setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709"
)
COLOR_ARGS = ["-color_range", "tv", "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709"]


def part_key(slot: Slot, options: RenderOptions) -> str:
    seg = slot.segment
    raw = json.dumps(
        [
            PART_VERSION,
            str(slot.source.path),
            round(slot.src_start, 3),
            round(slot.src_length, 3),
            round(slot.length, 3),
            seg.keep_original,
            options.width,
            options.height,
            options.crop,
            round(options.narration_bed_volume, 3),
            options.fps,
        ]
    )
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def build_part_command(slot: Slot, options: RenderOptions, output: Path) -> list[str]:
    fps = options.fps
    inputs = ["-ss", f"{slot.src_start:.3f}", "-t", f"{slot.src_length:.3f}", "-i", str(slot.source.path)]
    if slot.source.has_audio:
        audio_source = "[0:a]"
    else:
        inputs += ["-f", "lavfi", "-t", f"{slot.length:.3f}", "-i", "anullsrc=r=48000:cl=stereo"]
        audio_source = "[1:a]"
    volume = 1.0 if slot.segment.keep_original else options.narration_bed_volume
    graph = fit_filter(
        f"[0:v]fps={fps:.6f},setpts=PTS-STARTPTS,", "[fit]", options.width, options.height, crop=options.crop
    )
    # The source shorter than the narration: hold its last frame.
    hold = f"tpad=stop_mode=clone:stop_duration={slot.freeze:.3f}," if slot.freeze > 0 else ""
    graph += f";[fit]{hold}{COLOR_FILTER}[v]"
    graph += (
        f";{audio_source}aresample=48000,aformat=sample_rates=48000:channel_layouts=stereo,"
        f"volume={max(0.0, volume):.3f},apad=whole_dur={slot.length:.6f}[a]"
    )
    return [
        "ffmpeg", "-y", "-hide_banner", *inputs,
        "-filter_complex", graph,
        "-map", "[v]", "-map", "[a]",
        "-t", f"{slot.length:.6f}",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
        *COLOR_ARGS,
        "-r", f"{fps:g}",
        # PCM keeps exact sample counts, so joined parts never drift out of sync.
        "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2",
        str(output),
    ]


def render_part(
    slot: Slot, options: RenderOptions, work_dir: Path, cancel_event: threading.Event | None
) -> Path:
    output = work_dir / f"part_{slot.index:03d}_{part_key(slot, options)}.mkv"
    if output.is_file() and output.stat().st_size > 0:
        return output
    partial = output.with_name(output.stem + ".part.mkv")
    try:
        result = _run(build_part_command(slot, options, partial), cancel_event)
        if result.returncode != 0 or not partial.is_file() or partial.stat().st_size == 0:
            tail = (result.stderr or "").strip().splitlines()[-1:] or ["unknown error"]
            raise RuntimeError(
                f"ffmpeg không cắt được đoạn {slot.index + 1} ({slot.source.path.name}): {tail[0]}"
            )
        partial.replace(output)
    finally:
        partial.unlink(missing_ok=True)
    return output


def concat_parts(parts: Sequence[Path], output: Path, cancel_event: threading.Event | None) -> Path:
    listing = output.with_suffix(".txt")
    listing.write_text(
        "".join(f"file '{escape_concat_path(part)}'\n" for part in parts), encoding="utf-8"
    )
    partial = output.with_name(output.stem + ".part" + output.suffix)
    try:
        command = [
            "ffmpeg", "-y", "-hide_banner", "-f", "concat", "-safe", "0",
            "-i", str(listing), "-c", "copy", str(partial),
        ]
        result = _run(command, cancel_event)
        if result.returncode != 0 or not partial.is_file() or partial.stat().st_size == 0:
            tail = (result.stderr or "").strip().splitlines()[-1:] or ["unknown error"]
            raise RuntimeError(f"ffmpeg không nối được các đoạn: {tail[0]}")
        partial.replace(output)
    finally:
        partial.unlink(missing_ok=True)
        listing.unlink(missing_ok=True)
    return output


def clean_stale_parts(work_dir: Path, slots: Sequence[Slot], options: RenderOptions) -> None:
    wanted = {f"part_{slot.index:03d}_{part_key(slot, options)}.mkv" for slot in slots}
    for path in work_dir.glob("part_*.mkv"):
        if path.name not in wanted:
            path.unlink(missing_ok=True)
