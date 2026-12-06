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

import hashlib
import json
import random
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from .paths import APP_DIR

try:
    from google.auth.exceptions import TransportError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload
except ImportError:  # Reported with a friendly error when the uploader is used.
    build = None  # type: ignore[assignment]


PACKAGE_ROOT = APP_DIR
TOKENS_DIR = PACKAGE_ROOT / "youtube_tokens"
ACCOUNTS_PATH = PACKAGE_ROOT / "youtube_accounts.json"
# Token of the single-account version; it becomes the first saved account.
LEGACY_TOKEN_PATH = PACKAGE_ROOT / "youtube_token.json"
LEGACY_ID = "legacy"
SETTINGS_PATH = PACKAGE_ROOT / "youtube_upload.settings.json"
HISTORY_PATH = PACKAGE_ROOT / "youtube_upload.history.json"
# OAuth client JSON files (one per Google Cloud project = its own daily quota) with a note.
CLIENTS_PATH = PACKAGE_ROOT / "youtube_clients.json"
# Default quota 10,000 units/day, an upload costs ~1,600.
UPLOADS_PER_DAY = 6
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
# Video language (snippet.defaultLanguage + defaultAudioLanguage); native names, no translation needed.
NO_LANGUAGE = "(không đặt)"
VIDEO_LANGUAGES = {
    "": NO_LANGUAGE,
    "vi": "Tiếng Việt (vi)",
    "en": "English (en)",
    "es": "Español (es)",
    "es-419": "Español Latinoamérica (es-419)",
    "pt": "Português (pt)",
    "pt-BR": "Português Brasil (pt-BR)",
    "fr": "Français (fr)",
    "de": "Deutsch (de)",
    "it": "Italiano (it)",
    "ru": "Русский (ru)",
    "id": "Bahasa Indonesia (id)",
    "ms": "Bahasa Melayu (ms)",
    "fil": "Filipino (fil)",
    "th": "ไทย (th)",
    "ja": "日本語 (ja)",
    "ko": "한국어 (ko)",
    "zh-CN": "中文简体 (zh-CN)",
    "zh-TW": "中文繁體 (zh-TW)",
    "hi": "हिन्दी (hi)",
    "ar": "العربية (ar)",
    "tr": "Türkçe (tr)",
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
    # Image prompt written by Gemini with the metadata; used by "Tạo thumbnail AI".
    thumbnail_prompt: str = ""
    selected: bool = True
    status: str = "-"
    video_id: str = ""
    # RFC 3339 publish time of this video (batch schedule); empty = publish as set.
    publish_at: str = ""
    # X (Twitter): post text (empty = title + hashtags), id of the post once done.
    x_text: str = ""
    x_post_id: str = ""
    x_status: str = "-"
    # TikTok: id of the draft sent to the TikTok inbox.
    tiktok_publish_id: str = ""
    tiktok_status: str = "-"
    # Facebook Page (through Zernio): id of the Zernio post once sent.
    fb_post_id: str = ""
    fb_status: str = "-"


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
    # OAuth client used last (each Google Cloud project has its own daily quota).
    client_secret: str = ""

    @property
    def token_path(self) -> Path:
        """Token of the first login (before one token per project)."""
        return TOKENS_DIR / f"{self.channel_id}.json"

    def token_for(self, client: "OAuthClient | None") -> Path:
        """A Google token only works with the project that issued it: one per channel + project."""
        if client is None or not client.key:
            return self.token_path
        path = TOKENS_DIR / f"{self.channel_id}__{client.key}.json"
        legacy = self.token_path
        if not path.is_file() and legacy.is_file() and same_client(self.client_secret, client.path):
            legacy.replace(path)  # the old single token belongs to the project it was made with
        return path

    def has_token(self, client: "OAuthClient | None") -> bool:
        return self.token_for(client).is_file()

    def label(self) -> str:
        return f"{self.channel} — {self.note}" if self.note else self.channel


@dataclass
class OAuthClient:
    path: str
    note: str = ""

    @property
    def client_id(self) -> str:
        try:
            data = json.loads(Path(self.path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ""
        if not isinstance(data, dict):
            return ""
        section = data.get("installed") or data.get("web") or {}
        return str(section.get("client_id", "")) if isinstance(section, dict) else ""

    @property
    def key(self) -> str:
        client_id = self.client_id
        return hashlib.sha1(client_id.encode()).hexdigest()[:10] if client_id else ""

    @property
    def project(self) -> str:
        """Project number at the start of the client id (601216102522-...)."""
        return self.client_id.split("-", 1)[0]

    def label(self) -> str:
        name = self.note or Path(self.path).stem
        used = uploads_today(self.client_id)
        return f"{name} · project {self.project or '?'} · hôm nay {used}/{UPLOADS_PER_DAY} video"


def same_client(path_a: str, path_b: str) -> bool:
    if not path_a or not path_b:
        return False
    a, b = OAuthClient(path_a).client_id, OAuthClient(path_b).client_id
    return bool(a) and a == b


def load_clients(extra_paths: list[str] | None = None) -> list[OAuthClient]:
    """Saved projects, plus the JSON files already used before the list existed."""
    try:
        raw = json.loads(CLIENTS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = []
    clients = [
        OAuthClient(str(item.get("path", "")), str(item.get("note", "")))
        for item in raw if isinstance(item, dict) and item.get("path")
    ] if isinstance(raw, list) else []
    known = {c.client_id for c in clients if c.client_id}
    added = False
    for path in extra_paths or []:
        client = OAuthClient(path.strip().strip('"'))
        if client.client_id and client.client_id not in known:
            clients.append(client)
            known.add(client.client_id)
            added = True
    if added:
        save_clients(clients)
    return clients


def save_clients(clients: list[OAuthClient]) -> None:
    write_json(CLIENTS_PATH, [{"path": c.path, "note": c.note} for c in clients])


def _pacific() -> Any:
    """YouTube quota resets at midnight Pacific time."""
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo("America/Los_Angeles")
    except Exception:  # no tz database on this Windows: standard time is close enough
        return timezone(timedelta(hours=-8))


def uploads_today(client_id: str) -> int:
    """Videos this tool uploaded with the project since the last quota reset."""
    if not client_id:
        return 0
    zone = _pacific()
    today = datetime.now(zone).date().isoformat()
    count = 0
    for entry in load_history().values():
        if not isinstance(entry, dict) or entry.get("client_id") != client_id:
            continue
        try:
            when = datetime.fromisoformat(str(entry.get("uploaded_at", ""))).astimezone(zone)
        except ValueError:
            continue
        count += when.date().isoformat() == today
    return count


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
        old_token = uploader.token_path
        old_id = account.channel_id
        account.channel_id = uploader.channel_id
        new_token = old_token.with_name(old_token.name.replace(old_id, account.channel_id, 1))
        if old_token.is_file() and old_token != new_token:
            old_token.replace(new_token)
        uploader.token_path = new_token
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
    client = OAuthClient(str(client_secret))
    target = account.token_for(client)
    account.client_secret = str(client_secret)
    uploader.token_path.replace(target)
    uploader.token_path = target
    sync_account(account, uploader, accounts)
    return account, uploader


def remove_account(account: Account, accounts: list[Account]) -> None:
    account.token_path.unlink(missing_ok=True)
    for token in TOKENS_DIR.glob(f"{account.channel_id}__*.json"):
        token.unlink(missing_ok=True)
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
    path: Path,
    video_id: str,
    title: str,
    channel: str,
    channel_id: str = "",
    publish_at: str = "",
    client_id: str = "",
) -> None:
    history = load_history()
    history[file_key(path)] = {
        "video_id": video_id,
        "title": title,
        "channel": channel,
        "channel_id": channel_id,
        "publish_at": publish_at,
        "client_id": client_id,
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
            except TransportError as exc:
                raise OSError(f"Không kết nối được tới Google: {exc}") from None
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
                self.set_thumbnail(video_id, item.thumbnail, wait_for_processing=True, cancel_event=cancel_event)
            except Exception as exc:
                warnings.append("thumbnail: " + (self._explain(exc) if isinstance(exc, HttpError) else str(exc)))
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

    def set_thumbnail(
        self,
        video_id: str,
        image_path: Path,
        *,
        wait_for_processing: bool = False,
        cancel_event: threading.Event | None = None,
    ) -> None:
        """Set a video's custom thumbnail; Shorts require completed processing first."""
        if wait_for_processing:
            deadline = time.monotonic() + 15 * 60
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("Stopped by user.")
                response = self.service.videos().list(
                    part="processingDetails", id=video_id
                ).execute()
                videos = response.get("items") or []
                if not videos:
                    raise RuntimeError(f"Không tìm thấy video {video_id} để kiểm tra trạng thái xử lý.")
                status = str(videos[0].get("processingDetails", {}).get("processingStatus", ""))
                if status == "succeeded":
                    break
                if status == "failed":
                    raise RuntimeError("YouTube báo xử lý video thất bại; chưa thể đặt thumbnail.")
                if time.monotonic() >= deadline:
                    raise TimeoutError("Video vẫn đang được YouTube xử lý sau 15 phút.")
                if cancel_event is not None:
                    if cancel_event.wait(10):
                        raise InterruptedError("Stopped by user.")
                else:
                    time.sleep(10)
        self.service.thumbnails().set(
            videoId=video_id, media_body=MediaFileUpload(str(image_path), mimetype="image/jpeg")
        ).execute()

    def video_metadata(self, video_id: str) -> tuple[str, str]:
        """Return the current title and description stored on the selected channel."""
        response = self.service.videos().list(part="snippet", id=video_id).execute()
        videos = response.get("items") or []
        if not videos:
            raise RuntimeError(f"Không tìm thấy video {video_id} trên kênh đã chọn.")
        snippet = videos[0].get("snippet", {})
        return str(snippet.get("title", "")), str(snippet.get("description", ""))

    def channel_videos(self) -> list[dict[str, Any]]:
        """List videos on the authenticated channel, newest first."""
        channels = self.service.channels().list(part="contentDetails", mine=True).execute().get("items") or []
        if not channels:
            raise RuntimeError("Không tìm thấy kênh YouTube đang đăng nhập.")
        uploads_id = channels[0].get("contentDetails", {}).get("relatedPlaylists", {}).get("uploads", "")
        if not uploads_id:
            raise RuntimeError("Không lấy được playlist video đã tải lên của kênh.")
        ids: list[str] = []
        token = None
        while True:
            page = self.service.playlistItems().list(
                part="contentDetails", playlistId=uploads_id, maxResults=50, pageToken=token
            ).execute()
            ids.extend(
                str(row.get("contentDetails", {}).get("videoId", ""))
                for row in page.get("items", [])
                if row.get("contentDetails", {}).get("videoId")
            )
            token = page.get("nextPageToken")
            if not token:
                break
        # Scheduled/private uploads can be missing from the uploads playlist on some
        # channels. Include the authenticated channel's own search results as well.
        token = None
        while True:
            page = self.service.search().list(
                part="id", forMine=True, type="video", order="date", maxResults=50, pageToken=token
            ).execute()
            ids.extend(
                str(row.get("id", {}).get("videoId", ""))
                for row in page.get("items", [])
                if row.get("id", {}).get("videoId")
            )
            token = page.get("nextPageToken")
            if not token:
                break
        ids = list(dict.fromkeys(ids))
        videos: list[dict[str, Any]] = []
        for start in range(0, len(ids), 50):
            page = self.service.videos().list(
                part="snippet,fileDetails,status", id=",".join(ids[start : start + 50])
            ).execute()
            for row in page.get("items", []):
                snippet = row.get("snippet", {})
                status = row.get("status", {})
                streams = row.get("fileDetails", {}).get("videoStreams", [])
                width = max((int(stream.get("width", 0) or 0) for stream in streams), default=0)
                height = max((int(stream.get("height", 0) or 0) for stream in streams), default=0)
                thumbs = snippet.get("thumbnails", {})
                thumb = thumbs.get("high") or thumbs.get("medium") or thumbs.get("default") or {}
                videos.append({
                    "video_id": str(row.get("id", "")),
                    "title": str(snippet.get("title", "")),
                    "description": str(snippet.get("description", "")),
                    "published_at": str(status.get("publishAt") or snippet.get("publishedAt", "")),
                    "vertical": height > width > 0,
                    "thumbnail_url": str(thumb.get("url", "")),
                    "privacy_status": str(status.get("privacyStatus", "")),
                    "scheduled": bool(status.get("publishAt")),
                })
        return videos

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
