"""Send videos to TikTok as drafts (Content Posting API, "Upload to TikTok"): the video
lands in the creator's TikTok inbox, they open the notification in the TikTok app, add the
caption and post. Login is TikTok Login Kit for Desktop (PKCE, browser on 127.0.0.1).

Setup once (developers.tiktok.com, see TIKTOK_GUIDE): products Login Kit + Content Posting
API, scopes user.info.basic + video.upload, Desktop redirect URI REDIRECT_URI; while the app
is in Sandbox the TikTok account must be added under Sandbox settings → Target users.
"""

from __future__ import annotations

import hashlib
import http.server
import json
import secrets
import threading
import time
import urllib.parse
import webbrowser
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .youtube_upload import PACKAGE_ROOT, file_key, write_json

try:
    import requests
except ImportError:  # Reported when TikTok is used.
    requests = None  # type: ignore[assignment]


APP_PATH = PACKAGE_ROOT / "tiktok_app.local.json"
ACCOUNTS_PATH = PACKAGE_ROOT / "tiktok_accounts.json"
TOKENS_DIR = PACKAGE_ROOT / "tiktok_tokens"
HISTORY_PATH = PACKAGE_ROOT / "tiktok_upload.history.json"
API = "https://open.tiktokapis.com/v2"
AUTHORIZE_URL = "https://www.tiktok.com/v2/auth/authorize/"
TOKEN_URL = f"{API}/oauth/token/"
CALLBACK_PORT = 8765
# Must match the Desktop redirect URI in the app exactly (trailing slash included).
REDIRECT_URI = f"http://127.0.0.1:{CALLBACK_PORT}/callback/"
SCOPES = "user.info.basic,video.upload"
TIMEOUT = 120
LOGIN_TIMEOUT_SECONDS = 300
# Chunks are 5-64 MB, the last one takes the remainder (up to 128 MB); up to 64 MB goes in one.
SINGLE_CHUNK_MAX = 64 * 1024 * 1024
CHUNK_SIZE = 32 * 1024 * 1024
MAX_SECONDS = 10 * 60
MIN_SIDE = 360
# The init endpoint allows 6 calls a minute per user.
INIT_INTERVAL_SECONDS = 11
# At most 5 drafts can wait in the inbox within 24 hours.
PENDING_LIMIT = 5
STATUS_TIMEOUT_SECONDS = 15 * 60
MIME_TYPES = {".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm"}

TIKTOK_GUIDE = f"""Cài đặt TikTok (làm 1 lần):

1. Vào https://developers.tiktok.com → Manage apps → chọn app (vd TTS For Free).
   Đang thử thì dùng bản Sandbox; lên Production cần TikTok duyệt app.
2. Products: cần Login Kit + Content Posting API ("Upload to TikTok" bật sẵn = gửi draft).
   KHÔNG cần bật Direct Post, KHÔNG cần Verify domains (tool gửi file trực tiếp).
3. Login Kit → Redirect URI → tab Desktop: {REDIRECT_URI}
   (phải giống y hệt, kể cả dấu / ở cuối).
4. Scopes: chỉ cần user.info.basic và video.upload.
   Các scope khác (video.list, video.manage, user.info.profile, minis...) không cần;
   thêm nhiều scope sẽ phải giải trình lúc xin duyệt Production.
5. Sandbox settings → Target users → Add account: thêm đúng tài khoản TikTok sẽ nhận draft.
   Sandbox chỉ đăng nhập được bằng các tài khoản trong danh sách này.
6. Bấm Apply changes (Sandbox) / Save.
7. Tab Credentials: copy Client key và Client secret (Sandbox và Production có key riêng) → dán bên dưới → Lưu.
8. Bấm "Thêm tài khoản TikTok..." → trình duyệt mở TikTok → đăng nhập → Authorize.

Cách dùng:
• Mỗi video lên TikTok thành bản nháp trong hộp thư (Inbox) của app TikTok.
  Mở app TikTok → thông báo "video đã sẵn sàng" → chỉnh, viết caption → Đăng.
• API draft KHÔNG nhận caption: copy title/hashtag bằng nút Copy text rồi dán trong app.
• Tối đa {PENDING_LIMIT} draft chờ đăng trong 24 giờ (giới hạn của TikTok); đăng/xóa bớt draft để gửi tiếp.
• Video tối đa 10 phút, cạnh nhỏ nhất ≥ {MIN_SIDE}px, 23–60 fps, MP4/H.264 là tốt nhất.
• Client key/secret lưu trong tiktok_app.local.json, token trong tiktok_tokens/ (không đưa lên git)."""


# ---------- app credentials ----------
def load_app() -> tuple[str, str]:
    try:
        data = json.loads(APP_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "", ""
    return str(data.get("client_key", "")).strip(), str(data.get("client_secret", "")).strip()


def save_app(client_key: str, client_secret: str) -> None:
    write_json(APP_PATH, {"client_key": client_key.strip(), "client_secret": client_secret.strip()})


# ---------- accounts ----------
@dataclass
class TikTokAccount:
    open_id: str
    display_name: str
    note: str = ""

    @property
    def token_path(self) -> Path:
        return TOKENS_DIR / f"{self.open_id}.json"

    def label(self) -> str:
        return f"{self.display_name} — {self.note}" if self.note else self.display_name


def load_accounts() -> list[TikTokAccount]:
    try:
        raw = json.loads(ACCOUNTS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    return [
        TikTokAccount(str(i.get("open_id", "")), str(i.get("display_name", "")), str(i.get("note", "")))
        for i in raw
        if isinstance(i, dict) and i.get("open_id")
    ]


def save_accounts(accounts: list[TikTokAccount]) -> None:
    write_json(
        ACCOUNTS_PATH,
        [{"open_id": a.open_id, "display_name": a.display_name, "note": a.note} for a in accounts],
    )


def remove_account(account: TikTokAccount, accounts: list[TikTokAccount]) -> None:
    account.token_path.unlink(missing_ok=True)
    if account in accounts:
        accounts.remove(account)
    save_accounts(accounts)


# ---------- history ----------
def load_history() -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def remember_draft(path: Path, publish_id: str, account: str, status: str) -> None:
    history = load_history()
    history[file_key(path)] = {
        "publish_id": publish_id,
        "account": account,
        "status": status,
        "sent_at": datetime.now().isoformat(timespec="seconds"),
    }
    write_json(HISTORY_PATH, history)


def sent_last_day(open_id_name: str) -> int:
    """Drafts this tool sent to the account in the last 24 hours (TikTok allows 5 pending)."""
    since = time.time() - 24 * 3600
    count = 0
    for entry in load_history().values():
        if not isinstance(entry, dict) or entry.get("account") != open_id_name:
            continue
        try:
            when = datetime.fromisoformat(str(entry.get("sent_at", ""))).timestamp()
        except ValueError:
            continue
        count += when >= since
    return count


def refresh_history(
    logger: Callable[[str], None], cancel_event: threading.Event | None = None
) -> tuple[int, int, list[str]]:
    """Ask TikTok again about every draft not known as posted (the creator posts it later
    in the app). Returns (checked, newly posted, errors)."""
    history = load_history()
    accounts = {account.open_id: account for account in load_accounts()}
    waiting: dict[str, list[str]] = {}
    for key, entry in history.items():
        if isinstance(entry, dict) and entry.get("publish_id") and entry.get("status") != "PUBLISH_COMPLETE":
            waiting.setdefault(str(entry.get("account", "")), []).append(key)
    checked = posted = 0
    errors: list[str] = []
    changed: dict[str, str] = {}
    for open_id, keys in waiting.items():
        if open_id.startswith("zernio:"):
            # Posted through Zernio: its own API knows the state, no TikTok app involved.
            from . import zernio_upload

            for key in keys:
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("Stopped by user.")
                try:
                    status = zernio_upload.post_status(str(history[key]["publish_id"]))
                except Exception as exc:
                    errors.append(f"Zernio: {str(exc).splitlines()[0]}")
                    break
                checked += 1
                if status != history[key].get("status"):
                    posted += status == "PUBLISH_COMPLETE"
                    changed[key] = status
            continue
        account = accounts.get(open_id)
        if account is None:
            errors.append(f"{len(keys)} draft của tài khoản TikTok đã xóa khỏi tool, bỏ qua.")
            continue
        try:
            client = TikTokClient(logger, account)
            client.connect()
        except Exception as exc:
            errors.append(f"{account.display_name}: {exc}")
            continue
        for key in keys:
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("Stopped by user.")
            try:
                status = str(client.fetch_status(str(history[key]["publish_id"])).get("status", ""))
            except TikTokLimitError as exc:
                errors.append(f"{account.display_name}: {exc}")
                break
            except TikTokError as exc:
                errors.append(str(exc).splitlines()[0])
                continue
            checked += 1
            if status and status != history[key].get("status"):
                posted += status == "PUBLISH_COMPLETE"
                changed[key] = status
            # The status endpoint allows 30 calls a minute per user.
            time.sleep(2.1)
    if changed:
        # Re-read: the upload window may have sent new drafts meanwhile.
        fresh = load_history()
        for key, status in changed.items():
            if isinstance(fresh.get(key), dict):
                fresh[key]["status"] = status
        write_json(HISTORY_PATH, fresh)
    return checked, posted, errors


def check_video(path: Path) -> str:
    """Why TikTok would refuse the file ('' when it looks fine)."""
    from .media_utils import probe_media

    if path.suffix.lower() not in MIME_TYPES:
        return "TikTok chỉ nhận MP4, MOV, WebM."
    try:
        info = probe_media(path)
    except Exception as exc:
        return f"Không đọc được video: {exc}"
    if info.duration > MAX_SECONDS:
        return f"Video dài {info.duration / 60:.1f} phút, TikTok API nhận tối đa 10 phút."
    if info.width and min(info.width, info.height) < MIN_SIDE:
        return f"Khung hình {info.width}x{info.height} nhỏ quá (cạnh nhỏ nhất phải ≥ {MIN_SIDE}px)."
    return ""


# ---------- API ----------
class TikTokError(RuntimeError):
    pass


class TikTokLimitError(TikTokError):
    """Every following draft would fail the same way (pending limit, banned, token)."""


HINTS = {
    "access_token_invalid": "Token TikTok hết hạn hoặc bị thu hồi — Thêm tài khoản TikTok lại.",
    "scope_not_authorized": "Tài khoản chưa cấp quyền video.upload — thêm scope video.upload cho app rồi Thêm tài khoản TikTok lại.",
    "spam_risk_too_many_pending_share": f"Đã có {PENDING_LIMIT} draft chờ đăng trong 24 giờ. Mở app TikTok đăng/xóa bớt draft rồi gửi tiếp.",
    "spam_risk_user_banned_from_posting": "Tài khoản TikTok đang bị cấm đăng bài.",
    "rate_limit_exceeded": "TikTok giới hạn tốc độ, thử lại sau ít phút.",
    "invalid_param": "Thông số gửi lên không hợp lệ (kiểm tra kích thước file / định dạng).",
    "unaudited_client_can_only_post_to_private_accounts": "App chưa được TikTok duyệt.",
}
STOP_CODES = {
    "spam_risk_too_many_pending_share", "spam_risk_user_banned_from_posting",
    "access_token_invalid", "scope_not_authorized",
}


def _api_check(response: Any, what: str) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    error = payload.get("error") if isinstance(payload, dict) else None
    code = error.get("code", "") if isinstance(error, dict) else ""
    if response.status_code < 400 and code in ("", "ok"):
        return payload.get("data") or {}
    message = error.get("message", "") if isinstance(error, dict) else response.text[:300]
    hint = HINTS.get(code, "")
    text = f"TikTok {what} lỗi {response.status_code} {code}: {message}" + (f"\n{hint}" if hint else "")
    raise (TikTokLimitError if code in STOP_CODES else TikTokError)(text)


class _CallbackHandler(http.server.BaseHTTPRequestHandler):
    result: dict[str, str] = {}

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        type(self).result = {key: values[0] for key, values in query.items()}
        ok = "code" in type(self).result
        body = "Đăng nhập TikTok xong, quay lại tool." if ok else "Đăng nhập TikTok không thành công, quay lại tool xem lỗi."
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(f"<html><body style='font:20px sans-serif;padding:40px'>{body}</body></html>".encode("utf-8"))

    def log_message(self, *_args: Any) -> None:
        pass


class TikTokClient:
    _last_init = 0.0
    _init_lock = threading.Lock()

    def __init__(self, logger: Callable[[str], None] | None = None, account: TikTokAccount | None = None):
        if requests is None:
            raise RuntimeError("Thiếu thư viện requests. Chạy: pip install -U requests")
        self.client_key, self.client_secret = load_app()
        if not self.client_key or not self.client_secret:
            raise RuntimeError("Chưa nhập Client key / secret TikTok. Bấm 'Cài đặt TikTok + hướng dẫn...'.")
        self.logger = logger or (lambda _message: None)
        self.account = account
        self.token: dict[str, Any] = {}
        self.display_name = account.display_name if account else ""
        self._lock = threading.Lock()

    # ----- tokens -----
    def _token_request(self, data: dict[str, str]) -> None:
        data = dict(data, client_key=self.client_key, client_secret=self.client_secret)
        response = requests.post(
            TOKEN_URL, data=data, headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=TIMEOUT
        )
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        if response.status_code >= 400 or not payload.get("access_token"):
            detail = payload.get("error_description") or payload.get("error") or response.text[:300]
            raise TikTokLimitError(f"TikTok đăng nhập lỗi {response.status_code}: {detail}\nThêm tài khoản TikTok lại.")
        payload["expires_at"] = time.time() + float(payload.get("expires_in", 86400)) - 120
        self.token = payload
        self._save_token()

    def _save_token(self) -> None:
        if self.account:
            TOKENS_DIR.mkdir(parents=True, exist_ok=True)
            write_json(self.account.token_path, self.token)

    def _ensure_token(self) -> None:
        with self._lock:
            if self.token.get("access_token") and time.time() < float(self.token.get("expires_at", 0)):
                return
            if not self.token.get("refresh_token"):
                raise TikTokLimitError("Token TikTok hết hạn — Thêm tài khoản TikTok lại.")
            # TikTok rotates refresh tokens: the new one is saved right away.
            self._token_request({"grant_type": "refresh_token", "refresh_token": self.token["refresh_token"]})

    def connect(self) -> str:
        """Use the saved token of the account (refreshed if needed); returns the display name."""
        assert self.account is not None
        try:
            self.token = json.loads(self.account.token_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise TikTokError("Chưa có token cho tài khoản này — Thêm tài khoản TikTok lại.") from None
        self._ensure_token()
        self._check_scope()
        self.display_name = str(self.me().get("display_name") or self.account.display_name)
        return self.display_name

    def _check_scope(self) -> None:
        granted = {s.strip() for s in str(self.token.get("scope", "")).split(",")}
        if "video.upload" not in granted:
            raise TikTokLimitError(
                "Tài khoản chưa cấp quyền video.upload. Thêm scope video.upload cho app (Apply changes) rồi Thêm tài khoản TikTok lại."
            )

    def login(self, cancel_event: threading.Event | None = None) -> TikTokAccount:
        """Browser login (Desktop PKCE: the challenge is the hex SHA-256 of the verifier)."""
        verifier = secrets.token_urlsafe(64)[:64]
        challenge = hashlib.sha256(verifier.encode()).hexdigest()
        state = secrets.token_urlsafe(24)
        url = AUTHORIZE_URL + "?" + urllib.parse.urlencode(
            {
                "client_key": self.client_key,
                "scope": SCOPES,
                "response_type": "code",
                "redirect_uri": REDIRECT_URI,
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        _CallbackHandler.result = {}
        try:
            server = http.server.HTTPServer(("127.0.0.1", CALLBACK_PORT), _CallbackHandler)
        except OSError as exc:
            raise TikTokError(f"Cổng {CALLBACK_PORT} đang bị dùng, đóng app khác đang dùng cổng này rồi thử lại. ({exc})") from None
        server.timeout = 1
        self.logger("Mở trình duyệt để đăng nhập TikTok...")
        webbrowser.open(url)
        deadline = time.time() + LOGIN_TIMEOUT_SECONDS
        try:
            while not _CallbackHandler.result:
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("Stopped by user.")
                if time.time() > deadline:
                    raise TikTokError("Hết thời gian chờ đăng nhập TikTok (5 phút).")
                server.handle_request()
        finally:
            server.server_close()
        result = _CallbackHandler.result
        if result.get("state") != state or "code" not in result:
            reason = result.get("error_description") or result.get("error") or result
            raise TikTokError(
                f"Đăng nhập TikTok không thành công: {reason}\n"
                "Sandbox: tài khoản phải nằm trong Target users. Redirect URI phải khớp y hệt."
            )
        self._token_request(
            {
                "grant_type": "authorization_code",
                "code": result["code"],
                "redirect_uri": REDIRECT_URI,
                "code_verifier": verifier,
            }
        )
        self._check_scope()
        me = self.me()
        self.display_name = str(me.get("display_name") or "TikTok")
        self.account = TikTokAccount(str(me.get("open_id") or self.token.get("open_id")), self.display_name)
        self._save_token()
        return self.account

    def _headers(self) -> dict[str, str]:
        self._ensure_token()
        return {"Authorization": f"Bearer {self.token['access_token']}"}

    def me(self) -> dict[str, Any]:
        response = requests.get(
            f"{API}/user/info/", params={"fields": "open_id,display_name"}, headers=self._headers(), timeout=TIMEOUT
        )
        return _api_check(response, "đọc tài khoản").get("user") or {}

    # ----- drafts -----
    def upload_draft(
        self,
        path: Path,
        on_progress: Callable[[float], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[str, str]:
        """Send one video to the TikTok inbox. Returns (publish_id, final status)."""
        total = path.stat().st_size
        if total <= SINGLE_CHUNK_MAX:
            chunk_size, count = total, 1
        else:
            chunk_size = CHUNK_SIZE
            count = total // chunk_size  # the last chunk takes the remainder
        self._wait_init_slot(cancel_event)
        data = _api_check(
            requests.post(
                f"{API}/post/publish/inbox/video/init/",
                headers={**self._headers(), "Content-Type": "application/json; charset=UTF-8"},
                json={"source_info": {
                    "source": "FILE_UPLOAD", "video_size": total, "chunk_size": chunk_size, "total_chunk_count": count,
                }},
                timeout=TIMEOUT,
            ),
            "khởi tạo upload",
        )
        publish_id, upload_url = str(data["publish_id"]), str(data["upload_url"])
        mime = MIME_TYPES.get(path.suffix.lower(), "video/mp4")
        with path.open("rb") as handle:
            for index in range(count):
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("Stopped by user.")
                start = index * chunk_size
                end = total - 1 if index == count - 1 else start + chunk_size - 1
                handle.seek(start)
                self._put_chunk(upload_url, handle.read(end - start + 1), start, end, total, mime)
                if on_progress:
                    on_progress(0.9 * (end + 1) / total)
        status = self._wait_status(publish_id, cancel_event)
        if on_progress:
            on_progress(1.0)
        return publish_id, status

    def _wait_init_slot(self, cancel_event: threading.Event | None) -> None:
        with TikTokClient._init_lock:
            wait = TikTokClient._last_init + INIT_INTERVAL_SECONDS - time.time()
            if wait > 0:
                self.logger(f"TikTok giới hạn 6 lượt/phút, chờ {wait:.0f} giây...")
                if cancel_event is not None and cancel_event.wait(wait):
                    raise InterruptedError("Stopped by user.")
                if cancel_event is None:
                    time.sleep(wait)
            TikTokClient._last_init = time.time()

    def _put_chunk(self, url: str, chunk: bytes, start: int, end: int, total: int, mime: str) -> None:
        headers = {
            "Content-Type": mime,
            "Content-Length": str(len(chunk)),
            "Content-Range": f"bytes {start}-{end}/{total}",
        }
        for attempt in range(4):
            try:
                response = requests.put(url, data=chunk, headers=headers, timeout=TIMEOUT * 3)
                if response.status_code in (200, 201, 206):
                    return
                if response.status_code < 500 or attempt == 3:
                    raise TikTokError(f"TikTok nhận đoạn {start}-{end} lỗi {response.status_code}: {response.text[:300]}")
            except (requests.ConnectionError, requests.Timeout):
                if attempt == 3:
                    raise
            time.sleep(2 ** attempt * 3)

    def fetch_status(self, publish_id: str) -> dict[str, Any]:
        return _api_check(
            requests.post(
                f"{API}/post/publish/status/fetch/",
                headers={**self._headers(), "Content-Type": "application/json; charset=UTF-8"},
                json={"publish_id": publish_id},
                timeout=TIMEOUT,
            ),
            "kiểm tra trạng thái",
        )

    def _wait_status(self, publish_id: str, cancel_event: threading.Event | None) -> str:
        deadline = time.time() + STATUS_TIMEOUT_SECONDS
        while True:
            data = self.fetch_status(publish_id)
            status = str(data.get("status", ""))
            if status in ("SEND_TO_USER_INBOX", "PUBLISH_COMPLETE"):
                return status
            if status == "FAILED":
                reason = str(data.get("fail_reason", "")) or "không rõ"
                raise TikTokError(f"TikTok xử lý video lỗi: {reason}")
            if time.time() > deadline:
                # Uploaded; TikTok is still processing. The draft usually shows up later.
                return status or "PROCESSING_UPLOAD"
            self.logger(f"TikTok đang xử lý video ({status or '...'})...")
            if cancel_event is not None and cancel_event.wait(5):
                raise InterruptedError("Stopped by user.")
            if cancel_event is None:
                time.sleep(5)
