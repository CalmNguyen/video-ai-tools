"""Post videos to X (Twitter) with the X API v2: OAuth 2.0 login in the browser, chunked
media upload (/2/media/upload/initialize, append, finalize, status) and POST /2/tweets.

Setup once (developer.x.com, see X_GUIDE): in the app's "User authentication settings"
choose Read and write, type "Web App, Automated App or Bot", callback
http://127.0.0.1:8765/callback, then paste the OAuth 2.0 Client ID / Client Secret in
"Cài đặt X + hướng dẫn...". Each X account logs in once; its token is kept in x_tokens/.
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import re
import secrets
import threading
import time
import unicodedata
import urllib.parse
import webbrowser
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .youtube_upload import PACKAGE_ROOT, file_key, write_json

try:
    import requests
except ImportError:  # Reported when X is used.
    requests = None  # type: ignore[assignment]


APP_PATH = PACKAGE_ROOT / "x_app.local.json"
ACCOUNTS_PATH = PACKAGE_ROOT / "x_accounts.json"
TOKENS_DIR = PACKAGE_ROOT / "x_tokens"
HISTORY_PATH = PACKAGE_ROOT / "x_upload.history.json"
API = "https://api.x.com/2"
AUTHORIZE_URL = "https://x.com/i/oauth2/authorize"
TOKEN_URL = f"{API}/oauth2/token"
CALLBACK_PORT = 8765
REDIRECT_URI = f"http://127.0.0.1:{CALLBACK_PORT}/callback"
SCOPES = "tweet.read tweet.write users.read media.write offline.access"
CHUNK_SIZE = 4 * 1024 * 1024
TIMEOUT = 120
LOGIN_TIMEOUT_SECONDS = 300
TEXT_LIMIT = 280
PREMIUM_TEXT_LIMIT = 25000
MIME_TYPES = {".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm"}

X_GUIDE = f"""Cài đặt X (làm 1 lần, khoảng 5 phút):

1. Vào https://developer.x.com → đăng nhập → Developer Portal → Projects & Apps → chọn app của bạn.
2. Kéo xuống "User authentication settings" → bấm Set up (hoặc Edit):
   • App permissions: chọn "Read and write"
   • Type of App: chọn "Web App, Automated App or Bot"
   • Callback URI / Redirect URL: {REDIRECT_URI}
   • Website URL: link kênh/website bất kỳ của bạn (vd https://ttsforfree.com)
   → Save.
3. Sang tab "Keys and tokens" → mục "OAuth 2.0 Client ID and Client Secret":
   copy Client ID và Client Secret (Secret chỉ hiện 1 lần, mất thì bấm Regenerate).
4. Dán 2 giá trị đó vào ô bên dưới → Lưu.
5. Bấm "Thêm tài khoản X..." → trình duyệt mở trang X → đăng nhập đúng tài khoản → Authorize app.
   Mỗi tài khoản X chỉ cần đăng nhập 1 lần.

Consumer Key, Secret Key và Bearer Token KHÔNG cần cho tool này
(Bearer Token chỉ đọc được dữ liệu, không đăng bài thay bạn được).

Lưu ý:
• X API không có hẹn giờ đăng: bài lên X ngay khi upload.
• Nếu báo 401/403 sau khi đổi quyền app sang "Read and write", hãy Thêm tài khoản X lại.
• Nếu báo 402/429 hoặc "client-not-enrolled": gói X API của app chưa cho đăng bài/upload media
  hoặc đã hết lượt trong tháng — kiểm tra gói trong Developer Portal.
• Client ID/Secret lưu trong x_app.local.json, token trong x_tokens/ (không đưa lên git)."""


# ---------- app credentials ----------
def load_app() -> tuple[str, str]:
    try:
        data = json.loads(APP_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "", ""
    return str(data.get("client_id", "")).strip(), str(data.get("client_secret", "")).strip()


def save_app(client_id: str, client_secret: str) -> None:
    write_json(APP_PATH, {"client_id": client_id.strip(), "client_secret": client_secret.strip()})


# ---------- accounts ----------
@dataclass
class XAccount:
    user_id: str
    username: str
    name: str = ""
    note: str = ""

    @property
    def token_path(self) -> Path:
        return TOKENS_DIR / f"{self.user_id}.json"

    def label(self) -> str:
        base = f"@{self.username}" + (f" ({self.name})" if self.name else "")
        return f"{base} — {self.note}" if self.note else base


def load_accounts() -> list[XAccount]:
    try:
        raw = json.loads(ACCOUNTS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    return [
        XAccount(str(i.get("user_id", "")), str(i.get("username", "")), str(i.get("name", "")), str(i.get("note", "")))
        for i in raw
        if isinstance(i, dict) and i.get("user_id")
    ]


def save_accounts(accounts: list[XAccount]) -> None:
    write_json(
        ACCOUNTS_PATH,
        [{"user_id": a.user_id, "username": a.username, "name": a.name, "note": a.note} for a in accounts],
    )


def remove_account(account: XAccount, accounts: list[XAccount]) -> None:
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


def remember_post(path: Path, post_id: str, username: str, text: str) -> None:
    history = load_history()
    history[file_key(path)] = {
        "post_id": post_id,
        "username": username,
        "text": text,
        "posted_at": datetime.now().isoformat(timespec="seconds"),
    }
    write_json(HISTORY_PATH, history)


def post_url(post_id: str, username: str = "") -> str:
    return f"https://x.com/{username or 'i'}/status/{post_id}"


# ---------- post text ----------
_URL = re.compile(r"https?://\S+")


def weighted_length(text: str) -> int:
    """X counts links as 23, Latin-1/basic ranges as 1 and everything else (incl. Vietnamese
    letters with stacked accents, CJK, emoji) as 2."""
    text = unicodedata.normalize("NFC", text)
    total = 23 * len(_URL.findall(text))
    for char in _URL.sub("", text):
        code = ord(char)
        light = code <= 4351 or 8192 <= code <= 8205 or 8208 <= code <= 8223 or 8242 <= code <= 8247
        total += 1 if light else 2
    return total


def fit_text(text: str, limit: int) -> str:
    text = text.strip()
    if weighted_length(text) <= limit:
        return text
    while text and weighted_length(text + "…") > limit:
        text = text[:-1]
    return text.rstrip() + "…"


def default_post_text(title: str, description: str, limit: int = TEXT_LIMIT) -> str:
    """Title + the hashtags of the description, kept under the X limit."""
    hashtags: list[str] = []
    for tag in re.findall(r"#\w+", description):
        if tag.lower() not in (h.lower() for h in hashtags):
            hashtags.append(tag)
    text = title.strip()
    for tag in hashtags[:5]:
        candidate = f"{text}\n\n{tag}" if tag == hashtags[0] else f"{text} {tag}"
        if weighted_length(candidate) > limit:
            break
        text = candidate
    return fit_text(text, limit)


# ---------- OAuth 2.0 (PKCE, confidential client) ----------
class XError(RuntimeError):
    pass


def _check(response: Any, what: str) -> dict[str, Any]:
    if response.status_code < 400:
        try:
            return response.json() if response.content else {}
        except ValueError:
            return {}
    try:
        payload = response.json()
        detail = payload.get("detail") or payload.get("title") or payload.get("error_description") or payload
    except ValueError:
        detail = response.text[:300]
    hints = {
        401: "Token X hết hạn hoặc bị thu hồi — Thêm tài khoản X lại.",
        402: "Gói X API của app chưa trả phí / hết credit cho thao tác này.",
        403: "X từ chối (app chưa có quyền Read and write, video quá dài so với tài khoản, hoặc gói API không cho phép).",
        429: "X giới hạn số lượt (rate limit / hết lượt đăng trong tháng). Thử lại sau.",
    }
    hint = hints.get(response.status_code, "")
    raise XError(f"X {what} lỗi {response.status_code}: {detail}" + (f"\n{hint}" if hint else ""))


class _CallbackHandler(http.server.BaseHTTPRequestHandler):
    result: dict[str, str] = {}

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        type(self).result = {key: values[0] for key, values in query.items()}
        ok = "code" in type(self).result
        body = (
            "Đăng nhập X xong, quay lại tool." if ok else "Đăng nhập X không thành công, quay lại tool xem lỗi."
        )
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(f"<html><body style='font:20px sans-serif;padding:40px'>{body}</body></html>".encode("utf-8"))

    def log_message(self, *_args: Any) -> None:
        pass


class XClient:
    def __init__(self, logger: Callable[[str], None] | None = None, account: XAccount | None = None):
        if requests is None:
            raise RuntimeError("Thiếu thư viện requests. Chạy: pip install -U requests")
        self.client_id, self.client_secret = load_app()
        if not self.client_id:
            raise RuntimeError("Chưa nhập Client ID X. Bấm 'Cài đặt X + hướng dẫn...' và làm theo hướng dẫn.")
        self.logger = logger or (lambda _message: None)
        self.account = account
        self.token: dict[str, Any] = {}
        self.username = ""
        self._lock = threading.Lock()

    # ----- tokens -----
    def _token_request(self, data: dict[str, str]) -> None:
        data = dict(data, client_id=self.client_id)
        auth = (self.client_id, self.client_secret) if self.client_secret else None
        response = requests.post(TOKEN_URL, data=data, auth=auth, timeout=TIMEOUT)
        payload = _check(response, "đăng nhập")
        payload["expires_at"] = time.time() + float(payload.get("expires_in", 7200)) - 60
        if "refresh_token" not in payload and self.token.get("refresh_token"):
            payload["refresh_token"] = self.token["refresh_token"]
        self.token = payload
        self._save_token()

    def _save_token(self) -> None:
        if self.account:
            TOKENS_DIR.mkdir(parents=True, exist_ok=True)
            write_json(self.account.token_path, self.token)

    def connect(self) -> str:
        """Use the saved token of the account (refreshed if needed); returns @username."""
        assert self.account is not None
        try:
            self.token = json.loads(self.account.token_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise XError("Chưa có token cho tài khoản này — Thêm tài khoản X lại.") from None
        self._ensure_token()
        me = self.me()
        self.username = me["username"]
        return self.username

    def _ensure_token(self) -> None:
        with self._lock:
            if self.token.get("access_token") and time.time() < float(self.token.get("expires_at", 0)):
                return
            if not self.token.get("refresh_token"):
                raise XError("Token X hết hạn — Thêm tài khoản X lại.")
            # X rotates refresh tokens: the new one is saved right away.
            self._token_request({"grant_type": "refresh_token", "refresh_token": self.token["refresh_token"]})

    def login(self, cancel_event: threading.Event | None = None) -> XAccount:
        """Browser login (PKCE). Returns the account of whoever authorized."""
        verifier = secrets.token_urlsafe(64)[:96]
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state = secrets.token_urlsafe(24)
        url = AUTHORIZE_URL + "?" + urllib.parse.urlencode(
            {
                "response_type": "code",
                "client_id": self.client_id,
                "redirect_uri": REDIRECT_URI,
                "scope": SCOPES,
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        _CallbackHandler.result = {}
        try:
            server = http.server.HTTPServer(("127.0.0.1", CALLBACK_PORT), _CallbackHandler)
        except OSError as exc:
            raise XError(f"Cổng {CALLBACK_PORT} đang bị dùng, đóng app khác đang dùng cổng này rồi thử lại. ({exc})") from None
        server.timeout = 1
        self.logger("Mở trình duyệt để đăng nhập X...")
        webbrowser.open(url)
        deadline = time.time() + LOGIN_TIMEOUT_SECONDS
        try:
            while not _CallbackHandler.result:
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("Stopped by user.")
                if time.time() > deadline:
                    raise XError("Hết thời gian chờ đăng nhập X (5 phút).")
                server.handle_request()
        finally:
            server.server_close()
        result = _CallbackHandler.result
        if result.get("state") != state or "code" not in result:
            raise XError(f"Đăng nhập X không thành công: {result.get('error_description') or result.get('error') or result}")
        self._token_request(
            {
                "grant_type": "authorization_code",
                "code": result["code"],
                "redirect_uri": REDIRECT_URI,
                "code_verifier": verifier,
            }
        )
        me = self.me()
        self.username = me["username"]
        self.account = XAccount(str(me["id"]), me["username"], str(me.get("name", "")))
        self._save_token()
        return self.account

    def _headers(self) -> dict[str, str]:
        self._ensure_token()
        return {"Authorization": f"Bearer {self.token['access_token']}"}

    def me(self) -> dict[str, Any]:
        response = requests.get(f"{API}/users/me", headers=self._headers(), timeout=TIMEOUT)
        return _check(response, "đọc tài khoản")["data"]

    # ----- posting -----
    def upload_video(
        self,
        path: Path,
        on_progress: Callable[[float], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> str:
        total = path.stat().st_size
        init = _check(
            requests.post(
                f"{API}/media/upload/initialize",
                headers=self._headers(),
                json={
                    "media_type": MIME_TYPES.get(path.suffix.lower(), "video/mp4"),
                    "total_bytes": total,
                    "media_category": "tweet_video",
                },
                timeout=TIMEOUT,
            ),
            "khởi tạo upload",
        )
        media_id = str(init["data"]["id"])
        sent = 0
        with path.open("rb") as handle:
            index = 0
            while chunk := handle.read(CHUNK_SIZE):
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("Stopped by user.")
                self._append(media_id, index, chunk)
                sent += len(chunk)
                index += 1
                if on_progress:
                    on_progress(0.9 * sent / total)
        final = _check(
            requests.post(f"{API}/media/upload/{media_id}/finalize", headers=self._headers(), timeout=TIMEOUT),
            "hoàn tất upload",
        )
        info = (final.get("data") or {}).get("processing_info")
        while info and info.get("state") not in ("succeeded", None):
            if info.get("state") == "failed":
                error = info.get("error") or {}
                raise XError(f"X xử lý video lỗi: {error.get('message') or error or 'failed'}")
            wait = max(1, int(info.get("check_after_secs", 3)))
            self.logger(f"X đang xử lý video ({info.get('progress_percent', 0)}%)...")
            if cancel_event is not None and cancel_event.wait(wait):
                raise InterruptedError("Stopped by user.")
            if cancel_event is None:
                time.sleep(wait)
            status = _check(
                requests.get(
                    f"{API}/media/upload",
                    params={"command": "STATUS", "media_id": media_id},
                    headers=self._headers(),
                    timeout=TIMEOUT,
                ),
                "kiểm tra xử lý video",
            )
            info = (status.get("data") or {}).get("processing_info")
        if on_progress:
            on_progress(0.95)
        return media_id

    def _append(self, media_id: str, index: int, chunk: bytes) -> None:
        for attempt in range(4):
            try:
                response = requests.post(
                    f"{API}/media/upload/{media_id}/append",
                    headers=self._headers(),
                    data={"segment_index": str(index)},
                    files={"media": ("chunk", chunk, "application/octet-stream")},
                    timeout=TIMEOUT,
                )
                if response.status_code >= 500 and attempt < 3:
                    raise ConnectionError(f"HTTP {response.status_code}")
                _check(response, f"gửi đoạn {index + 1}")
                return
            except (requests.ConnectionError, requests.Timeout, ConnectionError):
                if attempt == 3:
                    raise
                time.sleep(2 ** attempt * 3)

    def post(self, text: str, media_id: str) -> str:
        payload = _check(
            requests.post(
                f"{API}/tweets",
                headers=self._headers(),
                json={"text": text, "media": {"media_ids": [media_id]}},
                timeout=TIMEOUT,
            ),
            "đăng bài",
        )
        return str(payload["data"]["id"])
