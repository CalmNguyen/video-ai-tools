from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

from .gemini_client import GeminiJsonClient
from .models import Cue


LANGUAGE_AUTO = "Giống ngôn ngữ trong video"
LANGUAGES = (LANGUAGE_AUTO, "Tiếng Việt", "English")
MAX_TRANSCRIPT_CHARS = 200_000


@dataclass
class VideoMetadata:
    title: str
    description: str
    thumbnail_prompt: str
    tags: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "description": self.description,
            "thumbnail_prompt": self.thumbnail_prompt,
            "tags": self.tags,
        }

    def to_text(self) -> str:
        tags = ", ".join(self.tags)
        return (
            f"TITLE:\n{self.title}\n\nDESCRIPTION:\n{self.description}\n\n"
            f"THUMBNAIL PROMPT:\n{self.thumbnail_prompt}\n\nTAGS:\n{tags}\n"
        )


def generate_video_metadata(
    client: GeminiJsonClient,
    video_name: str,
    cues: Sequence[Cue],
    language: str = LANGUAGE_AUTO,
    extra_instructions: str = "",
    *,
    vertical: bool = False,
) -> VideoMetadata:
    """Ask Gemini for a title, description and thumbnail image prompt from the transcript.
    vertical=True: a 9:16 Short (shorter title, #Shorts, Shorts-safe thumbnail layout)."""
    transcript = "\n".join(cue.text for cue in cues)[:MAX_TRANSCRIPT_CHARS]
    if not transcript.strip():
        raise RuntimeError(f"{video_name} has an empty transcript.")
    if language == LANGUAGE_AUTO:
        language_rule = "Write the title and description in the same language as the transcript."
    else:
        language_rule = f"Write the title and description in {language}."
    extra = (
        f"\nEXTRA INSTRUCTIONS FROM THE CHANNEL OWNER:\n{extra_instructions.strip()}\n"
        if extra_instructions.strip()
        else ""
    )
    if vertical:
        title_rule = (
            "title: one punchy hook of at most 60 characters (the feed cuts longer ones), "
            "the most intriguing words first, no clickbait lies, at most one emoji."
        )
        description_rule = (
            "description: short: a one-line hook, 2-3 lines of what the viewer gets, a call to "
            "follow, then 3-5 relevant hashtags including #Shorts. Use only facts present in the transcript."
        )
        frame = "vertical 9:16 (1080x1920) cover of a YouTube Short / TikTok"
        layout = (
            "composition for a vertical cover: the subject large in the middle band (about 20-75% "
            "of the height), filling most of the width; the text in the upper part just below the "
            "top 12% (status bar / search icon area); keep the bottom 25% and the right edge free "
            "of anything important (Shorts title, channel name and like/comment/share buttons sit "
            "there); the key content must still work when the grid crops the centre to 4:5"
        )
        text_words = "2-4 words"
    else:
        title_rule = (
            "title: one strong, curiosity-driven title, at most 70 characters, key keyword near "
            "the start, no clickbait lies, no emoji spam."
        )
        description_rule = (
            "description: a hook in the first two lines, then a short summary of the value of the "
            "video, key points as a bullet list, a call to action, and 3-5 relevant hashtags at the "
            "end. Use only facts present in the transcript."
        )
        frame = "horizontal 16:9 (1920x1080) YouTube thumbnail"
        layout = (
            "composition: close-up or medium shot, subject filling about half of the frame on the "
            "left or right third, the other side kept clean for the text; nothing important in the "
            "bottom-right corner (video length badge)"
        )
        text_words = "2-5 words"
    prompt = f"""
You are a YouTube growth expert. From the transcript of the video "{video_name}",
write publishing metadata that maximizes click-through rate without being
misleading: it must honestly reflect what the video actually covers.

- {language_rule}
- {title_rule}
- {description_rule}
- thumbnail_prompt: act as a senior thumbnail art director. Write ONE flowing
  paragraph of 120-200 words in ENGLISH for an AI image generator that renders
  the finished {frame} in one shot. Image models weigh the first words most, so
  open with the medium and style, then the subject. Describe only things that can
  be SEEN (no abstract ideas: instead of "productivity" show the person, the
  object and the result on screen). Cover, in this order:
  1) style and medium: photorealistic, cinematic still, 3D render or bold
     illustration, whichever fits the content;
  2) the single focal subject: a concrete person/object/scene tied to the most
     surprising or valuable moment of THIS video (never generic stock imagery);
     for software/AI topics show the outcome on a big stylized screen or device,
     without small readable interface text;
  3) a strong, readable emotion and action (shock, curiosity, joy, tension...),
     with an exaggerated but natural facial expression if a person is shown;
  4) {layout};
  5) background: simple, related to the topic, separated from the subject with
     shallow depth of field; one visual cue (arrow, glow, before/after split)
     only if it helps tell the story; never a collage of many small items;
  6) lighting (rim light, soft key light, dramatic contrast) and a palette of
     2-3 bold saturated colors with high contrast between subject and background;
  7) overlay text: exactly one text element of {text_words} in the video's
     language, quoted exactly, with correct spelling and every accent mark, short
     and punchy (complements the title, does not repeat it), described as huge
     bold sans-serif letters with a thick dark outline or drop shadow, in the
     clean area, max 2 lines, and no other text anywhere in the image;
  8) it must stay clear and readable when shrunk to a phone-size preview.
  No logos, brands, watermarks, UI of YouTube/TikTok, or real people's names.
- tags: 8-15 search keywords.
{extra}
Return JSON only:
{{"title":"...","description":"...","thumbnail_prompt":"...","tags":["..."]}}

TRANSCRIPT:
{transcript}
""".strip()
    payload = client.generate_json(prompt, f"metadata {video_name}", max_output_tokens=8192)
    if isinstance(payload, list) and payload and isinstance(payload[0], dict):
        payload = payload[0]
    if not isinstance(payload, dict):
        raise RuntimeError("Gemini metadata is not a JSON object.")
    title = " ".join(str(payload.get("title", "")).split())
    description = str(payload.get("description", "")).strip()
    thumbnail = str(payload.get("thumbnail_prompt", "")).strip()
    if not (title and description and thumbnail):
        raise RuntimeError("Gemini returned incomplete metadata.")
    raw_tags = payload.get("tags")
    tags = (
        [str(tag).strip() for tag in raw_tags if str(tag).strip()]
        if isinstance(raw_tags, list)
        else []
    )
    return VideoMetadata(title, description, thumbnail, tags)
