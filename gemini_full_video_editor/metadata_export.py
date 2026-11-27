"""Bulk title/description export for pasting into another uploader (e.g. the scheduler admin).

Two equivalent formats, described in BULK_METADATA_FORMAT.md:
- JSON: {"version": 1, "videos": [{"file", "title", "description", "tags", "x_text", "language", "thumbnail"}]}
- Text: one block per video, starting with "=== VIDEO n ===", then "Key: value" lines;
  X and Description may span several lines and Description is always the last field.
Videos are matched by file name ("file"); the order is the upload order.
"""

from __future__ import annotations

import json
import re
from typing import Any, Sequence

FORMAT_VERSION = 1
SEPARATOR = re.compile(r"^=== VIDEO \d+ ===\s*$")
# Single-line keys, then the multi-line ones (Description last).
SINGLE_KEYS = {"File": "file", "Title": "title", "Tags": "tags", "Language": "language", "Thumbnail": "thumbnail"}
MULTI_KEYS = {"X": "x_text", "Description": "description"}
KEY_LINE = re.compile(r"^(File|Title|Tags|Language|Thumbnail|X|Description):[ \t]?(.*)$")


def video_record(
    file: str,
    title: str,
    description: str,
    tags: Sequence[str] = (),
    x_text: str = "",
    language: str = "",
    thumbnail: str = "",
) -> dict[str, Any]:
    return {
        "file": file,
        "title": title.strip(),
        "description": description.strip(),
        "tags": [tag.strip() for tag in tags if tag.strip()],
        "x_text": x_text.strip(),
        "language": language.strip(),
        "thumbnail": thumbnail,
    }


def to_json(records: Sequence[dict[str, Any]]) -> str:
    return json.dumps({"version": FORMAT_VERSION, "videos": list(records)}, ensure_ascii=False, indent=2)


def to_text(records: Sequence[dict[str, Any]]) -> str:
    blocks = []
    for index, record in enumerate(records, start=1):
        lines = [f"=== VIDEO {index} ==="]
        for label, key in SINGLE_KEYS.items():
            value = record.get(key)
            if key == "tags":
                value = ", ".join(value or [])
            if value:
                lines.append(f"{label}: {' '.join(str(value).split())}")
        for label, key in MULTI_KEYS.items():
            value = str(record.get(key) or "").strip()
            if value or key == "description":
                lines.append(f"{label}:")
                lines.append(value)
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) + "\n"


def parse_text(text: str) -> list[dict[str, Any]]:
    """Reverse of to_text (also what an importer should do)."""
    records: list[dict[str, Any]] = []
    record: dict[str, Any] | None = None
    current: str | None = None
    for line in text.replace("\r\n", "\n").split("\n"):
        if SEPARATOR.match(line):
            record = video_record("", "", "")
            records.append(record)
            current = None
            continue
        if record is None:
            continue
        match = KEY_LINE.match(line)
        # Inside Description every line is content: it is the last field of a block.
        if match and current != "description":
            label, value = match.groups()
            if label in SINGLE_KEYS:
                key = SINGLE_KEYS[label]
                record[key] = [t.strip() for t in value.split(",") if t.strip()] if key == "tags" else value.strip()
                current = None
            else:
                current = MULTI_KEYS[label]
                record[current] = value
            continue
        if current:
            record[current] = f"{record[current]}\n{line}" if record[current] else line
    for record in records:
        for key in MULTI_KEYS.values():
            record[key] = str(record[key]).strip()
    return records


def parse(text: str) -> list[dict[str, Any]]:
    """JSON ({"videos": [...]} or a bare list) or the text format."""
    stripped = text.strip()
    if stripped.startswith(("{", "[")):
        data = json.loads(stripped)
        videos = data.get("videos", []) if isinstance(data, dict) else data
        return [
            video_record(
                str(v.get("file", "")),
                str(v.get("title", "")),
                str(v.get("description", "")),
                v.get("tags") if isinstance(v.get("tags"), list) else [],
                str(v.get("x_text", "")),
                str(v.get("language", "")),
                str(v.get("thumbnail", "")),
            )
            for v in videos
            if isinstance(v, dict)
        ]
    return parse_text(text)
