"""Post to Facebook Pages through Zernio (zernio.com): Reels, feed videos, photos, text and Stories,
now or scheduled (Zernio posts at that time, this PC can be off).

The Facebook account and its Pages are connected once on zernio.com; the tool only needs the same
Zernio API key as TikTok (zernio.local.json). Flow per post: presign → PUT each file → POST /posts.
"""

from __future__ import annotations

import hashlib
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .paths import APP_DIR
from .youtube_upload import file_key, write_json
from .zernio_upload import ZernioApi, ZernioError, ZernioStop, load_settings

HISTORY_PATH = APP_DIR / "facebook_post.history.json"

KIND_REEL = "reel"
KIND_VIDEO = "video"
KIND_PHOTO = "photo"
KIND_TEXT = "text"
KIND_STORY = "story"

REEL_MIN_SECONDS = 3
REEL_MAX_SECONDS = 90
STORY_MAX_SECONDS = 60
MAX_PHOTOS = 20
IMAGE_MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif", ".webp": "image/webp"}


@dataclass
class FacebookPage:
    account_id: str
    page_id: str
    name: str

    @property
    def key(self) -> str:
        return f"{self.account_id}:{self.page_id}"

    def label(self) -> str:
        return self.name or self.page_id or self.account_id


@dataclass
class FbPost:
    kind: str
    media: list[Path] = field(default_factory=list)
    caption: str = ""
    title: str = ""  # Reel title
    first_comment: str = ""
    when: str = ""  # "YYYY-MM-DD HH:MM" local time, empty = now
    status: str = "-"
    post_id: str = ""
    url: str = ""


def _account_name(item: dict[str, Any]) -> str:
    return next((str(item[k]) for k in ("displayName", "username", "name", "handle") if item.get(k)), str(item.get("_id", "")))


def facebook_pages(api: ZernioApi) -> list[FacebookPage]:
    """Every Page of every Facebook account connected on Zernio."""
    data = api.request("GET", "/accounts")
    pages: list[FacebookPage] = []
    for item in data.get("accounts", []) if isinstance(data, dict) else []:
        if not isinstance(item, dict) or str(item.get("platform", "")).lower() != "facebook":
            continue
        account_id = str(item.get("_id", ""))
        found: list[FacebookPage] = []
        try:
            listing = api.request("GET", f"/accounts/{account_id}/facebook-page")
            for page in listing.get("pages", []) if isinstance(listing, dict) else []:
                if isinstance(page, dict) and page.get("id"):
                    found.append(FacebookPage(account_id, str(page["id"]), str(page.get("name") or page["id"])))
        except ZernioStop:
            raise
        except ZernioError:
            pass
        # No page listing: post to the account's default Page.
        pages.extend(found or [FacebookPage(account_id, "", _account_name(item))])
    return pages


def save_pages(pages: list[FacebookPage]) -> None:
    from .zernio_upload import save_settings

    data = load_settings()
    data["facebook_pages"] = [{"account": p.account_id, "page": p.page_id, "name": p.name} for p in pages]
    save_settings(data)


def load_pages() -> list[FacebookPage]:
    items = load_settings().get("facebook_pages", [])
    return [
        FacebookPage(str(i.get("account", "")), str(i.get("page", "")), str(i.get("name", "")))
        for i in items if isinstance(i, dict) and i.get("account")
    ]


def parse_local(when: str) -> datetime | None:
    """'YYYY-MM-DD HH:MM' in this PC's time zone → aware datetime (None when empty/invalid)."""
    text = when.strip()
    if not text:
        return None
    try:
        # ISO 8601 from the upload window's schedule ("2026-12-05T21:00:00+07:00").
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return moment if moment.tzinfo else moment.astimezone()
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%d/%m/%Y %H:%M"):
        try:
            return datetime.strptime(text, fmt).astimezone()
        except ValueError:
            continue
    return None


def check(post: FbPost, duration: float | None = None) -> str:
    """Problem that would make Facebook refuse the post, or ''."""
    if post.kind in (KIND_REEL, KIND_VIDEO, KIND_STORY) and not post.media:
        return "Chưa có file video/ảnh."
    if post.kind == KIND_PHOTO and not post.media:
        return "Chưa có ảnh."
    if post.kind == KIND_PHOTO and len(post.media) > MAX_PHOTOS:
        return f"Tối đa {MAX_PHOTOS} ảnh một bài."
    if post.kind == KIND_TEXT and not post.caption.strip():
        return "Bài chữ cần nội dung."
    if post.kind == KIND_REEL and len(post.media) != 1:
        return "Reel chỉ có 1 video."
    if duration is not None:
        if post.kind == KIND_REEL and not REEL_MIN_SECONDS <= duration <= REEL_MAX_SECONDS:
            return f"Reel phải dài {REEL_MIN_SECONDS}–{REEL_MAX_SECONDS} giây (video này {duration:.0f}s): đổi sang 'Video thường'."
        if post.kind == KIND_STORY and duration > STORY_MAX_SECONDS:
            return f"Story video tối đa {STORY_MAX_SECONDS} giây (video này {duration:.0f}s)."
    if post.when.strip():
        moment = parse_local(post.when)
        if moment is None:
            return "Giờ đăng sai dạng, ghi kiểu 2026-12-05 19:30."
        if moment <= datetime.now(timezone.utc) + timedelta(minutes=2):
            return "Giờ đăng đã qua (hoặc còn dưới 2 phút)."
    return ""


def _upload(api: ZernioApi, path: Path, on_progress: Callable[[float], None] | None,
            cancel: threading.Event | None) -> str:
    mime = IMAGE_MIME.get(path.suffix.lower())
    if mime is None:
        return api.upload_file(path, on_progress, cancel)
    # Images: same presign flow, image content type.
    import requests

    size = path.stat().st_size
    presign = api.request("POST", "/media/presign", json={"filename": path.name, "contentType": mime, "size": size})
    upload_url, public_url = str(presign.get("uploadUrl", "")), str(presign.get("publicUrl", ""))
    if not upload_url or not public_url:
        raise ZernioError(f"Zernio không trả link upload: {presign}")
    response = requests.put(upload_url, data=path.read_bytes(), headers={"Content-Type": mime}, timeout=300)
    if response.status_code >= 400:
        raise ZernioError(f"Upload ảnh lên Zernio lỗi HTTP {response.status_code}: {response.text[:200]}")
    if on_progress:
        on_progress(0.85)
    return public_url


def _facebook_entry(post: dict[str, Any]) -> dict[str, Any]:
    return next(
        (p for p in post.get("platforms", []) if isinstance(p, dict) and str(p.get("platform", "")).lower() == "facebook"),
        {},
    )


def _state(post: dict[str, Any]) -> tuple[str, str, str]:
    """(status, url, error) of the Facebook part of a Zernio post."""
    entry = _facebook_entry(post)
    status = str(entry.get("status") or post.get("status") or "")
    if post.get("status") == "scheduled" and status in ("", "pending"):
        status = "scheduled"
    error = str(entry.get("errorMessage") or post.get("errorMessage") or "")
    return status, str(entry.get("platformPostUrl") or ""), error


def publish(
    api: ZernioApi,
    page: FacebookPage,
    post: FbPost,
    on_progress: Callable[[float], None] | None = None,
    cancel: threading.Event | None = None,
) -> tuple[str, str, str]:
    """Send one post. Returns (zernio post id, status, Facebook URL if already live)."""
    moment = parse_local(post.when)
    urls: list[str] = []
    for index, path in enumerate(post.media):
        share = 1 / max(1, len(post.media))

        def progress(value: float, index: int = index) -> None:
            if on_progress:
                on_progress(0.85 * (index * share + value / 0.85 * share))

        if cancel is not None and cancel.is_set():
            raise InterruptedError("Stopped by user.")
        urls.append(_upload(api, path, progress, cancel))

    specific: dict[str, Any] = {}
    if page.page_id:
        specific["pageId"] = page.page_id
    if post.kind == KIND_REEL:
        specific["contentType"] = "reel"
        if post.title.strip():
            specific["title"] = post.title.strip()
    elif post.kind == KIND_STORY:
        specific["contentType"] = "story"
    if post.first_comment.strip() and post.kind != KIND_STORY:
        specific["firstComment"] = post.first_comment.strip()
    entry: dict[str, Any] = {"platform": "facebook", "accountId": page.account_id}
    if specific:
        entry["platformSpecificData"] = specific
    body: dict[str, Any] = {"content": post.caption.strip(), "platforms": [entry]}
    if urls:
        kind = "image" if post.kind == KIND_PHOTO or post.media[0].suffix.lower() in IMAGE_MIME else "video"
        body["mediaItems"] = [{"type": kind, "url": url} for url in urls]
    if moment is not None:
        body["scheduledFor"] = moment.isoformat()
    else:
        body["publishNow"] = True
    files = "|".join(file_key(p) for p in post.media) or hashlib.sha256(post.caption.encode()).hexdigest()
    idempotency = hashlib.sha256(f"fb|{files}|{page.key}|{post.kind}|{body.get('scheduledFor', 'now')}".encode()).hexdigest()[:64]
    data = api.request("POST", "/posts", json=body, idempotency_key=idempotency)
    created = data.get("post", {}) if isinstance(data, dict) else {}
    post_id = str(created.get("_id", ""))
    if not post_id:
        raise ZernioError(f"Zernio không trả mã bài đăng: {data}")
    status, url, error = _state(created)
    if status == "failed" or created.get("status") == "failed":
        raise ZernioError(error or "Facebook từ chối bài đăng.")
    if moment is not None:
        status = "scheduled"
    if on_progress:
        on_progress(1.0)
    return post_id, status or "processing", url


def refresh(api: ZernioApi, post_id: str) -> tuple[str, str, str]:
    """(status, url, error) of a post sent earlier."""
    return _state(api.post(post_id))


# ---------- history: what was already sent, so a page never gets the same file twice ----------
def load_history() -> list[dict[str, Any]]:
    import json

    try:
        data = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return data if isinstance(data, list) else []


def remember(page: FacebookPage, post: FbPost) -> None:
    history = load_history()
    history.append({
        "page": page.key, "page_name": page.label(), "kind": post.kind,
        "files": [file_key(p) for p in post.media], "caption": post.caption[:200],
        "when": post.when, "post_id": post.post_id, "status": post.status, "url": post.url,
        "sent_at": datetime.now().isoformat(timespec="seconds"),
    })
    write_json(HISTORY_PATH, history)


def last_post(path: Path) -> dict[str, Any] | None:
    """Latest post of this file on any Page (not failed), for the upload window."""
    key = file_key(path)
    found = [item for item in load_history() if key in item.get("files", []) and item.get("status") not in ("failed", "Lỗi")]
    return found[-1] if found else None


def already_posted(page: FacebookPage, post: FbPost) -> bool:
    if not post.media:
        return False
    keys = {file_key(p) for p in post.media}
    return any(
        item.get("page") == page.key and keys & set(item.get("files", [])) and item.get("status") != "failed"
        for item in load_history()
    )
