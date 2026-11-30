"""Read-only YouTube channel analytics and thumbnail reach reports."""

from __future__ import annotations

import csv
import gzip
import io
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .youtube_upload import Account, OAuthClient, PACKAGE_ROOT, TOKENS_DIR

ANALYTICS_SCOPES = [
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/yt-analytics.readonly",
]
REACH_REPORT_TYPE = "channel_reach_basic_a1"
OUTPUT_DIR = PACKAGE_ROOT / "youtube_analysis"


def explain_api_error(exc: Exception) -> str:
    """Short message for an API that is not enabled in the Google Cloud project, with the link
    to enable it; the original text otherwise."""
    import re

    text = str(exc)
    if "SERVICE_DISABLED" not in text and "has not been used in project" not in text:
        return text
    name = re.search(r"returned \"(YouTube [A-Za-z ]+API)", text)
    link = re.search(r"https://console\.developers\.google\.com/apis/api/[^\s'\"]+", text)
    return (
        f"{name.group(1) if name else 'API YouTube'} chưa được bật trong project Google Cloud của OAuth client này. "
        f"Mở link sau, bấm Enable, đợi vài phút rồi chạy lại:\n{link.group(0) if link else 'Google Cloud Console → APIs & Services → Library'}"
    )


def authorize(account: Account, logger: Callable[[str], None] | None = None) -> Any:
    """Get a separate read-only token; preserve the uploader's existing token/scopes."""
    try:
        from google.auth.exceptions import TransportError
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError as exc:
        raise RuntimeError(
            "Thiếu thư viện OAuth YouTube. Chạy: python -m pip install -U "
            "google-api-python-client google-auth-oauthlib google-auth-httplib2"
        ) from exc

    oauth_client = OAuthClient(account.client_secret)
    token_suffix = f"__{oauth_client.key}" if oauth_client.key else ""
    token_path = TOKENS_DIR / f"{account.channel_id}{token_suffix}__analytics.json"
    creds = None
    if token_path.is_file():
        try:
            creds = Credentials.from_authorized_user_file(str(token_path), ANALYTICS_SCOPES)
        except (OSError, ValueError):
            creds = None
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except TransportError as exc:
            raise OSError(f"Không kết nối được tới Google: {exc}") from None
        except Exception:
            creds = None
    if not creds or not creds.valid or not creds.has_scopes(ANALYTICS_SCOPES):
        secret = Path(account.client_secret) if account.client_secret else None
        if not secret or not secret.is_file():
            raise RuntimeError(
                "Kênh chưa có OAuth client JSON hợp lệ. Mở tool Upload YouTube, "
                "chọn file OAuth JSON và thêm/đăng nhập kênh trước."
            )
        if logger:
            logger("Mở trình duyệt để cấp quyền YouTube Analytics chỉ đọc cho kênh...")
        flow = InstalledAppFlow.from_client_secrets_file(str(secret), ANALYTICS_SCOPES)
        creds = flow.run_local_server(port=0, open_browser=True, prompt="consent")
        token_path.parent.mkdir(parents=True, exist_ok=True)
        token_path.write_text(creds.to_json(), encoding="utf-8")
    elif creds and creds.valid:
        token_path.parent.mkdir(parents=True, exist_ok=True)
        token_path.write_text(creds.to_json(), encoding="utf-8")
    return creds


def build_services(credentials: Any) -> tuple[Any, Any, Any]:
    try:
        from googleapiclient.discovery import build
    except ImportError as exc:
        raise RuntimeError("Thiếu google-api-python-client.") from exc
    return (
        build("youtube", "v3", credentials=credentials, cache_discovery=False),
        build("youtubeAnalytics", "v2", credentials=credentials, cache_discovery=False),
        build("youtubereporting", "v1", credentials=credentials, cache_discovery=False),
    )


def list_channel_videos(youtube: Any, channel_id: str) -> list[dict[str, Any]]:
    channel_rows = youtube.channels().list(part="contentDetails", id=channel_id).execute().get("items", [])
    if not channel_rows:
        raise RuntimeError("Không tìm thấy kênh trong tài khoản đã chọn.")
    uploads_id = channel_rows[0].get("contentDetails", {}).get("relatedPlaylists", {}).get("uploads", "")
    if not uploads_id:
        raise RuntimeError("Không lấy được playlist video đã tải lên của kênh.")
    ids: list[str] = []
    page_token = None
    while True:
        page = youtube.playlistItems().list(
            part="contentDetails", playlistId=uploads_id, maxResults=50, pageToken=page_token
        ).execute()
        ids.extend(
            str(row.get("contentDetails", {}).get("videoId", ""))
            for row in page.get("items", []) if row.get("contentDetails", {}).get("videoId")
        )
        page_token = page.get("nextPageToken")
        if not page_token:
            break
    # Some scheduled/private uploads can be omitted from the uploads playlist.
    page_token = None
    while True:
        page = youtube.search().list(
            part="id", forMine=True, type="video", order="date", maxResults=50, pageToken=page_token
        ).execute()
        ids.extend(
            str(row.get("id", {}).get("videoId", ""))
            for row in page.get("items", []) if row.get("id", {}).get("videoId")
        )
        page_token = page.get("nextPageToken")
        if not page_token:
            break
    ids = list(dict.fromkeys(ids))
    videos: list[dict[str, Any]] = []
    for start in range(0, len(ids), 50):
        response = youtube.videos().list(
            part="snippet,contentDetails,statistics,status", id=",".join(ids[start:start + 50])
        ).execute()
        for item in response.get("items", []):
            snippet = item.get("snippet", {})
            thumbs = snippet.get("thumbnails", {})
            thumb = thumbs.get("maxres") or thumbs.get("high") or thumbs.get("medium") or thumbs.get("default") or {}
            videos.append({
                "video_id": str(item.get("id", "")),
                "title": str(snippet.get("title", "")),
                "description": str(snippet.get("description", "")),
                "published_at": str(snippet.get("publishedAt", "")),
                "thumbnail_url": str(thumb.get("url", "")),
                "thumbnail_width": int(thumb.get("width", 0) or 0),
                "thumbnail_height": int(thumb.get("height", 0) or 0),
                "duration": str(item.get("contentDetails", {}).get("duration", "")),
                "privacy_status": str(item.get("status", {}).get("privacyStatus", "")),
                "views": int(item.get("statistics", {}).get("viewCount", 0) or 0),
                "likes": int(item.get("statistics", {}).get("likeCount", 0) or 0),
                "comments": int(item.get("statistics", {}).get("commentCount", 0) or 0),
            })
    return videos


def analytics_metrics(analytics: Any, video_ids: list[str], days: int = 28) -> dict[str, dict[str, Any]]:
    if not video_ids:
        return {}
    start_date = (date.today() - timedelta(days=days)).isoformat()
    end_date = (date.today() - timedelta(days=1)).isoformat()
    result: dict[str, dict[str, Any]] = {}
    metric_names = "views,likes,comments,estimatedMinutesWatched,averageViewDuration,averageViewPercentage,subscribersGained"
    for offset in range(0, len(video_ids), 200):
        batch = video_ids[offset:offset + 200]
        response = analytics.reports().query(
            ids="channel==MINE", startDate=start_date, endDate=end_date,
            metrics=metric_names, dimensions="video", filters="video==" + ",".join(batch),
            maxResults=200,
        ).execute()
        columns = [item.get("name", "") for item in response.get("columnHeaders", [])]
        for row in response.get("rows", []):
            values = dict(zip(columns, row))
            video_id = str(values.pop("video", ""))
            result[video_id] = values
    return result


def _find_or_create_reach_job(reporting: Any) -> str:
    jobs: list[dict[str, Any]] = []
    token = None
    while True:
        page = reporting.jobs().list(pageToken=token, includeSystemManaged=False).execute()
        jobs.extend(page.get("jobs", []))
        token = page.get("nextPageToken")
        if not token:
            break
    match = next((job for job in jobs if job.get("reportTypeId") == REACH_REPORT_TYPE), None)
    if match:
        return str(match["id"])
    try:
        job = reporting.jobs().create(body={
            "reportTypeId": REACH_REPORT_TYPE,
            "name": "VideoAI thumbnail reach and CTR",
        }).execute()
        return str(job["id"])
    except Exception as exc:
        if "409" in str(exc) or "already exists" in str(exc).lower():
            return _find_or_create_reach_job(reporting)
        if "403" in str(exc):
            raise RuntimeError(
                "Không tạo được báo cáo Reach. Hãy bật YouTube Reporting API trong Google Cloud "
                "và cấp lại quyền Analytics cho kênh."
            ) from exc
        raise


def reach_metrics(reporting: Any, credentials: Any, video_ids: list[str], days: int = 28) -> tuple[dict[str, dict[str, Any]], str]:
    """Fetch currently available daily reach rows; a new job may take up to 24 hours."""
    if not video_ids:
        return {}, ""
    job_id = _find_or_create_reach_job(reporting)
    start = (date.today() - timedelta(days=days)).isoformat() + "T00:00:00Z"
    reports: list[dict[str, Any]] = []
    token = None
    while True:
        page = reporting.jobs().reports().list(
            jobId=job_id, startTimeAfter=start, pageToken=token, pageSize=100
        ).execute()
        reports.extend(page.get("reports", []))
        token = page.get("nextPageToken")
        if not token:
            break
    if not reports:
        return {}, "Reach report mới được tạo hoặc chưa có báo cáo. YouTube thường cần tối đa 24 giờ để tạo báo cáo đầu tiên."

    from google.auth.transport.requests import AuthorizedSession
    session = AuthorizedSession(credentials)
    wanted = set(video_ids)
    totals: dict[str, dict[str, float]] = {}
    for report in reports:
        response = session.get(str(report.get("downloadUrl", "")), timeout=90)
        response.raise_for_status()
        content = response.content
        if content[:2] == b"\x1f\x8b":
            content = gzip.decompress(content)
        reader = csv.DictReader(io.StringIO(content.decode("utf-8-sig")), delimiter="\t")
        for row in reader:
            video_id = str(row.get("video_id", ""))
            if video_id not in wanted:
                continue
            metrics = totals.setdefault(video_id, {"impressions": 0.0, "ctr_weighted": 0.0, "days": 0})
            impressions = float(row.get("video_thumbnail_impressions", 0) or 0)
            ctr = float(row.get("video_thumbnail_impressions_ctr", 0) or 0)
            metrics["impressions"] += impressions
            metrics["ctr_weighted"] += impressions * ctr
            metrics["days"] += 1
    result = {}
    for video_id, values in totals.items():
        impressions = values["impressions"]
        result[video_id] = {
            "thumbnail_impressions": int(impressions),
            "thumbnail_ctr": values["ctr_weighted"] / impressions if impressions else None,
            "reach_days": int(values["days"]),
        }
    return result, ""


def download_thumbnail(url: str, destination: Path) -> Path | None:
    if not url:
        return None
    import requests
    if destination.is_file() and destination.stat().st_size:
        return destination
    destination.parent.mkdir(parents=True, exist_ok=True)
    response = requests.get(url, timeout=45)
    response.raise_for_status()
    content_type = response.headers.get("content-type", "").lower()
    if not content_type.startswith("image/"):
        return None
    if "png" in content_type:
        destination = destination.with_suffix(".png")
    destination.write_bytes(response.content)
    return destination


def prune_expired_data(max_age_days: int = 30) -> None:
    """Delete cached YouTube API data older than 30 days."""
    if not OUTPUT_DIR.is_dir():
        return
    cutoff = datetime.now(timezone.utc).timestamp() - max_age_days * 86400
    for path in OUTPUT_DIR.rglob("*"):
        if path.is_file():
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink(missing_ok=True)
            except OSError:
                pass


def save_analysis(channel_id: str, video_id: str, payload: dict[str, Any]) -> Path:
    folder = OUTPUT_DIR / channel_id
    folder.mkdir(parents=True, exist_ok=True)
    destination = folder / f"{video_id}.json"
    destination.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return destination

