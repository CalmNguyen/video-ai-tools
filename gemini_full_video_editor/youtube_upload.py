"""Batch upload to YouTube with the YouTube Data API v3 (private by default).

Setup once (free):
    1. https://console.cloud.google.com -> create a project -> enable "YouTube Data API v3".
    2. "OAuth consent screen": External, add your Google account as a test user.
    3. "Credentials" -> Create credentials -> OAuth client ID -> Desktop app -> download JSON.
    4. In the upload window pick that JSON and "Thêm tài khoản": log in once in the browser.
       Every channel gets its own token in youtube_tokens/ plus a note, so switching
       channels is just picking it from the list.

Install:
    pip install -U google-api-python-client google-auth-oauthlib google-auth-httplib2

Quota: a new project has 10,000 units/day and one upload costs about 1,600, so roughly
6 videos per day unless Google raises the quota.
"""

from __future__ import annotations

import json
import random
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

try:
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload
except ImportError:  # Reported with a friendly error when the uploader is used.
    build = None  # type: ignore[assignment]


PACKAGE_ROOT = Path(__file__).resolve().parents[1]
TOKENS_DIR = PACKAGE_ROOT / "youtube_tokens"
ACCOUNTS_PATH = PACKAGE_ROOT / "youtube_accounts.json"
# Token of the single-account version; it becomes the first saved account.
LEGACY_TOKEN_PATH = PACKAGE_ROOT / "youtube_token.json"
LEGACY_ID = "legacy"
SETTINGS_PATH = PACKAGE_ROOT / "youtube_upload.settings.json"
HISTORY_PATH = PACKAGE_ROOT / "youtube_upload.history.json"
SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    # Playlists and custom thumbnails.
    "https://www.googleapis.com/auth/youtube",
]
CHUNK_SIZE = 8 * 1024 * 1024
MAX_RETRIES = 6
RETRY_STATUS = {500, 502, 503, 504}

PRIVACY = {
    "private": "Riêng tư (private)",
    "unlisted": "Không công khai (unlisted)",
    "public": "Công khai (public)",
}
CATEGORIES = {
    "22": "Con người & Blog",
    "27": "Giáo dục",
    "28": "Khoa học & Công nghệ",
    "24": "Giải trí",
    "26": "Hướng dẫn & Phong cách",
    "10": "Âm nhạc",
    "20": "Trò chơi",
    "25": "Tin tức & Chính trị",
    "1": "Phim & Hoạt hình",
}
TITLE_LIMIT = 100
DESCRIPTION_LIMIT_BYTES = 5000
TAGS_LIMIT = 500


def ensure_dependencies() -> None:
    if build is None:
        raise RuntimeError(
            "Thiếu thư viện YouTube API. Chạy:\n"
            "python -m pip install -U google-api-python-client google-auth-oauthlib google-auth-httplib2"
        )


# ---------- metadata cleanup (the API rejects < > and over-long fields) ----------
def clean_title(title: str) -> str:
    text = " ".join(title.replace("<", "").replace(">", "").split())
    return text[:TITLE_LIMIT].strip()


def clean_description(description: str) -> str:
    text = description.replace("<", "").replace(">", "").strip()
    raw = text.encode("utf-8")
    if len(raw) <= DESCRIPTION_LIMIT_BYTES:
        return text
    return raw[:DESCRIPTION_LIMIT_BYTES].decode("utf-8", errors="ignore").rstrip()


def clean_tags(tags: list[str]) -> list[str]:
    """YouTube counts tag length + separators (+2 for tags with spaces) up to 500."""
    result: list[str] = []
    total = 0
    for tag in tags:
        tag = " ".join(tag.replace("<", "").replace(">", "").replace(",", " ").split()).lstrip("#")
        if not tag or tag.lower() in (t.lower() for t in result):
            continue
        cost = len(tag) + (2 if " " in tag else 0) + (1 if result else 0)
        if total + cost > TAGS_LIMIT:
            break
        result.append(tag)
        total += cost
    return result


@dataclass
class UploadItem:
    path: Path
    title: str
    description: str = ""
    tags: list[str] = field(default_factory=list)
    thumbnail: Path | None = None
    selected: bool = True
    status: str = "-"
    video_id: str = ""
    # RFC 3339 publish time of this video (batch schedule); empty = publish as set.
    publish_at: str = ""


@dataclass(frozen=True)
class UploadOptions:
    privacy: str = "private"
    category_id: str = "22"
    made_for_kids: bool = False
    notify_subscribers: bool = False
    playlist_id: str = ""
    language: str = ""
    # RFC 3339 time; YouTube publishes the private video at that moment.
    publish_at: str = ""


def write_json(path: Path, data: Any) -> None:
    """Write via a temp file so a reader never sees a half-written file."""
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)


# ---------- saved accounts: one token per channel, with a note ----------
@dataclass
class Account:
    channel_id: str
    channel: str
    note: str = ""
    # OAuth client used to log in (each Google Cloud project has its own daily quota).
    client_secret: str = ""

    @property
    def token_path(self) -> Path:
        return TOKENS_DIR / f"{self.channel_id}.json"

    def label(self) -> str:
        return f"{self.channel} — {self.note}" if self.note else self.channel


def load_accounts() -> list[Account]:
    try:
        raw = json.loads(ACCOUNTS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = []
    accounts = [
        Account(
            str(item.get("channel_id", "")),
            str(item.get("channel", "")),
            str(item.get("note", "")),
            str(item.get("client_secret", "")),
        )
        for item in raw if isinstance(item, dict) and item.get("channel_id")
    ] if isinstance(raw, list) else []
    if not accounts and LEGACY_TOKEN_PATH.is_file():
        legacy = Account(LEGACY_ID, "Tài khoản đã đăng nhập trước đây")
        TOKENS_DIR.mkdir(parents=True, exist_ok=True)
        LEGACY_TOKEN_PATH.replace(legacy.token_path)
        accounts = [legacy]
        save_accounts(accounts)
    return accounts


def save_accounts(accounts: list[Account]) -> None:
    write_json(
        ACCOUNTS_PATH,
        [
            {"channel_id": a.channel_id, "channel": a.channel, "note": a.note, "client_secret": a.client_secret}
            for a in accounts
        ],
    )


def sync_account(account: Account, uploader: "YouTubeUploader", accounts: list[Account]) -> Account:
    """After a login: store the real channel id/name (the legacy token had neither)."""
    if uploader.channel_id and uploader.channel_id != account.channel_id:
        duplicate = next((a for a in accounts if a.channel_id == uploader.channel_id and a is not account), None)
        old_token = account.token_path
        account.channel_id = uploader.channel_id
        if old_token.is_file():
            old_token.replace(account.token_path)
        uploader.token_path = account.token_path
        if duplicate:
            account.note = account.note or duplicate.note
            accounts.remove(duplicate)
    account.channel = uploader.channel_title or account.channel
    save_accounts(accounts)
    return account


def add_account(client_secret: Path, accounts: list[Account], logger: Callable[[str], None]) -> tuple[Account, "YouTubeUploader"]:
    """Browser login for a new channel (or a fresh token for one already saved)."""
    TOKENS_DIR.mkdir(parents=True, exist_ok=True)
    uploader = YouTubeUploader(client_secret, logger, TOKENS_DIR / "_new.json")
    uploader.token_path.unlink(missing_ok=True)
    uploader.authorize(interactive=True)
    account = next((a for a in accounts if a.channel_id == uploader.channel_id), None)
    if account is None:
        account = Account(uploader.channel_id, uploader.channel_title)
        accounts.append(account)
    account.client_secret = str(client_secret)
    uploader.token_path.replace(account.token_path)
    uploader.token_path = account.token_path
    sync_account(account, uploader, accounts)
    return account, uploader


def remove_account(account: Account, accounts: list[Account]) -> None:
    account.token_path.unlink(missing_ok=True)
    if account in accounts:
        accounts.remove(account)
    save_accounts(accounts)


# ---------- history: avoid uploading the same file twice ----------
def load_history() -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def file_key(path: Path) -> str:
    try:
        stat = path.stat()
        return f"{path.resolve()}|{stat.st_size}"
    except OSError:
        return str(path)


def remember_upload(
    path: Path, video_id: str, title: str, channel: str, channel_id: str = "", publish_at: str = ""
) -> None:
    history = load_history()
    history[file_key(path)] = {
        "video_id": video_id,
        "title": title,
        "channel": channel,
        "channel_id": channel_id,
        "publish_at": publish_at,
        "uploaded_at": datetime.now().isoformat(timespec="seconds"),
    }
    write_json(HISTORY_PATH, history)


def studio_url(video_id: str) -> str:
    return f"https://studio.youtube.com/video/{video_id}/edit"


class YouTubeUploader:
    def __init__(
        self,
        client_secret: Path,
        logger: Callable[[str], None] | None = None,
        token_path: Path | None = None,
    ):
        ensure_dependencies()
        self.client_secret = client_secret
        self.logger = logger or (lambda _message: None)
        self.token_path = token_path or TOKENS_DIR / "_new.json"
        self.service: Any = None
        self.channel_title = ""
        self.channel_id = ""

    # ---------- auth ----------
    def authorize(self, interactive: bool = True) -> str:
        """Log in (browser on first use) and return the channel name."""
        creds = None
        if self.token_path.is_file():
            try:
                creds = Credentials.from_authorized_user_file(str(self.token_path), SCOPES)
            except (OSError, ValueError):
                creds = None
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
            except Exception:
                creds = None
        if not creds or not creds.valid:
            if not interactive:
                raise RuntimeError("Chưa đăng nhập YouTube.")
            if not self.client_secret.is_file():
                raise RuntimeError("Chọn file OAuth client (JSON tải từ Google Cloud) trước.")
            self.logger("Mở trình duyệt để đăng nhập Google...")
            flow = InstalledAppFlow.from_client_secrets_file(str(self.client_secret), SCOPES)
            creds = flow.run_local_server(port=0, open_browser=True, prompt="consent")
        self.token_path.parent.mkdir(parents=True, exist_ok=True)
        self.token_path.write_text(creds.to_json(), encoding="utf-8")
        self.service = build("youtube", "v3", credentials=creds, cache_discovery=False)
        response = self.service.channels().list(part="snippet", mine=True).execute()
        channels = response.get("items") or []
        if not channels:
            raise RuntimeError("Tài khoản này chưa có kênh YouTube.")
        self.channel_title = str(channels[0]["snippet"]["title"])
        self.channel_id = str(channels[0]["id"])
        return self.channel_title

    def playlists(self) -> list[tuple[str, str]]:
        result: list[tuple[str, str]] = []
        token = None
        while True:
            response = (
                self.service.playlists()
                .list(part="snippet", mine=True, maxResults=50, pageToken=token)
                .execute()
            )
            result += [(item["id"], item["snippet"]["title"]) for item in response.get("items", [])]
            token = response.get("nextPageToken")
            if not token:
                return result

    # ---------- upload ----------
    def upload(
        self,
        item: UploadItem,
        options: UploadOptions,
        on_progress: Callable[[float], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[str, list[str]]:
        """Upload one video. Returns (video id, warnings for thumbnail/playlist)."""
        snippet: dict[str, Any] = {
            "title": clean_title(item.title) or clean_title(item.path.stem),
            "description": clean_description(item.description),
            "tags": clean_tags(item.tags),
            "categoryId": options.category_id,
        }
        if options.language:
            snippet["defaultLanguage"] = options.language
            snippet["defaultAudioLanguage"] = options.language
        status: dict[str, Any] = {
            "privacyStatus": options.privacy,
            "selfDeclaredMadeForKids": options.made_for_kids,
        }
        publish_at = item.publish_at or options.publish_at
        if publish_at:
            # Scheduling only works on private videos.
            status["privacyStatus"] = "private"
            status["publishAt"] = publish_at
        media = MediaFileUpload(str(item.path), chunksize=CHUNK_SIZE, resumable=True, mimetype="video/*")
        request = self.service.videos().insert(
            part="snippet,status",
            body={"snippet": snippet, "status": status},
            media_body=media,
            notifySubscribers=options.notify_subscribers,
        )
        response = None
        retries = 0
        while response is None:
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("Stopped by user.")
            try:
                progress, response = request.next_chunk()
                retries = 0
                if progress is not None and on_progress:
                    on_progress(progress.progress())
            except HttpError as exc:
                if exc.resp.status not in RETRY_STATUS or retries >= MAX_RETRIES:
                    raise RuntimeError(self._explain(exc)) from None
                retries += 1
                self._backoff(retries, cancel_event)
            except (ConnectionError, TimeoutError, OSError):
                if retries >= MAX_RETRIES:
                    raise
                retries += 1
                self._backoff(retries, cancel_event)
        video_id = str(response["id"])
        if on_progress:
            on_progress(1.0)
        warnings: list[str] = []
        if item.thumbnail and item.thumbnail.is_file():
            try:
                self.service.thumbnails().set(
                    videoId=video_id, media_body=MediaFileUpload(str(item.thumbnail))
                ).execute()
            except HttpError as exc:
                warnings.append("thumbnail: " + self._explain(exc))
        if options.playlist_id:
            try:
                self.service.playlistItems().insert(
                    part="snippet",
                    body={
                        "snippet": {
                            "playlistId": options.playlist_id,
                            "resourceId": {"kind": "youtube#video", "videoId": video_id},
                        }
                    },
                ).execute()
            except HttpError as exc:
                warnings.append("playlist: " + self._explain(exc))
        return video_id, warnings

    @staticmethod
    def _backoff(attempt: int, cancel_event: threading.Event | None) -> None:
        delay = min(60.0, (2 ** attempt) + random.random())
        if cancel_event is not None:
            if cancel_event.wait(delay):
                raise InterruptedError("Stopped by user.")
        else:
            time.sleep(delay)

    @staticmethod
    def _explain(exc: Any) -> str:
        try:
            payload = json.loads(exc.content.decode("utf-8"))
            error = payload.get("error", {})
            reason = (error.get("errors") or [{}])[0].get("reason", "")
            message = error.get("message", "")
        except Exception:
            reason, message = "", str(exc)
        hints = {
            "quotaExceeded": "Hết quota YouTube API hôm nay (khoảng 6 video/ngày). Thử lại ngày mai.",
            "uploadLimitExceeded": "Kênh đã chạm giới hạn số video upload trong ngày.",
            "forbidden": "Tài khoản không có quyền (kiểm tra test user trong OAuth consent screen).",
            "invalidTitle": "Title không hợp lệ.",
            "invalidDescription": "Description không hợp lệ.",
            "invalidTags": "Tags không hợp lệ.",
        }
        if reason in hints:
            return hints[reason]
        if "custom thumbnail" in message.lower() or reason == "forbidden":
            return message or "Kênh chưa xác minh để đặt thumbnail riêng."
        return f"{reason or 'HTTP ' + str(getattr(exc.resp, 'status', '?'))}: {message}".strip()
