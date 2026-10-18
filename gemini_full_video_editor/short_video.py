"""Long video -> several rewritten shorts.

Gemini first proposes short ideas from the long video's transcript (an angle/hook plus
the time ranges it is built from); then each idea gets its own script with a new
narration. Rendering (TTS, cutting clips, 9:16 frame, silence trimming) is the same
pipeline as the long video tool: a short is just a short script.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Sequence

from .gemini_client import GeminiJsonClient
from .long_video import (
    CHARS_PER_SECOND,
    MAX_TRANSCRIPT_CHARS,
    LongScript,
    SourceVideo,
    parse_script,
    parse_seconds,
    source_block,
)
from .video_metadata import LANGUAGE_AUTO


# Transcript kept around each chosen range, so the script writer has the context.
FOCUS_MARGIN = 5.0
MIN_FOCUS_SECONDS = 3.0

Focus = tuple[str, float, float]  # (video key, start, end)


@dataclass
class ShortIdea:
    name: str
    topic: str
    focus: list[Focus]


def format_focus(focus: Sequence[Focus]) -> str:
    return "; ".join(f"{key} {start:g}-{end:g}" for key, start, end in focus)


_FOCUS_ITEM = re.compile(r"^\s*(V\d+)\s+([\d:.,]+)\s*-\s*([\d:.,]+)\s*$", re.IGNORECASE)


def parse_focus(text: str) -> list[Focus]:
    """'V1 12.5-58; V1 2:00-2:30' -> [('V1', 12.5, 58.0), ('V1', 120.0, 150.0)]."""
    focus: list[Focus] = []
    for part in re.split(r"[;\n]", text):
        if not part.strip():
            continue
        match = _FOCUS_ITEM.match(part)
        start = parse_seconds(match.group(2)) if match else None
        end = parse_seconds(match.group(3)) if match else None
        if not match or start is None or end is None or end <= start:
            raise ValueError(f"Không hiểu đoạn nguồn: '{part.strip()}' (ví dụ đúng: V1 12.5-58)")
        focus.append((match.group(1).upper(), start, end))
    return focus


def _language_rule(language: str, what: str) -> str:
    if language == LANGUAGE_AUTO:
        return f"Write {what} in the same language as the transcript."
    return f"Write {what} in {language}."


def _extra_block(extra: str) -> str:
    if not extra.strip():
        return ""
    return f"\nEXTRA INSTRUCTIONS FROM THE CHANNEL OWNER (follow them):\n{extra.strip()}\n"


# ---------- step 1: ideas ----------
def build_ideas_prompt(
    sources: Sequence[SourceVideo],
    count: int,
    target_seconds: float,
    language: str,
    extra: str,
) -> str:
    material = "\n\n".join(source_block(source) for source in sources)[:MAX_TRANSCRIPT_CHARS]
    count_rule = (
        f"Propose exactly {count} shorts (fewer only if the material truly cannot support them)."
        if count > 0
        else "Propose as many strong shorts as the material supports (usually 1 per 1-3 minutes)."
    )
    return f"""
You are a viral short-form video strategist (YouTube Shorts, TikTok, Reels). Below is the
transcript of {len(sources)} long video(s). Find the best ideas for standalone shorts of
about {target_seconds:.0f} seconds. Each short will get a NEW narration written from the
material and will show clips of the chosen ranges.

RULES
- {count_rule}
- Each short is ONE self-contained idea a viewer understands without the long video: a
  tip, a mistake to avoid, a surprising fact, a before/after, a quick how-to, a strong opinion.
- Prefer ideas with a strong hook and a clear payoff. No two shorts on the same point.
- ranges: the parts of the video(s) that contain this idea's information and visuals
  (seconds, from the transcript timestamps). Usually 1-3 ranges, together roughly
  {target_seconds * 0.8:.0f}-{target_seconds * 3:.0f}s of footage, each range at least
  {MIN_FOCUS_SECONDS:g}s.
- name: a short catchy working title. topic: one sentence with the angle and the hook.
- {_language_rule(language, "name and topic")}
{_extra_block(extra)}
Return JSON only:
{{"shorts":[{{"name":"...","topic":"...","ranges":[{{"video":"V1","start":120.0,"end":185.5}}]}}]}}

TRANSCRIPTS (timestamps in seconds):
{material}
""".strip()


def parse_ideas(payload: Any, sources: Sequence[SourceVideo]) -> list[ShortIdea]:
    if isinstance(payload, dict):
        payload = payload.get("shorts")
    if not isinstance(payload, list):
        raise RuntimeError("Gemini không trả về danh sách short.")
    by_key = {source.key.upper(): source for source in sources}
    ideas: list[ShortIdea] = []
    for raw in payload:
        if not isinstance(raw, dict):
            continue
        focus: list[Focus] = []
        for item in raw.get("ranges") or []:
            if not isinstance(item, dict):
                continue
            source = by_key.get(str(item.get("video", "")).strip().upper())
            start, end = parse_seconds(item.get("start")), parse_seconds(item.get("end"))
            if source is None or start is None or end is None:
                continue
            start = max(0.0, min(start, source.duration))
            end = min(source.duration, end)
            if end - start >= MIN_FOCUS_SECONDS:
                focus.append((source.key, round(start, 1), round(end, 1)))
        if focus:
            name = " ".join(str(raw.get("name", "")).split()) or f"Short {len(ideas) + 1}"
            ideas.append(ShortIdea(name, " ".join(str(raw.get("topic", "")).split()), focus))
    if not ideas:
        raise RuntimeError("Gemini không đề xuất được short nào hợp lệ.")
    return ideas


def find_short_ideas(
    client: GeminiJsonClient,
    sources: Sequence[SourceVideo],
    count: int,
    target_seconds: float,
    language: str,
    extra: str,
) -> list[ShortIdea]:
    prompt = build_ideas_prompt(sources, count, target_seconds, language, extra)
    payload = client.generate_json(prompt, "short ideas", max_output_tokens=32768)
    return parse_ideas(payload, sources)


# ---------- step 2: one script per short ----------
def focus_sources(sources: Sequence[SourceVideo], focus: Sequence[Focus]) -> list[SourceVideo]:
    """The videos of a short, with only the transcript around its ranges."""
    result: list[SourceVideo] = []
    for source in sources:
        ranges = [(start, end) for key, start, end in focus if key == source.key]
        if not ranges:
            continue
        cues = [
            cue
            for cue in source.cues
            if any(cue.end > start - FOCUS_MARGIN and cue.start < end + FOCUS_MARGIN for start, end in ranges)
        ]
        result.append(SourceVideo(source.key, source.path, source.duration, source.has_audio, cues))
    return result


def build_short_script_prompt(
    sources: Sequence[SourceVideo],
    focus: Sequence[Focus],
    name: str,
    topic: str,
    language: str,
    target_seconds: float,
    extra: str,
) -> str:
    material = "\n\n".join(source_block(source) for source in sources)[:MAX_TRANSCRIPT_CHARS]
    target_chars = int(target_seconds * CHARS_PER_SECOND)
    return f"""
You are a top short-form scriptwriter (YouTube Shorts / TikTok / Reels). Write ONE vertical
short of about {target_seconds:.0f} seconds from the material below.

SHORT: "{name}"
ANGLE / HOOK: {topic or "find the strongest angle in the material"}
USE ONLY THESE RANGES FOR THE CLIPS: {format_focus(focus)}

HOW THE SHORT IS BUILT
- A sequence of segments. Each segment shows one clip (video key + start/end in seconds,
  inside the ranges above) while a new narrator reads its "narration" over it.
- Narration speed is about {CHARS_PER_SECOND:g} characters per second; a segment's narration should
  roughly fill its clip (clip length ≈ len(narration) / {CHARS_PER_SECOND:g}). Total narration about
  {target_chars} characters.
- Clips: 2-8 seconds each so the picture changes often; show what the words talk about.
- "keep_original": true plays a clip with its ORIGINAL sound and no narration (narration "").
  Use at most once, under 5 seconds, only for a moment that hits harder as-is.

SCRIPT RULES
- {_language_rule(language, "the narration")}
- The first sentence is the hook (under 2 seconds): a bold claim, a question, a surprising
  result or a "stop doing X". No greetings, no "in this video", no channel intro.
- Then deliver the payoff fast: short punchy sentences, one idea per sentence, concrete
  details, numbers and names from the material. Cut anything that does not serve the hook.
- End with a quick payoff/twist and a short call to action (follow / comment), max one sentence.
- Rewrite in your own words; do not read the transcript verbatim. Use only facts present
  in the transcript. Natural spoken sentences, no emoji, no markdown, no stage directions.
- title: a catchy short title in the narration language, max 60 characters.
{_extra_block(extra)}
Return JSON only:
{{"title":"...","segments":[{{"video":"V1","start":120.0,"end":125.5,"keep_original":false,"narration":"..."}}]}}

TRANSCRIPT AROUND THE RANGES (timestamps in seconds):
{material}
""".strip()


def generate_short_script(
    client: GeminiJsonClient,
    sources: Sequence[SourceVideo],
    focus: Sequence[Focus],
    name: str,
    topic: str,
    language: str,
    target_seconds: float,
    extra: str,
) -> LongScript:
    focused = focus_sources(sources, focus)
    if not focused or not any(source.cues for source in focused):
        raise RuntimeError("Các đoạn nguồn của short không có lời thoại nào trong SRT.")
    prompt = build_short_script_prompt(focused, focus, name, topic, language, target_seconds, extra)
    payload = client.generate_json(prompt, f"short script {name}", max_output_tokens=16384)
    return parse_script(payload, focused)
