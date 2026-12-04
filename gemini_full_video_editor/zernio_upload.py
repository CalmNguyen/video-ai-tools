"""Post videos to TikTok through Zernio (zernio.com), a third-party publishing API.

No TikTok developer app is needed: the TikTok account is connected once on zernio.com, and the
tool only needs a Zernio API key (dashboard → API keys). Flow per video:
presign upload → PUT the file → POST /posts (TikTok) → poll the post until TikTok has it.

The client mimics TikTokClient (account, display_name, connect(), upload_draft()) so the upload
window treats both the same way.
"""

from __future__ import annotations

import hashlib
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import requests

from .paths import APP_DIR
from .youtube_upload import file_key, write_json

API = "https://zernio.com/api/v1"
DASHBOARD_URL = "https://zernio.com/dashboard/api-keys"
SETTINGS_PATH = APP_DIR / "zernio.local.json"
ID_PREFIX = "zernio:"
TIMEOUT = 60
UPLOAD_TIMEOUT = 600
# After this the post keeps going on Zernio's side; the library can refresh its status later.
STATUS_WAIT_SECONDS = 4 * 60
CAPTION_LIMIT = 2200
MODE_PUBLISH = "publish"
MODE_DRAFT = "draft"
MIME_TYPES = {".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm"}


class ZernioError(RuntimeError):
    pass


class ZernioStop(ZernioError):
    """Every following post would fail the same way (bad key, daily TikTok cap...)."""


def load_settings() -> dict[str, Any]:
    import json

    try:
        data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_settings(data: dict[str, Any]) -> None:
    write_json(SETTINGS_PATH, data)


@dataclass
class ZernioAccount:
    """A TikTok account connected on zernio.com (looks like tiktok_upload.TikTokAccount)."""

    account_id: str
    display_name: str
    note: str = ""

    @property
    def open_id(self) -> str:
        return ID_PREFIX + self.account_id

    def label(self) -> str:
        return f"[Zernio] {self.display_name}" + (f" — {self.note}" if self.note else "")


def load_accounts() -> list[ZernioAccount]:
    """Accounts saved the last time 'Kết nối Zernio' was used (no network)."""
    items = load_settings().get("accounts", [])
    return [
        ZernioAccount(str(item.get("id", "")), str(item.get("name", "")) or str(item.get("id", "")))
        for item in items if isinstance(item, dict) and item.get("id")
    ]


def _error_text(response: requests.Response) -> str:
    try:
        data = response.json()
    except ValueError:
        return f"HTTP {response.status_code}: {response.text[:300]}"
    if isinstance(data, dict):
        message = str(data.get("error") or data.get("message") or data)
        code = data.get("code")
        return f"{message}" + (f" ({code})" if code else "")
    return str(data)[:300]


class ZernioApi:
    def __init__(self, api_key: str, logger: Callable[[str], None] | None = None):
        self.api_key = api_key.strip()
        if not self.api_key:
            raise ZernioStop("Chưa có Zernio API key: bấm 'Dùng Zernio...' trong khung TikTok.")
        self.logger = logger or (lambda _m: None)

    def request(self, method: str, path: str, *, idempotency_key: str = "", **kwargs: Any) -> Any:
        headers = {"Authorization": f"Bearer {self.api_key}"}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        for attempt in range(4):
            try:
                response = requests.request(method, f"{API}{path}", headers=headers, timeout=TIMEOUT, **kwargs)
            except requests.RequestException as exc:
                if attempt == 3:
                    raise ZernioError(f"Không kết nối được Zernio: {exc}") from exc
                time.sleep(5 * (attempt + 1))
                continue
            if response.status_code in (429, 503) and attempt < 3:
                wait = float(response.headers.get("Retry-After") or 20)
                self.logger(f"Zernio bận (HTTP {response.status_code}) → chờ {wait:.0f}s rồi thử lại")
                time.sleep(min(wait, 120))
                continue
            if response.status_code in (401, 402, 403):
                raise ZernioStop(f"Zernio từ chối: {_error_text(response)}")
            if response.status_code >= 400:
                raise ZernioError(_error_text(response))
            return response.json() if response.content else {}
        raise ZernioError("Zernio không phản hồi.")

    def tiktok_accounts(self) -> list[ZernioAccount]:
        data = self.request("GET", "/accounts")
        accounts = []
        for item in data.get("accounts", []) if isinstance(data, dict) else []:
            if not isinstance(item, dict) or str(item.get("platform", "")).lower() != "tiktok":
                continue
            name = next(
                (str(item[key]) for key in ("displayName", "username", "name", "handle") if item.get(key)),
                str(item.get("_id", "")),
            )
            accounts.append(ZernioAccount(str(item.get("_id", "")), name))
        return accounts

    def privacy_levels(self, account_id: str) -> list[str]:
        data = self.request("GET", f"/accounts/{account_id}/tiktok/creator-info", params={"mediaType": "video"})
        levels = data.get("privacyLevels", []) if isinstance(data, dict) else []
        return [str(level.get("value", level)) if isinstance(level, dict) else str(level) for level in levels]

    def upload_file(self, path: Path, on_progress: Callable[[float], None] | None,
                    cancel_event: threading.Event | None) -> str:
        """Returns the public URL Zernio gives the uploaded file."""
        mime = MIME_TYPES.get(path.suffix.lower(), "video/mp4")
        size = path.stat().st_size
        presign = self.request(
            "POST", "/media/presign", json={"filename": path.name, "contentType": mime, "size": size}
        )
        upload_url, public_url = str(presign.get("uploadUrl", "")), str(presign.get("publicUrl", ""))
        if not upload_url or not public_url:
            raise ZernioError(f"Zernio không trả link upload: {presign}")
        with path.open("rb") as handle:
            body = _ProgressFile(handle, size, on_progress, cancel_event)
            # Raw bytes, no Authorization header (presigned storage URL), Content-Length set.
            response = requests.put(
                upload_url, data=body, headers={"Content-Type": mime, "Content-Length": str(size)},
                timeout=UPLOAD_TIMEOUT,
            )
        if response.status_code >= 400:
            raise ZernioError(f"Upload file lên Zernio lỗi HTTP {response.status_code}: {response.text[:200]}")
        return public_url

    def post(self, post_id: str) -> dict[str, Any]:
        data = self.request("GET", f"/posts/{post_id}")
        return data.get("post", data) if isinstance(data, dict) else {}


class _ProgressFile:
    """File wrapper that reports upload progress while requests streams it."""

    def __init__(self, handle: Any, size: int, on_progress: Callable[[float], None] | None,
                 cancel_event: threading.Event | None):
        self.handle, self.size, self.sent = handle, size, 0
        self.on_progress, self.cancel_event = on_progress, cancel_event

    def __len__(self) -> int:
        return self.size

    def read(self, amount: int = -1) -> bytes:
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise InterruptedError("Stopped by user.")
        chunk = self.handle.read(amount if amount and amount > 0 else 1024 * 1024)
        self.sent += len(chunk)
        if self.on_progress and self.size:
            self.on_progress(0.85 * self.sent / self.size)
        return chunk


def _future(when: str) -> str:
    """`when` (ISO 8601) if it is still at least 2 minutes ahead, else '' (= post now)."""
    if not when:
        return ""
    from datetime import datetime, timedelta, timezone

    try:
        moment = datetime.fromisoformat(when.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if moment.tzinfo is None:
        moment = moment.astimezone()
    if moment <= datetime.now(timezone.utc) + timedelta(minutes=2):
        return ""
    return moment.isoformat()


def _tiktok_entry(post: dict[str, Any]) -> dict[str, Any]:
    return next(
        (p for p in post.get("platforms", []) if isinstance(p, dict) and str(p.get("platform", "")).lower() == "tiktok"),
        {},
    )


class ZernioTikTokClient:
    """Same surface as tiktok_upload.TikTokClient for the upload window."""

    def __init__(self, logger: Callable[[str], None] | None, account: ZernioAccount, settings: dict[str, Any] | None = None):
        self.logger = logger or (lambda _m: None)
        self.account = account
        self.settings = settings if settings is not None else load_settings()
        self.api = ZernioApi(str(self.settings.get("api_key", "")), self.logger)
        self.privacy = ""

    @property
    def display_name(self) -> str:
        return self.account.label()

    @property
    def mode(self) -> str:
        return MODE_DRAFT if self.settings.get("mode") == MODE_DRAFT else MODE_PUBLISH

    def connect(self) -> str:
        """Checks the key and the account; picks the privacy level TikTok allows for this creator."""
        levels = self.api.privacy_levels(self.account.account_id)
        wanted = str(self.settings.get("privacy") or "PUBLIC_TO_EVERYONE")
        self.privacy = wanted if wanted in levels or not levels else levels[0]
        return self.display_name

    def describe(self) -> str:
        return "gửi vào hộp nháp app TikTok" if self.mode == MODE_DRAFT else f"đăng ngay ({self.privacy or 'PUBLIC_TO_EVERYONE'})"

    def upload_draft(
        self,
        path: Path,
        on_progress: Callable[[float], None] | None = None,
        cancel_event: threading.Event | None = None,
        caption: str = "",
        scheduled_for: str = "",
    ) -> tuple[str, str]:
        """Post one video. Returns (ID_PREFIX + post id, TikTok-style status):
        PUBLISH_COMPLETE (live), SEND_TO_USER_INBOX (draft in the app), PROCESSING (still going),
        SCHEDULED (`scheduled_for`, ISO 8601 with offset: Zernio posts it at that time)."""
        when = _future(scheduled_for)
        public_url = self.api.upload_file(path, on_progress, cancel_event)
        draft = self.mode == MODE_DRAFT
        body = {
            "content": caption[:CAPTION_LIMIT],
            "mediaItems": [{"type": "video", "url": public_url}],
            "platforms": [{"platform": "tiktok", "accountId": self.account.account_id}],
            "tiktokSettings": {
                "privacy_level": self.privacy or "PUBLIC_TO_EVERYONE",
                "allow_comment": True,
                "allow_duet": True,
                "allow_stitch": True,
                "draft": draft,
                "content_preview_confirmed": True,
                "express_consent_given": True,
            },
        }
        if when:
            # Stored on Zernio, posted by Zernio at that time: this PC can be off by then.
            body["scheduledFor"] = when
        else:
            body["publishNow"] = True
        # Same file + account + time → same key: a retry after a timeout returns the first post.
        idempotency = hashlib.sha256(
            f"{file_key(path)}|{self.account.account_id}|{draft}|{when}".encode()
        ).hexdigest()[:64]
        data = self.api.request("POST", "/posts", json=body, idempotency_key=idempotency)
        post = data.get("post", {}) if isinstance(data, dict) else {}
        post_id = str(post.get("_id", ""))
        if not post_id:
            raise ZernioError(f"Zernio không trả mã bài đăng: {data}")
        if on_progress:
            on_progress(0.9)
        if when:
            if on_progress:
                on_progress(1.0)
            return ID_PREFIX + post_id, "SCHEDULED"
        status = self._wait(post_id, post, draft, cancel_event)
        if on_progress:
            on_progress(1.0)
        return ID_PREFIX + post_id, status

    def _wait(self, post_id: str, post: dict[str, Any], draft: bool, cancel_event: threading.Event | None) -> str:
        deadline = time.monotonic() + STATUS_WAIT_SECONDS
        while True:
            entry = _tiktok_entry(post)
            state = str(entry.get("status") or post.get("status") or "")
            if state == "failed" or post.get("status") == "failed":
                message = entry.get("errorMessage") or post.get("errorMessage") or "TikTok từ chối video."
                text = str(message)
                if "too many posts" in text.lower() or "pending drafts" in text.lower():
                    raise ZernioStop(text)
                raise ZernioError(text)
            if state == "published":
                return "SEND_TO_USER_INBOX" if draft else "PUBLISH_COMPLETE"
            if time.monotonic() > deadline:
                self.logger(f"Zernio vẫn đang xử lý bài {post_id}; TikTok có thể cần thêm vài phút.")
                return "PROCESSING"
            if cancel_event is not None and cancel_event.wait(10):
                raise InterruptedError("Stopped by user.")
            if cancel_event is None:
                time.sleep(10)
            post = self.api.post(post_id)


def post_status(publish_id: str) -> str:
    """TikTok-style status of a post sent through Zernio (for the library's refresh)."""
    client_settings = load_settings()
    api = ZernioApi(str(client_settings.get("api_key", "")))
    post = api.post(publish_id[len(ID_PREFIX):])
    entry = _tiktok_entry(post)
    state = str(entry.get("status") or post.get("status") or "")
    if state == "published":
        draft = bool((entry.get("platformSpecificData") or {}).get("isDraft"))
        return "SEND_TO_USER_INBOX" if draft else "PUBLISH_COMPLETE"
    if state == "failed" or post.get("status") in ("failed", "cancelled"):
        return "FAILED"
    if post.get("status") == "scheduled":
        return "SCHEDULED"
    return "PROCESSING"
