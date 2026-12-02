"""Title / description / thumbnail for a video kept in files next to it.

Looked up in this order (the first one found wins):
1. `<stem>_meta.json` written by the Gemini metadata step.
2. A metadata list in the video's folder or up to 3 folders above:
   - CSV (`metadata.csv`, or any `*.csv` with `video` + `title` columns). Columns: lang, video
     (path relative to the CSV, or file name), thumbnail, title, description, tags (comma
     separated). Extra columns are ignored.
   - JSON (`upload-manifest.json`, `videos_metadata.json`... any `*.json` holding a list of
     videos, or `{"videos": [...]}`). Each video: `video_file`/`video`/`file`, title and
     description either at the top or inside a YouTube `snippet`, `thumbnail_file`/`thumbnail`,
     `tags`, `language`/`caption_language`/`snippet.defaultLanguage`, `x_text`.
3. `<stem>.txt` with `TITLE:` and `DESCRIPTION:` sections.
"""

from __future__ import annotations

import csv
import json
import re
import threading
from pathlib import Path
from typing import Any

PARENT_LEVELS = 3
# Bigger JSON files are not metadata lists (and would slow down every folder scan).
MAX_JSON_BYTES = 5 * 1024 * 1024
VIDEO_KEYS = ("video_file", "video", "file", "filename", "path", "video_path")
TITLE_KEYS = ("title", "youtube_title")
DESC_KEYS = ("description", "desc", "youtube_description")
THUMB_KEYS = ("thumbnail_file", "thumbnail", "thumb", "image")
TAG_KEYS = ("tags", "keywords")
LANG_KEYS = ("lang", "language", "defaultlanguage", "defaultaudiolanguage", "caption_language")
X_KEYS = ("x_text", "x", "tweet")

_cache: dict[Path, tuple[float, list[dict[str, Any]]]] = {}
_lock = threading.Lock()


def _pick(row: dict[str, Any], names: tuple[str, ...]) -> Any:
    for name in names:
        value = row.get(name)
        if isinstance(value, str):
            if value.strip():
                return value.strip()
        elif value:
            return value
    return ""


def _record(raw: dict[str, Any], base: Path) -> dict[str, Any] | None:
    """One video of a CSV row / JSON object, paths resolved against `base`."""
    row = {str(k).strip().lower(): v for k, v in raw.items() if k}
    snippet = row.get("snippet")
    if isinstance(snippet, dict):
        # YouTube API shape: title/description/tags inside "snippet"; the top level wins.
        row = {**{str(k).lower(): v for k, v in snippet.items()}, **{k: v for k, v in row.items() if v}}
    video = _pick(row, VIDEO_KEYS)
    title = _pick(row, TITLE_KEYS)
    if not isinstance(video, str) or not video or not isinstance(title, str) or not title:
        return None
    tags = _pick(row, TAG_KEYS)
    if isinstance(tags, str):
        tags = tags.split(",")
    thumb = _pick(row, THUMB_KEYS)
    description = _pick(row, DESC_KEYS)
    x_text = _pick(row, X_KEYS)
    language = _pick(row, LANG_KEYS)
    return {
        "video": (base / video).resolve(),
        "name": Path(video.replace("\\", "/")).name.lower(),
        "title": title,
        "description": description.replace("\r\n", "\n") if isinstance(description, str) else "",
        "thumbnail_raw": thumb if isinstance(thumb, str) else "",
        "base": base,
        "tags": [str(t).strip() for t in tags if str(t).strip()] if isinstance(tags, list) else [],
        "language": language.lower() if isinstance(language, str) else "",
        "x_text": x_text if isinstance(x_text, str) else "",
    }


def _parse_csv(path: Path) -> list[dict[str, Any]]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return [r for r in (_record(raw, path.parent) for raw in csv.DictReader(handle)) if r]


def _parse_json(path: Path) -> list[dict[str, Any]]:
    if path.stat().st_size > MAX_JSON_BYTES:
        return []
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if isinstance(data, dict):
        data = data.get("videos") or data.get("items") or []
    if not isinstance(data, list):
        return []
    return [r for r in (_record(raw, path.parent) for raw in data if isinstance(raw, dict)) if r]


def read_list(path: Path) -> list[dict[str, Any]]:
    """Videos listed in a metadata CSV / JSON file ([] when it is not one). Cached by mtime."""
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return []
    with _lock:
        cached = _cache.get(path)
        if cached and cached[0] == mtime:
            return cached[1]
    try:
        records = _parse_csv(path) if path.suffix.lower() == ".csv" else _parse_json(path)
    except (OSError, UnicodeDecodeError, ValueError, csv.Error):
        records = []
    with _lock:
        _cache[path] = (mtime, records)
    return records


def _list_files(folder: Path) -> list[Path]:
    preferred = [folder / name for name in ("metadata.csv", "upload-manifest.json") if (folder / name).is_file()]
    others = sorted(
        p for p in [*folder.glob("*.csv"), *folder.glob("*.json")]
        if p not in preferred
        # Library catalog, tool settings and per-video *_meta.json are never video lists.
        and not p.name.startswith("_")
        and not p.name.lower().endswith("_meta.json")
    )
    return preferred + others


def _thumbnail(record: dict[str, Any], video: Path) -> Path | None:
    raw = record.get("thumbnail_raw") or ""
    if not raw:
        return None
    # Relative to the list file, else (bulk JSON format) a name next to the video.
    for candidate in (record["base"] / raw, video.parent / raw, video.parent / Path(raw).name):
        if candidate.is_file():
            return candidate.resolve()
    return None


def find_record(video: Path, extra: Path | None = None) -> dict[str, Any] | None:
    video = video.resolve()
    folders = [video.parent, *list(video.parents)[1:PARENT_LEVELS + 1]]
    files = ([extra] if extra else []) + [f for folder in folders for f in _list_files(folder)]
    for list_file in files:
        records = read_list(list_file)
        for record in records:
            if record["video"] == video:
                return record
        # Path in the list does not match (files moved): accept the name only if it is unique.
        by_name = [r for r in records if r["name"] == video.name.lower()]
        if len(by_name) == 1:
            return by_name[0]
    return None


def read_txt(path: Path) -> dict[str, Any] | None:
    """`TITLE:` / `DESCRIPTION:` sections (each header on its own line, text below)."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return None
    parts = re.split(r"(?im)^\s*(TITLE|DESCRIPTION|TAGS)\s*:\s*$", text)
    fields: dict[str, str] = {}
    for key, body in zip(parts[1::2], parts[2::2]):
        fields[key.lower()] = body.strip()
    if not fields.get("title"):
        return None
    tags = [t.strip() for t in fields.get("tags", "").split(",") if t.strip()]
    return {"title": fields["title"].splitlines()[0].strip(),
            "description": fields.get("description", ""), "tags": tags}


# Added to the file name by the tools that make a new video from an old one: background music
# (_music), silence trimmer (_trimmed, _trimmed_9x16), SRT voice-over (_voiced, _voiced_9x16)...
DERIVED_SUFFIXES = {
    "music", "trimmed", "voiced", "voice", "9x16", "vertical", "dub", "dubbed", "final", "edited", "fixed",
}
IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png")


def base_stems(stem: str) -> list[str]:
    """`stem`, then the same name with tool suffixes taken off one by one:
    '01-compare-1_trimmed_9x16_music' → [..., '01-compare-1_trimmed_9x16', '01-compare-1_trimmed', '01-compare-1']."""
    stems = [stem]
    current = stem
    while "_" in current:
        head, _, tail = current.rpartition("_")
        if not head or tail.lower() not in DERIVED_SUFFIXES:
            break
        current = head
        stems.append(current)
    return stems


def find_thumbnail(video: Path) -> Path | None:
    """Image next to the video named like it (or like the video it was made from)."""
    for stem in base_stems(video.stem):
        for suffix in IMAGE_SUFFIXES:
            for name in (stem + suffix, stem + "_thumbnail" + suffix, stem + "_thumb" + suffix):
                candidate = video.with_name(name)
                if candidate.is_file():
                    return candidate
    return None


def lookup(video: Path, extra: Path | None = None) -> dict[str, Any] | None:
    """Metadata for `video` from the sidecar files, or None. Keys: title, description, tags,
    thumbnail_prompt, and when known thumbnail (Path), language, x_text.

    A video made by another tool (`<name>_music.mp4`, `<name>_trimmed_9x16.mp4`...) without
    metadata of its own gets the metadata of `<name>.mp4`."""
    for stem in base_stems(video.stem):
        result = _lookup_one(video.with_name(stem + video.suffix), extra)
        if result:
            if not isinstance(result.get("thumbnail"), Path):
                result = {**result, "thumbnail": find_thumbnail(video)}
            return result
    return None


def _lookup_one(video: Path, extra: Path | None) -> dict[str, Any] | None:
    meta = video.with_name(video.stem + "_meta.json")
    if meta.is_file():
        try:
            data = json.loads(meta.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict) and str(data.get("title", "")).strip():
            return data
    record = find_record(video, extra)
    if record:
        result = {k: v for k, v in record.items() if k not in ("thumbnail_raw", "base", "video", "name")}
        result["thumbnail"] = _thumbnail(record, video)
        return result
    txt = video.with_suffix(".txt")
    if txt.is_file():
        return read_txt(txt)
    return None
