"""Video library: scan a folder tree of videos and work out, for each one, its language,
long/short, which shorts were made from it, which language versions of the same content
exist, and whether it has an SRT / title / YouTube upload.

What is detected automatically:
- Shorts made by "Video dài → Short" (<short>_work/script.json lists the source files) and
  by "Cắt Short" (shorts_plan.json has source_video), also from the repo's short_outputs.
- Language from the file name ("- en", "_ES", "english"), the SRT / title text, then the
  folder names ("Short en", "localize for es").
- Language versions: names that only differ by the language token (claude-uses-en / -vi).
Everything else (TTS For Free "final-video-<hash>" files...) is linked by hand; those
choices are kept in <folder>/_video_library.json, with paths relative to the folder.
"""

from __future__ import annotations

import json
import re
import subprocess
import threading
import unicodedata
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from . import sidecar_meta, tiktok_upload, x_upload
from .youtube_upload import load_history
from .paths import APP_DIR


PACKAGE_ROOT = APP_DIR
CATALOG_NAME = "_video_library.json"
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"}
# Intermediate render folders of the tools: parts, assembled.mkv... are not videos to manage.
SKIP_DIRS = {"_srt_work", "voiceover_work", "temp", "__pycache__", ".git", "node_modules"}
# Short = vertical, or up to 3 minutes (YouTube Shorts limit).
SHORT_MAX_SECONDS = 180
PROBE_WORKERS = 8
EXTRA_PLAN_DIRS = (PACKAGE_ROOT / "short_outputs",)

KIND_LONG = "long"
KIND_SHORT = "short"
SHORTS_DONE = "done"
SHORTS_SKIP = "skip"
NO_GROUP = "none"
# To-do lists the user drags videos into (kept in the catalog).
QUEUE_LOCALIZE = "localize"
QUEUE_SHORTS = "shorts"
QUEUES = (QUEUE_LOCALIZE, QUEUE_SHORTS)
DEFAULT_TARGET = "es"

# Language tokens in file / folder names. Two-letter codes are only the unambiguous ones
# (not "it", "de", "id", "pt" which are also words).
NAME_TOKENS: dict[str, tuple[str, ...]] = {
    "vi": ("vi", "vn", "viet", "việt", "vietnamese", "tiếng việt", "tieng viet"),
    "en": ("en", "eng", "english", "tiếng anh", "tieng anh"),
    "es": ("es", "esp", "spanish", "español", "espanol", "tây ban nha", "tay ban nha"),
    "pt": ("portuguese", "português", "portugues", "pt-br"),
    "fr": ("french", "français", "francais"),
    "de": ("german", "deutsch"),
    "ja": ("japanese", "日本語"),
    "ko": ("korean", "한국어"),
    "zh": ("chinese", "中文"),
    "id": ("indonesian", "bahasa"),
    "th": ("thai",),
    "hi": ("hindi",),
}
LANGUAGE_NAMES = {
    "vi": "Tiếng Việt",
    "en": "English",
    "es": "Español",
    "pt": "Português",
    "fr": "Français",
    "de": "Deutsch",
    "ja": "日本語",
    "ko": "한국어",
    "zh": "中文",
    "id": "Indonesia",
    "th": "ไทย",
    "hi": "हिन्दी",
}
MAIN_LANGUAGES = ("vi", "en", "es")

# Where the language came from (shown in the detail panel).
FROM_MANUAL = "bạn đặt"
FROM_NAME = "tên file"
FROM_TEXT = "nội dung SRT/title"
FROM_FOLDER = "tên thư mục"
FROM_CSV = "file metadata"

_VI_ONLY = set("ăâđêôơưạảấầẩẫậắằẳẵặẹẻẽếềểễệỉịọỏốồổỗộớờởỡợụủứừửữựỳỵỷỹ")
_ES_WORDS = {
    "el", "la", "los", "las", "que", "de", "del", "en", "y", "es", "por", "para", "con", "una", "un",
    "cómo", "qué", "tu", "su", "más", "sin", "este", "esta", "puedes", "voz", "tus", "gratis",
}
_EN_WORDS = {
    "the", "and", "you", "to", "is", "of", "with", "this", "your", "for", "how", "in", "it", "that",
    "can", "an", "on", "are", "from", "what", "or", "get", "vs", "which", "better", "best", "why",
    "explained", "my", "do", "does", "free", "make", "turn", "into", "any", "after", "before", "speech",
}
_SPLIT = re.compile(r"[\W_]+", re.UNICODE)


# ---------- language ----------
def _tokens(text: str) -> list[str]:
    return [token for token in _SPLIT.split(text.lower()) if token]


def language_from_name(text: str) -> str:
    """Language named in a file / folder name, '' when none."""
    lowered = f" {' '.join(_tokens(text))} "
    for code, names in NAME_TOKENS.items():
        for name in names:
            if f" {' '.join(_tokens(name))} " in lowered:
                return code
    return ""


def strip_language(stem: str) -> tuple[str, bool]:
    """Name without its language token: ('claude uses', True) for 'claude-uses-en'."""
    tokens = _tokens(stem)
    single = {name for names in NAME_TOKENS.values() for name in names if " " not in name}
    kept = [token for token in tokens if token not in single]
    return " ".join(kept), len(kept) != len(tokens)


def guess_language(text: str) -> str:
    """vi / es / en from a text sample ('' when unsure)."""
    text = unicodedata.normalize("NFC", text.lower())
    if sum(1 for char in text if char in _VI_ONLY) >= 3:
        return "vi"
    words = _tokens(text)
    if not words:
        return ""
    spanish = sum(1 for word in words if word in _ES_WORDS) + 3 * sum(text.count(c) for c in "ñ¿¡")
    english = sum(1 for word in words if word in _EN_WORDS)
    if max(spanish, english) < 2:
        # A short plain-ASCII name ("Home text to speech") with one English word is English.
        return "en" if english == 1 and not spanish and text.isascii() else ""
    if spanish > english * 1.3:
        return "es"
    if english > spanish * 1.3:
        return "en"
    return ""


def language_label(code: str) -> str:
    return LANGUAGE_NAMES.get(code, code) if code else "?"


# ---------- data ----------
@dataclass
class VideoEntry:
    path: Path
    rel: str
    size: int
    mtime: float
    duration: float = 0.0
    width: int = 0
    height: int = 0
    probe_error: str = ""
    language: str = ""
    language_from: str = ""
    auto_language: str = ""
    auto_language_from: str = ""
    kind: str = KIND_LONG
    kind_manual: bool = False
    srt: Path | None = None
    meta: Path | None = None
    title: str = ""
    # Language column of a metadata CSV next to the video (sidecar_meta), "" when none.
    meta_language: str = ""
    thumbnail: Path | None = None
    youtube_id: str = ""
    x_post_id: str = ""
    tiktok_id: str = ""
    # SEND_TO_USER_INBOX = draft waiting in the TikTok app, PUBLISH_COMPLETE = posted.
    tiktok_status: str = ""
    group: str = ""
    # rel paths (or absolute paths outside the folder) of videos made from / used by this one
    derived: list[str] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    shorts_flag: str = ""
    note: str = ""

    @property
    def folder(self) -> str:
        parent = Path(self.rel).parent.as_posix()
        return "" if parent == "." else parent

    @property
    def vertical(self) -> bool:
        return self.height > self.width > 0


@dataclass
class Library:
    root: Path
    entries: dict[str, VideoEntry]
    catalog: dict[str, Any]
    # group id -> rel paths
    groups: dict[str, list[str]] = field(default_factory=dict)

    # ----- queries -----
    def members(self, entry: VideoEntry) -> list[VideoEntry]:
        return [self.entries[rel] for rel in self.groups.get(entry.group, [entry.rel]) if rel in self.entries]

    def copies(self, entry: VideoEntry) -> list[VideoEntry]:
        """Same file (name + size) in other folders."""
        return [
            other for other in self.entries.values()
            if other is not entry and other.size == entry.size and other.path.name.lower() == entry.path.name.lower()
        ]

    def languages(self, entry: VideoEntry) -> list[str]:
        found = {member.language for member in self.members(entry) if member.language}
        return sorted(found, key=lambda code: (MAIN_LANGUAGES.index(code) if code in MAIN_LANGUAGES else 9, code))

    def shorts_made(self, entry: VideoEntry) -> list[str]:
        """Shorts cut from this video or from another language version of it."""
        result: list[str] = []
        for member in self.members(entry):
            for rel in member.derived:
                derived = self.entries.get(rel)
                if derived is None or derived.kind == KIND_SHORT:
                    result.append(rel)
        return list(dict.fromkeys(result))

    def short_state(self, entry: VideoEntry) -> str:
        """'done' / 'skip' / '' (not made yet) for a long video."""
        flags = {member.shorts_flag for member in self.members(entry)}
        if SHORTS_SKIP in flags:
            return SHORTS_SKIP
        if SHORTS_DONE in flags or self.shorts_made(entry):
            return SHORTS_DONE
        return ""

    def missing_language(self, entry: VideoEntry, code: str) -> bool:
        return code not in self.languages(entry)

    # ----- manual edits (saved right away) -----
    def _manual(self, rel: str) -> dict[str, Any]:
        return self.catalog.setdefault("videos", {}).setdefault(rel, {})

    def set_field(self, rels: list[str], key: str, value: str) -> None:
        for rel in rels:
            manual = self._manual(rel)
            if value:
                manual[key] = value
            else:
                manual.pop(key, None)
        save_catalog(self.root, self.catalog)

    def link(self, rels: list[str]) -> None:
        """Mark the videos (and their current versions) as one content in several languages."""
        existing = [self.catalog.get("videos", {}).get(rel, {}).get("group", "") for rel in rels]
        group = next((g for g in existing if g and g != NO_GROUP), "") or f"g-{uuid.uuid4().hex[:8]}"
        members = {member.rel for rel in rels if rel in self.entries for member in self.members(self.entries[rel])}
        for rel in members | set(rels):
            self._manual(rel)["group"] = group
        save_catalog(self.root, self.catalog)

    def unlink(self, rels: list[str]) -> None:
        for rel in rels:
            self._manual(rel)["group"] = NO_GROUP
        save_catalog(self.root, self.catalog)

    # ----- to-do queues -----
    def queue(self, name: str) -> list[dict[str, str]]:
        return self.catalog.setdefault("queues", {}).setdefault(name, [])

    def add_to_queue(self, name: str, rels: list[str], target: str = "") -> int:
        """Returns how many were added (a video already waiting, same target, is skipped)."""
        items = self.queue(name)
        known = {(item["rel"], item.get("target", "")) for item in items}
        added = 0
        for rel in rels:
            key = (rel, target if name == QUEUE_LOCALIZE else "")
            if rel in self.entries and key not in known:
                item = {"rel": rel, "added": datetime.now().isoformat(timespec="seconds")}
                if name == QUEUE_LOCALIZE:
                    item["target"] = target or DEFAULT_TARGET
                items.append(item)
                known.add(key)
                added += 1
        if added:
            save_catalog(self.root, self.catalog)
        return added

    def remove_from_queue(self, name: str, indexes: list[int]) -> None:
        items = self.queue(name)
        for index in sorted(set(indexes), reverse=True):
            if 0 <= index < len(items):
                del items[index]
        save_catalog(self.root, self.catalog)

    def queue_done(self, name: str, item: dict[str, str]) -> bool:
        """Shorts queue: shorts exist (or marked done/not needed). Localize: a version in the
        target language exists (linked by hand or auto-detected)."""
        entry = self.entries.get(item["rel"])
        if entry is None:
            return False
        if name == QUEUE_SHORTS:
            return bool(self.short_state(entry))
        return item.get("target", DEFAULT_TARGET) in self.languages(entry)

    def in_queue(self, name: str, entry: VideoEntry) -> bool:
        return any(item["rel"] == entry.rel for item in self.queue(name))

    def recompute(self) -> None:
        """Apply manual choices + rebuild the groups after an edit (no rescan needed)."""
        apply_manual(self)


# ---------- catalog ----------
def catalog_path(root: Path) -> Path:
    return root / CATALOG_NAME


def load_catalog(root: Path) -> dict[str, Any]:
    try:
        data = json.loads(catalog_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": 1, "videos": {}, "probe": {}, "queues": {}}
    if not isinstance(data, dict):
        return {"version": 1, "videos": {}, "probe": {}, "queues": {}}
    data.setdefault("videos", {})
    data.setdefault("probe", {})
    data.setdefault("queues", {})
    return data


def save_catalog(root: Path, catalog: dict[str, Any]) -> None:
    path = catalog_path(root)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(catalog, ensure_ascii=False, indent=1), encoding="utf-8")
    temp.replace(path)


# ---------- scan ----------
def _walk(root: Path) -> list[Path]:
    videos: list[Path] = []
    stack = [root]
    while stack:
        folder = stack.pop()
        try:
            children = list(folder.iterdir())
        except OSError:
            continue
        for child in children:
            if child.is_dir():
                if child.name in SKIP_DIRS or child.name.endswith("_work") or child.name.startswith("."):
                    continue
                stack.append(child)
            elif child.suffix.lower() in VIDEO_EXTS:
                videos.append(child)
    return sorted(videos, key=lambda p: str(p).lower())


def _probe(path: Path) -> dict[str, Any]:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=width,height:stream_tags=rotate:stream_side_data=rotation:format=duration", "-of", "json", str(path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode != 0:
        return {"error": (result.stderr.strip() or "ffprobe lỗi")[:200]}
    try:
        data = json.loads(result.stdout)
    except ValueError:
        return {"error": "ffprobe trả về dữ liệu lỗi"}
    stream = (data.get("streams") or [{}])[0]
    width, height = int(stream.get("width") or 0), int(stream.get("height") or 0)
    rotation = str((stream.get("tags") or {}).get("rotate", "")) or str(
        next((s.get("rotation") for s in stream.get("side_data_list") or [] if "rotation" in s), "")
    )
    if rotation.lstrip("-") in {"90", "270"}:
        width, height = height, width
    try:
        duration = float((data.get("format") or {}).get("duration") or 0)
    except ValueError:
        duration = 0.0
    return {"duration": duration, "width": width, "height": height}


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _srt_sample(path: Path, limit: int = 4000) -> str:
    try:
        raw = path.read_bytes()[:limit * 2]
    except OSError:
        return ""
    text = raw.decode("utf-8-sig", errors="ignore")
    lines = [line for line in text.splitlines() if line.strip() and "-->" not in line and not line.strip().isdigit()]
    return " ".join(lines)[:limit]


def _history_index(history: dict[str, Any], id_key: str) -> tuple[dict[str, str], dict[tuple[str, str], str]]:
    """file_key -> id, and (file name, size) -> id for files that were moved."""
    exact: dict[str, str] = {}
    loose: dict[tuple[str, str], str] = {}
    for key, entry in history.items():
        if not isinstance(entry, dict) or not entry.get(id_key):
            continue
        exact[key.lower()] = str(entry[id_key])
        path, _, size = key.rpartition("|")
        loose[(Path(path).name.lower(), size)] = str(entry[id_key])
    return exact, loose


def scan(
    root: Path,
    on_progress: Callable[[str, float], None],
    cancel_event: threading.Event,
) -> Library:
    root = root.resolve()
    catalog = load_catalog(root)
    on_progress("Đang tìm video...", 0)
    paths = _walk(root)
    entries: dict[str, VideoEntry] = {}
    for path in paths:
        try:
            stat = path.stat()
        except OSError:
            continue
        rel = path.relative_to(root).as_posix()
        entries[rel] = VideoEntry(path, rel, stat.st_size, stat.st_mtime)
    _migrate_moved(catalog, entries)

    # Duration / size of the picture (cached by size + modified time).
    cache: dict[str, Any] = catalog["probe"]
    todo = [
        entry for entry in entries.values()
        if not (isinstance(cache.get(entry.rel), dict)
                and cache[entry.rel].get("size") == entry.size
                and abs(float(cache[entry.rel].get("mtime", 0)) - entry.mtime) < 1)
    ]
    done = 0
    if todo:
        with ThreadPoolExecutor(PROBE_WORKERS) as pool:
            for entry, info in zip(todo, pool.map(lambda e: (None if cancel_event.is_set() else _probe(e.path)), todo)):
                if cancel_event.is_set():
                    raise InterruptedError("Stopped by user.")
                done += 1
                cache[entry.rel] = {"size": entry.size, "mtime": entry.mtime, **(info or {})}
                if done % 5 == 0 or done == len(todo):
                    on_progress(f"Đọc thời lượng video {done}/{len(todo)}...", done / len(todo) * 80)
    for rel in [rel for rel in cache if rel not in entries]:
        del cache[rel]
    for entry in entries.values():
        info = cache.get(entry.rel) or {}
        entry.duration = float(info.get("duration", 0) or 0)
        entry.width = int(info.get("width", 0) or 0)
        entry.height = int(info.get("height", 0) or 0)
        entry.probe_error = str(info.get("error", ""))

    on_progress("Đang đọc SRT, title, lịch sử upload...", 85)
    youtube_exact, youtube_loose = _history_index(load_history(), "video_id")
    x_exact, x_loose = _history_index(x_upload.load_history(), "post_id")
    tiktok_history = tiktok_upload.load_history()
    tiktok_exact, tiktok_loose = _history_index(tiktok_history, "publish_id")
    tiktok_state_exact, tiktok_state_loose = _history_index(tiktok_history, "status")
    for entry in entries.values():
        stem = entry.path.stem
        srt = entry.path.with_suffix(".srt")
        entry.srt = srt if srt.is_file() else None
        meta = entry.path.with_name(stem + "_meta.json")
        entry.meta = meta if meta.is_file() else None
        data = _read_json(meta) if entry.meta else None
        entry.title = str(data.get("title", "")).strip() if isinstance(data, dict) else ""
        side = None if entry.title else sidecar_meta.lookup(entry.path)
        if side:
            entry.title = str(side.get("title", "")).strip()
            entry.meta_language = str(side.get("language", "") or "").strip().lower()
        entry.thumbnail = next(
            (entry.path.with_name(name) for suffix in (".jpg", ".jpeg", ".png")
             for name in (stem + suffix, stem + "_thumbnail" + suffix, stem + "_thumb" + suffix)
             if entry.path.with_name(name).is_file()),
            side.get("thumbnail") if side and isinstance(side.get("thumbnail"), Path) else None,
        ) or sidecar_meta.find_thumbnail(entry.path)  # <name>_music.mp4 → <name>.jpg
        key = f"{entry.path}|{entry.size}".lower()
        loose = (entry.path.name.lower(), str(entry.size))
        entry.youtube_id = youtube_exact.get(key) or youtube_loose.get(loose, "")
        entry.x_post_id = x_exact.get(key) or x_loose.get(loose, "")
        entry.tiktok_id = tiktok_exact.get(key) or tiktok_loose.get(loose, "")
        entry.tiktok_status = tiktok_state_exact.get(key) or tiktok_state_loose.get(loose, "")
        entry.auto_language, entry.auto_language_from = _auto_language(entry, root)

    on_progress("Đang tìm short đã cắt từ video nào...", 92)
    _link_derived(root, entries)
    library = Library(root, entries, catalog)
    apply_manual(library)
    save_catalog(root, catalog)
    on_progress("", 100)
    return library


def _auto_language(entry: VideoEntry, root: Path) -> tuple[str, str]:
    if entry.meta_language:
        return entry.meta_language, FROM_CSV
    code = language_from_name(entry.path.stem)
    if code:
        return code, FROM_NAME
    sample = " ".join(filter(None, (entry.title, _srt_sample(entry.srt) if entry.srt else "", entry.path.stem)))
    code = guess_language(sample)
    if code:
        return code, FROM_TEXT
    folder = entry.path.parent
    while folder != root and root in folder.parents:
        code = language_from_name(folder.name)
        if code:
            return code, FROM_FOLDER
        folder = folder.parent
    return "", ""


def _migrate_moved(catalog: dict[str, Any], entries: dict[str, VideoEntry]) -> None:
    """Keep manual choices and queue places of a video that was moved / renamed inside the
    folder (matched by file name + size, then by size + modified time)."""
    manual: dict[str, Any] = catalog["videos"]
    queues: dict[str, list[dict[str, str]]] = catalog["queues"]
    known = set(manual) | {item.get("rel", "") for items in queues.values() for item in items}
    lost = [rel for rel in known if rel not in entries]
    if not lost:
        return
    probe: dict[str, Any] = catalog["probe"]
    new = [entry for entry in entries.values() if entry.rel not in known]
    moved: dict[str, str] = {}
    for rel in lost:
        old = probe.get(rel) or {}
        match = next((e for e in new if e.path.name.lower() == Path(rel).name.lower()
                      and (not old or old.get("size") == e.size)), None)
        if match is None and old:
            match = next((e for e in new if old.get("size") == e.size
                          and abs(float(old.get("mtime", 0)) - e.mtime) < 1), None)
        if match is not None:
            moved[rel] = match.rel
            if rel in probe:
                probe[match.rel] = probe.pop(rel)
            new.remove(match)
    for rel in lost:
        if rel in manual:
            choice = manual.pop(rel)
            if rel in moved:
                manual[moved[rel]] = choice
    for name, items in queues.items():
        # A deleted video leaves its queue.
        queues[name] = [dict(item, rel=moved.get(item.get("rel", ""), item.get("rel", ""))) for item in items
                        if item.get("rel") in entries or item.get("rel") in moved]


def _closest(candidates: list[VideoEntry], near: Path) -> list[VideoEntry]:
    """The candidates sharing the longest folder prefix with `near` (same file copied around)."""
    if len(candidates) <= 1:
        return candidates
    def shared(entry: VideoEntry) -> int:
        a, b = entry.path.parent.parts, near.parts
        count = 0
        while count < min(len(a), len(b)) and a[count].lower() == b[count].lower():
            count += 1
        return count
    best = max(shared(entry) for entry in candidates)
    return [entry for entry in candidates if shared(entry) == best]


def _link_derived(root: Path, entries: dict[str, VideoEntry]) -> None:
    by_name: dict[str, list[VideoEntry]] = {}
    by_path: dict[str, VideoEntry] = {}
    for entry in entries.values():
        by_name.setdefault(entry.path.name.lower(), []).append(entry)
        by_path[str(entry.path).lower()] = entry

    def add(source: VideoEntry, made: str) -> None:
        if made not in source.derived and made != source.rel:
            source.derived.append(made)
        target = entries.get(made)
        if target is not None and source.rel not in target.sources:
            target.sources.append(source.rel)

    def find(raw: str, near: Path) -> list[VideoEntry]:
        exact = by_path.get(str(Path(raw)).lower())
        return [exact] if exact else _closest(by_name.get(Path(raw).name.lower(), []), near)

    # "Video dài → Short" / "Ghép thành video dài": <output>_work/script.json
    for script in root.rglob("script.json"):
        work = script.parent
        if not work.name.endswith("_work"):
            continue
        output = next((work.with_name(work.name[:-5] + ext) for ext in (".mp4", ".mov", ".mkv")
                       if work.with_name(work.name[:-5] + ext).is_file()), None)
        if output is None:
            continue
        made = output.resolve().relative_to(root).as_posix()
        data = _read_json(script)
        segments = data.get("segments", []) if isinstance(data, dict) else []
        for name in dict.fromkeys(str(s.get("file", "")) for s in segments if isinstance(s, dict) and s.get("file")):
            for source in find(name, output.parent):
                add(source, made)

    # "Cắt Short": shorts_plan.json next to the shorts (in the folder or in short_outputs).
    plans = list(root.rglob("shorts_plan.json"))
    for extra in EXTRA_PLAN_DIRS:
        if extra.is_dir() and root not in extra.parents and extra != root:
            plans.extend(extra.rglob("shorts_plan.json"))
    for plan_file in plans:
        plan = _read_json(plan_file)
        if not isinstance(plan, dict) or not plan.get("source_video"):
            continue
        sources = find(str(plan["source_video"]), plan_file.parent)
        for short in plan.get("shorts") or []:
            if not isinstance(short, dict):
                continue
            video = Path(str(short.get("video_path", "")))
            if not video.is_file():
                video = plan_file.parent / video.name
            if not video.is_file():
                continue
            try:
                made = video.resolve().relative_to(root).as_posix()
            except ValueError:
                made = str(video.resolve())  # short saved outside the folder: still counts
            for source in sources:
                add(source, made)


def apply_manual(library: Library) -> None:
    manual: dict[str, Any] = library.catalog.get("videos", {})
    auto_groups: dict[str, list[str]] = {}
    copies: dict[tuple[str, int], int] = {}
    for entry in library.entries.values():
        copies[(entry.path.name.lower(), entry.size)] = copies.get((entry.path.name.lower(), entry.size), 0) + 1
    for entry in library.entries.values():
        choice = manual.get(entry.rel, {})
        if choice.get("language"):
            entry.language, entry.language_from = choice["language"], FROM_MANUAL
        else:
            entry.language, entry.language_from = entry.auto_language, entry.auto_language_from
        auto_kind = KIND_SHORT if entry.vertical or 0 < entry.duration <= SHORT_MAX_SECONDS else KIND_LONG
        entry.kind = choice.get("kind") or auto_kind
        entry.kind_manual = bool(choice.get("kind"))
        entry.shorts_flag = choice.get("shorts", "")
        entry.note = choice.get("note", "")
        group = choice.get("group", "")
        if group == NO_GROUP:
            entry.group = "solo:" + entry.rel
        elif group:
            entry.group = group
        else:
            base, had_language = strip_language(entry.path.stem)
            # Only names that differ by a language token (claude-uses-en / claude-uses-vi).
            if had_language and len(base) >= 4:
                entry.group = f"auto:{entry.kind}:{base}"
            elif copies[(entry.path.name.lower(), entry.size)] > 1:
                # The same file copied into several folders.
                entry.group = f"copy:{entry.path.name.lower()}|{entry.size}"
            else:
                entry.group = "solo:" + entry.rel
        auto_groups.setdefault(entry.group, []).append(entry.rel)
    library.groups = auto_groups


def format_duration(seconds: float) -> str:
    if seconds <= 0:
        return "-"
    total = int(round(seconds))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"
