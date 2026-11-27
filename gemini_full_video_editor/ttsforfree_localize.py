"""TTS For Free "Video Localization" client: dub many local videos into other languages.

API (same backend as the website, https://api.ttsforfree.com/swagger/index.html):
    POST /api/uploads/request-presigned      {files:[{fileName, contentType, fileSize}], category:"tts"}
                                              -> [{uploadUrl, publicUrl, expireAt}]  then PUT the file
    POST /api/video-localization/estimate    credits for a list of durations (no login needed)
    POST /api/video-localization             {sourceVideoUrl, sourceLanguage, targets:[{targetLanguage, voiceId}], ...}
                                              -> {jobGuid, batchGuid, jobs:[{jobGuid, targetLanguage}]}
    GET  /api/video-localization/{jobGuid}   status, currentStep, finalVideoUrl, translatedSrtUrl,
                                              sourceSrtUrl, audioUrl, errorMessage
Every answer is wrapped as {id: 1 | 0 | -1, message, data}.

One video is uploaded once and localized into every target language in one request (the
backend extracts the SRT once). Jobs already created are remembered in
<output folder>/_localize_jobs.json, so stopping and running again resumes them instead of
paying for them twice.
"""

from __future__ import annotations

import json
import mimetypes
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

from .ttsforfree_srt import (
    DEFAULT_ENDPOINT,
    REQUEST_TIMEOUT_SECONDS,
    TtsForFreeError,
    TtsForFreeSrtClient,
    ci_get,
    encrypt_voice_token,
    guess_extension,
)

try:
    import requests
except ImportError:  # pragma: no cover - reported by TtsForFreeSrtClient
    requests = None  # type: ignore[assignment]


LogFn = Callable[[str], None]

PRESIGN_PATH = "/api/uploads/request-presigned"
LOCALIZE_PATH = "/api/video-localization"
ESTIMATE_PATH = "/api/video-localization/estimate"
STATUS_PATH = "/api/video-localization/{job_guid}"
CONTINUE_PATH = "/api/video-localization/{job_guid}/continue"
STATE_NAME = "_localize_jobs.json"
SOURCE_SRT_DIR = "_srt_goc"
UPLOAD_TIMEOUT_SECONDS = 60 * 60
POLL_INTERVAL_SECONDS = 10
POLL_TIMEOUT_SECONDS = 3 * 60 * 60
MAX_TARGETS = 20

STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
# Languages the website offers for video localization (code -> name shown in the tool).
LANGUAGES: dict[str, str] = {
    "vi": "Tiếng Việt",
    "en": "English",
    "es": "Español",
    "pt": "Português",
    "fr": "Français",
    "de": "Deutsch",
    "it": "Italiano",
    "id": "Bahasa Indonesia",
    "th": "ไทย",
    "ja": "日本語",
    "ko": "한국어",
    "zh": "中文",
    "hi": "हिन्दी",
    "ar": "العربية",
    "ru": "Русский",
    "tr": "Türkçe",
}


@dataclass
class Target:
    language: str
    voice: str


@dataclass
class LocalizeItem:
    """One source video and the languages it should get."""

    video: Path
    source_language: str
    targets: list[Target]
    duration: float = 0.0
    # Filled when done: language -> {"video": Path, "srt": Path, ...}
    outputs: dict[str, dict[str, Path]] = field(default_factory=dict)


# Only tokens that are not also English words ("it", "id", "hi" are left alone).
_SUFFIX_TOKENS = ("vietnamese", "english", "spanish", "eng", "esp", "vi", "vn", "en", "es", "pt", "fr", "ja", "ko", "zh", "ru")
_LANGUAGE_SUFFIX = re.compile(
    r"[-_ .]+(?:" + "|".join(_SUFFIX_TOKENS) + r")$",
    re.IGNORECASE,
)


def output_name(video: Path, language: str) -> str:
    """'06-tts-vs-srt-3' + 'en' -> '06-tts-vs-srt-3-en'; 'claude-uses-vi' + 'en' -> 'claude-uses-en'
    (the library reads the '-en' token as the language and links the versions by name)."""
    base = _LANGUAGE_SUFFIX.sub("", video.stem) or video.stem
    return f"{base}-{language.lower()}"


def output_folder(root: Path, language: str, per_language: bool) -> Path:
    return root / language.lower() if per_language else root


def expected_outputs(item: LocalizeItem, root: Path, per_language: bool) -> dict[str, Path]:
    """language -> final video path in the output folder."""
    return {
        t.language: output_folder(root, t.language, per_language) / f"{output_name(item.video, t.language)}.mp4"
        for t in item.targets
    }


class LocalizeState:
    """Job ids already created, per (source video, language), saved in the output folder."""

    def __init__(self, root: Path):
        self.path = root / STATE_NAME
        self.lock = threading.Lock()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        self.jobs: dict[str, dict[str, Any]] = data.get("jobs", {}) if isinstance(data, dict) else {}

    @staticmethod
    def key(video: Path, language: str) -> str:
        return f"{video.resolve()}|{language.lower()}"

    def get(self, video: Path, language: str) -> dict[str, Any]:
        with self.lock:
            return dict(self.jobs.get(self.key(video, language), {}))

    def put(self, video: Path, language: str, /, **values: Any) -> None:
        with self.lock:
            record = self.jobs.setdefault(self.key(video, language), {})
            record.update(values)
            record["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.path.with_name(self.path.name + ".tmp")
            temp.write_text(json.dumps({"version": 1, "jobs": self.jobs}, ensure_ascii=False, indent=1), encoding="utf-8")
            temp.replace(self.path)


class TtsForFreeLocalizeClient(TtsForFreeSrtClient):
    """Reuses the SRT client's headers (X-API-Key), error parsing and cancel handling."""

    # ---------- API calls ----------
    def upload(self, video: Path) -> str:
        """Upload a local file to the TTS For Free CDN; returns its public URL."""
        size = video.stat().st_size
        content_type = mimetypes.guess_type(video.name)[0] or "video/mp4"
        response = self.session.post(
            self.base_url + PRESIGN_PATH,
            json={"category": "tts", "files": [{"fileName": video.name, "contentType": content_type, "fileSize": size}]},
            headers=self._headers(),
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        if response.status_code >= 400:
            raise TtsForFreeError(
                f"Không xin được link upload (HTTP {response.status_code}): {response.text[:200].strip() or 'không rõ'}"
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise TtsForFreeError("Link upload trả về sai định dạng.") from exc
        first = data[0] if isinstance(data, list) and data else data if isinstance(data, dict) else {}
        upload_url = ci_get(first, "uploadUrl")
        public_url = ci_get(first, "publicUrl")
        if not upload_url or not public_url:
            raise TtsForFreeError("Không nhận được link upload.")
        self.logger(f"Đang upload {video.name} ({size / 1024 / 1024:.1f} MB)...")
        with video.open("rb") as handle:
            put = self.session.put(
                str(upload_url),
                data=_CancellableReader(handle, size, self._check_cancelled),
                headers={"Content-Type": content_type, "Content-Length": str(size)},
                timeout=UPLOAD_TIMEOUT_SECONDS,
            )
        if put.status_code >= 400:
            raise TtsForFreeError(f"Upload video lỗi HTTP {put.status_code}: {put.text[:200].strip()}")
        return str(public_url)

    def estimate(self, durations: Sequence[float], source_language: str, targets: Sequence[Target]) -> dict[str, Any]:
        payload = {
            "sourceLanguage": source_language,
            "targets": [{"targetLanguage": t.language, "voiceId": encrypt_voice_token(t.voice)} for t in targets],
            "items": [{"id": str(index), "durationSeconds": max(0.1, float(d))} for index, d in enumerate(durations)],
        }
        return self._api("post", ESTIMATE_PATH, payload)

    def create(
        self,
        public_url: str,
        source_language: str,
        targets: Sequence[Target],
        duration: float,
        original_volume: int | None,
    ) -> list[tuple[str, str]]:
        """Returns [(language, jobGuid)] (one workflow per target language)."""
        tokens = [Target(t.language, encrypt_voice_token(t.voice)) for t in targets]
        payload: dict[str, Any] = {
            "sourceVideoUrl": public_url,
            "sourceLanguage": source_language,
            "targetLanguage": tokens[0].language,
            "voiceId": tokens[0].voice,
            "targets": [{"targetLanguage": t.language, "voiceId": t.voice} for t in tokens],
            "connectId": str(uuid.uuid4()),
            "sourceDurationSeconds": round(max(duration, 0.1), 3),
        }
        if original_volume is not None:
            payload["originalAudioVolumePercent"] = max(0, min(100, int(original_volume)))
        data = self._api("post", LOCALIZE_PATH, payload)
        jobs = ci_get(data, "jobs") or []
        result = [
            (str(ci_get(job, "targetLanguage", default="")).lower(), str(ci_get(job, "jobGuid", default="")))
            for job in jobs
            if isinstance(job, dict) and ci_get(job, "jobGuid")
        ]
        if not result and ci_get(data, "jobGuid"):
            result = [(tokens[0].language, str(ci_get(data, "jobGuid")))]
        if not result:
            raise TtsForFreeError("API không trả về job localize.")
        return result

    def status(self, job_guid: str) -> dict[str, Any]:
        return self._api("get", STATUS_PATH.format(job_guid=job_guid))

    def wait(self, job_guid: str, label: str, on_step: Callable[[str], None] | None = None) -> dict[str, Any]:
        deadline = time.monotonic() + POLL_TIMEOUT_SECONDS
        last = ""
        while time.monotonic() < deadline:
            self._check_cancelled()
            data = self.status(job_guid)
            status = str(ci_get(data, "status", default="")).lower()
            step = str(ci_get(data, "currentStep", default="")) or status
            if step != last:
                last = step
                self.logger(f"{label}: {step}")
                if on_step:
                    on_step(step)
            if status == STATUS_COMPLETED:
                return data
            if status == STATUS_FAILED:
                raise TtsForFreeError(str(ci_get(data, "errorMessage", default="Job localize bị lỗi.")))
            if ci_get(data, "waitingSpeakerVoices"):
                raise TtsForFreeError(
                    "Job đang chờ chọn giọng từng nhân vật: mở ttsforfree.com (lịch sử Video Localization) để chọn."
                )
            self._sleep(POLL_INTERVAL_SECONDS)
        raise TimeoutError(f"{label}: chưa xong sau {POLL_TIMEOUT_SECONDS // 60} phút.")

    def fetch(self, url: str, path: Path) -> Path:
        """Download a CDN file (no API key sent to the CDN)."""
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_name(path.name + ".part")
        try:
            with requests.get(url, timeout=REQUEST_TIMEOUT_SECONDS, stream=True) as response:
                response.raise_for_status()
                with partial.open("wb") as handle:
                    for chunk in response.iter_content(chunk_size=1024 * 512):
                        self._check_cancelled()
                        if chunk:
                            handle.write(chunk)
            if partial.stat().st_size == 0:
                raise TtsForFreeError(f"File tải về rỗng: {url}")
            partial.replace(path)
        finally:
            partial.unlink(missing_ok=True)
        return path

    # ---------- internals ----------
    def _api(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        response = self.session.request(
            method.upper(), self.base_url + path, json=payload, headers=self._headers(), timeout=REQUEST_TIMEOUT_SECONDS
        )
        try:
            body = response.json()
        except ValueError:
            body = None
        if response.status_code >= 400 or not isinstance(body, dict):
            detail = ci_get(body, "message", "title") if isinstance(body, dict) else None
            if response.status_code in (401, 403):
                detail = detail or "API key không hợp lệ hoặc không có quyền."
            raise TtsForFreeError(
                f"TTS For Free trả lỗi HTTP {response.status_code}: {detail or response.text[:200].strip() or 'không rõ'}"
            )
        result = ci_get(body, "id")
        if isinstance(result, (int, float)) and result != 1:
            raise TtsForFreeError(str(ci_get(body, "message", default="TTS For Free báo lỗi.")))
        data = ci_get(body, "data")
        return data if isinstance(data, dict) else {}


class _CancellableReader:
    """File object for requests' streaming PUT that stops when the user presses Stop."""

    def __init__(self, handle: Any, size: int, check: Callable[[], None]):
        self.handle = handle
        self.size = size
        self.check = check

    def __len__(self) -> int:
        return self.size

    def read(self, amount: int = -1) -> bytes:
        self.check()
        return self.handle.read(amount if amount and amount > 0 else 1024 * 1024)


# ---------- batch ----------
ProgressFn = Callable[[LocalizeItem, str, str], None]  # item, language ("" = whole video), text


def localize_item(
    client: TtsForFreeLocalizeClient,
    item: LocalizeItem,
    root: Path,
    state: LocalizeState,
    *,
    per_language: bool = True,
    original_volume: int | None = None,
    save_audio: bool = True,
    save_source_srt: bool = True,
    progress: ProgressFn | None = None,
) -> dict[str, dict[str, Path]]:
    """Upload (once), create jobs for the languages not done yet, wait and download.
    Returns language -> {"video", "srt", "audio", "source_srt"} for the languages that finished."""
    report = progress or (lambda _item, _lang, _text: None)
    finals = expected_outputs(item, root, per_language)
    todo: list[Target] = []
    for target in item.targets:
        final = finals[target.language]
        if final.is_file() and final.stat().st_size > 0:
            item.outputs[target.language] = _collect(final)
            report(item, target.language, "Đã có sẵn")
        else:
            todo.append(target)
    if not todo:
        return item.outputs

    # Jobs created by an earlier run (not failed) are resumed, the rest are created now.
    resume = {t.language: state.get(item.video, t.language).get("job") for t in todo}
    create = [t for t in todo if not resume[t.language]]
    guids: dict[str, str] = {lang: guid for lang, guid in resume.items() if guid}
    if create:
        report(item, "", "Đang upload...")
        public_url = client.upload(item.video)
        report(item, "", "Đang tạo job...")
        created = client.create(public_url, item.source_language, create, item.duration, original_volume)
        for language, guid in created:
            guids[language] = guid
            state.put(item.video, language, job=guid, source=str(item.video), status="created")
        client.logger(f"{item.video.name}: đã tạo {len(created)} job ({', '.join(l.upper() for l, _ in created)}).")

    errors: list[str] = []
    for target in todo:
        language = target.language
        guid = guids.get(language)
        if not guid:
            errors.append(f"{language.upper()}: API không tạo job cho ngôn ngữ này")
            continue
        label = f"{item.video.name} → {language.upper()}"
        try:
            data = client.wait(guid, label, lambda step, lang=language: report(item, lang, step))
        except (TtsForFreeError, TimeoutError) as exc:
            # Failed for good: forget the job so the next run creates a new one.
            state.put(item.video, language, job="", status="failed", error=str(exc))
            report(item, language, f"Lỗi: {exc}")
            errors.append(f"{language.upper()}: {exc}")
            continue
        report(item, language, "Đang tải về...")
        files = _download(client, data, finals[language], save_audio=save_audio, save_source_srt=save_source_srt)
        state.put(item.video, language, status="done", **{k: str(v) for k, v in files.items()})
        item.outputs[language] = files
        report(item, language, "Xong")
    if errors and not item.outputs:
        raise TtsForFreeError("; ".join(errors))
    return item.outputs


def _download(
    client: TtsForFreeLocalizeClient,
    data: dict[str, Any],
    final: Path,
    *,
    save_audio: bool,
    save_source_srt: bool,
) -> dict[str, Path]:
    video_url = ci_get(data, "finalVideoUrl")
    if not video_url:
        raise TtsForFreeError("Job xong nhưng không có link video.")
    files: dict[str, Path] = {}
    # SRT first: the video file appearing is what marks the language as done.
    srt_url = ci_get(data, "translatedSrtUrl")
    if srt_url:
        files["srt"] = client.fetch(str(srt_url), final.with_suffix(".srt"))
    source_srt = ci_get(data, "sourceSrtUrl")
    if save_source_srt and source_srt:
        language = str(ci_get(data, "sourceLanguage", default="source")).lower() or "source"
        # In a sub folder so "Video → SRT + Title" never mistakes it for the video's (translated) SRT.
        files["source_srt"] = client.fetch(str(source_srt), final.parent / SOURCE_SRT_DIR / f"{final.stem}.{language}.srt")
    audio_url = ci_get(data, "audioUrl")
    if save_audio and audio_url:
        files["audio"] = client.fetch(str(audio_url), final.with_name(f"{final.stem}.voice{guess_extension(str(audio_url))}"))
    files["video"] = client.fetch(str(video_url), final)
    return files


def _collect(final: Path) -> dict[str, Path]:
    files = {"video": final}
    if final.with_suffix(".srt").is_file():
        files["srt"] = final.with_suffix(".srt")
    return files


def default_endpoint() -> str:
    return DEFAULT_ENDPOINT
