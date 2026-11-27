"""Title / description / thumbnail for a video kept in files next to it.

Looked up in this order (the first one found wins):
1. `<stem>_meta.json` written by the Gemini metadata step.
2. A metadata CSV (`metadata.csv`, or any `*.csv` with `video` + `title` columns) in the
   video's folder or up to 3 folders above. Columns: lang, video (path relative to the CSV, or
   file name), thumbnail, title, description, tags (comma separated). Extra columns are ignored.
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
VIDEO_COLUMNS = ("video", "file", "filename", "video_file", "path")
TITLE_COLUMNS = ("title", "youtube_title")
DESC_COLUMNS = ("description", "desc", "youtube_description")
THUMB_COLUMNS = ("thumbnail", "thumb", "image")
TAG_COLUMNS = ("tags", "keywords")
LANG_COLUMNS = ("lang", "language")
X_COLUMNS = ("x_text", "x", "tweet")

_cache: dict[Path, tuple[float, list[dict[str, Any]]]] = {}
_lock = threading.Lock()


def _pick(row: dict[str, str], names: tuple[str, ...]) -> str:
    for name in names:
        value = row.get(name)
        if value and value.strip():
            return value.strip()
    return ""


def read_csv(path: Path) -> list[dict[str, Any]]:
    """Rows of a metadata CSV as records; `video`/`thumbnail` resolved against the CSV folder."""
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return []
    with _lock:
        cached = _cache.get(path)
        if cached and cached[0] == mtime:
            return cached[1]
    records: list[dict[str, Any]] = []
    try:
        with path.open(encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            for raw in reader:
                row = {str(k).strip().lower(): (v or "") for k, v in raw.items() if k}
                video = _pick(row, VIDEO_COLUMNS)
                title = _pick(row, TITLE_COLUMNS)
                if not video or not title:
                    continue
                thumb = _pick(row, THUMB_COLUMNS)
                tags = [t.strip() for t in _pick(row, TAG_COLUMNS).split(",") if t.strip()]
                records.append({
                    "video": (path.parent / video).resolve(),
                    "name": Path(video.replace("\\", "/")).name.lower(),
                    "title": title,
                    "description": _pick(row, DESC_COLUMNS).replace("\r\n", "\n"),
                    "thumbnail": (path.parent / thumb).resolve() if thumb else None,
                    "tags": tags,
                    "language": _pick(row, LANG_COLUMNS),
                    "x_text": _pick(row, X_COLUMNS),
                })
    except (OSError, UnicodeDecodeError, csv.Error):
        records = []
    with _lock:
        _cache[path] = (mtime, records)
    return records


def _csv_files(folder: Path) -> list[Path]:
    preferred = folder / "metadata.csv"
    others = sorted(p for p in folder.glob("*.csv") if p.name.lower() != "metadata.csv")
    return ([preferred] if preferred.is_file() else []) + others


def find_csv_record(video: Path, extra_csv: Path | None = None) -> dict[str, Any] | None:
    video = video.resolve()
    folders = [video.parent, *list(video.parents)[1:PARENT_LEVELS + 1]]
    files = ([extra_csv] if extra_csv else []) + [f for folder in folders for f in _csv_files(folder)]
    for csv_file in files:
        records = read_csv(csv_file)
        for record in records:
            if record["video"] == video:
                return record
        # Path in the CSV does not match (files moved): accept the name only if it is unique.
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


def lookup(video: Path, extra_csv: Path | None = None) -> dict[str, Any] | None:
    """Metadata for `video` from the sidecar files, or None. Keys: title, description, tags,
    thumbnail_prompt, and when known thumbnail (Path), language, x_text."""
    meta = video.with_name(video.stem + "_meta.json")
    if meta.is_file():
        try:
            data = json.loads(meta.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict) and str(data.get("title", "")).strip():
            return data
    record = find_csv_record(video, extra_csv)
    if record:
        result = dict(record)
        if result.get("thumbnail") and not Path(result["thumbnail"]).is_file():
            result["thumbnail"] = None
        return result
    txt = video.with_suffix(".txt")
    if txt.is_file():
        return read_txt(txt)
    return None
