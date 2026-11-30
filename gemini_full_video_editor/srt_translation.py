"""Batch SRT translation, pronoun context extraction, and consistency review."""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from .gemini_client import GeminiJsonClient


class ModelLimitReached(RuntimeError):
    pass


def is_model_quota_error(exc: Exception) -> bool:
    message = str(exc).lower()
    return any(marker in message for marker in ("429", "quota", "resource_exhausted", "resource exhausted", "rate limit", "too many requests"))


def quota_kind(exc: Exception) -> str:
    """'day' when the daily quota of the model is used up (wait until tomorrow), 'minute' for a
    per-minute / temporary limit (wait a little), '' when the error is not about quota."""
    if not is_model_quota_error(exc):
        return ""
    squashed = re.sub(r"[^a-z]", "", str(exc).lower())
    if "perday" in squashed or "requestsperday" in squashed or "dailylimit" in squashed:
        return "day"
    return "minute"


def retry_after(exc: Exception, default: float = 60.0) -> float:
    """Seconds Gemini asks to wait ('retryDelay': '35s' / 'Please retry in 35.4s')."""
    text = str(exc)
    match = re.search(r"retryDelay['\"]?\s*[:=]\s*['\"]?(\d+(?:\.\d+)?)s", text) or re.search(
        r"retry in (\d+(?:\.\d+)?)\s*s", text, re.IGNORECASE
    )
    if not match:
        return default
    return min(300.0, max(5.0, float(match.group(1)) + 2))


def model_batch_size(model: str, flash_size: int, lite_size: int) -> int:
    return lite_size if "flash-lite" in model.lower() else flash_size


def model_daily_limit(model: str) -> int:
    name = model.lower()
    if "flash-lite" in name and "2.5" not in name:
        return 500
    return 20


class ModelRateGate:
    """Per-model spacing, per-minute cool-downs and conservative per-run request caps.

    A model is only dropped for the run (`exhausted`) when its daily quota is used up; a
    per-minute limit just cools it down for the time Gemini asks. Create one gate per run."""

    def __init__(self, cancel_event: threading.Event):
        self.cancel_event = cancel_event
        self.lock = threading.Lock()
        self.next_at: dict[str, float] = {}
        self.cool_until: dict[str, float] = {}
        self.used: dict[str, int] = {}
        self.exhausted: set[str] = set()

    def is_exhausted(self, model: str) -> bool:
        with self.lock:
            return model in self.exhausted

    def exhaust(self, model: str) -> None:
        with self.lock:
            self.exhausted.add(model)

    def cool_down(self, model: str, seconds: float) -> None:
        with self.lock:
            until = time.monotonic() + seconds
            self.cool_until[model] = max(self.cool_until.get(model, 0.0), until)

    def cooldown_left(self, model: str) -> float:
        with self.lock:
            return max(0.0, self.cool_until.get(model, 0.0) - time.monotonic())

    def acquire(self, model: str, rpm: int) -> None:
        rpm = max(1, rpm)
        with self.lock:
            if model in self.exhausted:
                raise ModelLimitReached(f"{model} đã hết quota ngày trong lượt chạy này.")
            if self.used.get(model, 0) >= model_daily_limit(model):
                self.exhausted.add(model)
                raise ModelLimitReached(f"{model} đã đạt giới hạn request/ngày cấu hình cho lượt chạy này.")
            now = time.monotonic()
            slot = max(now, self.next_at.get(model, now), self.cool_until.get(model, now))
            self.next_at[model] = slot + 60.0 / rpm
            self.used[model] = self.used.get(model, 0) + 1
        if self.cancel_event.wait(max(0.0, slot - now)):
            raise InterruptedError("Stopped by user.")


@dataclass
class SrtCue:
    ordinal: int
    number: str
    timing: str
    source: str
    prefix: list[str]
    translated: str = ""


@dataclass
class SrtDocument:
    path: Path
    cues: list[SrtCue]
    blocks: list[tuple[str, int | None]]

    def render(self, translations: dict[int, str] | None = None) -> str:
        translations = translations or {}
        cues_by_ordinal = {cue.ordinal: cue for cue in self.cues}
        output: list[str] = []
        for raw, ordinal in self.blocks:
            if ordinal is None:
                output.append(raw)
                continue
            cue = cues_by_ordinal[ordinal]
            caption = translations.get(ordinal, cue.translated or cue.source)
            output.append("\n".join([*cue.prefix, caption]))
        return "\n\n".join(block for block in output if block.strip()).strip() + "\n"


TIMING_RE = re.compile(r"^\s*(\d{2,}:\d{2}:\d{2}[,.]\d{3}\s*-->\s*\d{2,}:\d{2}:\d{2}[,.]\d{3}.*)$")


def parse_document(path: Path, text: str) -> SrtDocument:
    blocks: list[tuple[str, int | None]] = []
    cues: list[SrtCue] = []
    for raw in re.split(r"\n\s*\n", text.replace("\r\n", "\n").replace("\r", "\n").strip()):
        lines = raw.splitlines()
        timing_index = next((index for index, line in enumerate(lines) if TIMING_RE.match(line)), -1)
        if timing_index < 0 or timing_index + 1 >= len(lines):
            if raw.strip():
                blocks.append((raw, None))
            continue
        ordinal = len(cues) + 1
        number = lines[timing_index - 1].strip() if timing_index else str(ordinal)
        cues.append(SrtCue(
            ordinal=ordinal,
            number=number,
            timing=lines[timing_index],
            source="\n".join(lines[timing_index + 1:]).strip(),
            prefix=lines[:timing_index + 1],
        ))
        blocks.append((raw, ordinal))
    if not cues:
        raise ValueError(f"Không tìm thấy cue SRT hợp lệ trong {path.name}.")
    return SrtDocument(path, cues, blocks)


def chunk_cues(cues: Sequence[SrtCue], batch_size: int) -> list[list[SrtCue]]:
    size = max(1, min(500, batch_size))
    return [list(cues[index:index + size]) for index in range(0, len(cues), size)]


def extract_context(
    client: GeminiJsonClient,
    document: SrtDocument,
    target_language: str,
) -> dict[str, Any]:
    source = "\n".join(f"[{cue.ordinal}] {cue.source}" for cue in document.cues)
    prompt = f"""
Đọc phụ đề nguồn để chuẩn bị dịch sang {target_language}. Chỉ rút context, chưa dịch.
Xác định nhân vật/người nói, giới tính nếu có bằng chứng, quan hệ giữa họ, cách gọi/xưng hô
theo ngôi của ngôn ngữ đích, mức trang trọng, tên riêng và thuật ngữ cần giữ nhất quán.
Nếu thiếu căn cứ, ghi rõ điểm chưa biết và chọn cách dịch trung tính; tuyệt đối không tự đoán giới tính.
Trả JSON tiếng Việt:
{{"context":"tóm tắt bối cảnh và người nói","pronoun_rules":["quy tắc xưng hô cụ thể"],"glossary":[{{"source":"...","translation":"...","note":"..."}}],"uncertain":["điểm cần giữ trung tính"]}}

FILE: {document.path.name}
NGÔN NGỮ ĐÍCH: {target_language}
PHỤ ĐỀ NGUỒN:
{source}
""".strip()
    result = client.generate_json(prompt, f"SRT context {document.path.name}", max_output_tokens=6000)
    if not isinstance(result, dict):
        raise RuntimeError(f"Gemini trả context không đúng định dạng cho {document.path.name}.")
    return result


def translate_chunk(
    client: GeminiJsonClient,
    cues: Sequence[SrtCue],
    context: dict[str, Any],
    target_language: str,
    file_name: str,
    batch_number: int | str,
    allow_partial: bool = False,
) -> dict[int, str]:
    """Translations by cue ordinal. With allow_partial the cues Gemini skipped are simply left
    out (the caller asks again for those only); otherwise a missing cue raises."""
    cue_payload = [{"cue_id": cue.ordinal, "text": cue.source} for cue in cues]
    prompt = f"""
Dịch các caption bên dưới sang {target_language}. Giữ đúng nghĩa, sắc thái, độ dài phù hợp thời lượng
hiển thị, tên riêng và thuật ngữ trong glossary. Áp dụng nhất quán context và quy tắc xưng hô.
Không dịch cue_id. Không thêm giải thích, Markdown hay cue mới. Giữ nguyên tag/markup như <i>, <b>,
[SFX], tên người nói và dấu ngoặc khi có thể. Chỉ trả JSON dạng:
{{"translations":[{{"cue_id":1,"text":"caption đã dịch"}}]}}

CONTEXT XƯNG HÔ / THUẬT NGỮ:
{context}

FILE: {file_name} | BATCH: {batch_number}
CAPTION:
{cue_payload}
""".strip()
    result = client.generate_json(prompt, f"SRT {file_name} batch {batch_number}", max_output_tokens=16000)
    if not isinstance(result, dict) or not isinstance(result.get("translations"), list):
        raise RuntimeError(f"Gemini trả bản dịch batch {batch_number} không đúng định dạng.")
    expected = {cue.ordinal for cue in cues}
    translated: dict[int, str] = {}
    for item in result["translations"]:
        if not isinstance(item, dict):
            continue
        try:
            cue_id = int(item.get("cue_id"))
        except (TypeError, ValueError):
            continue
        value = str(item.get("text", "")).strip()
        if cue_id in expected and value:
            translated[cue_id] = value
    missing = expected - translated.keys()
    if missing and not allow_partial:
        raise RuntimeError(f"Thiếu bản dịch cho cue {', '.join(map(str, sorted(missing)[:12]))}.")
    return translated


def review_pronouns(
    client: GeminiJsonClient,
    document: SrtDocument,
    translations: dict[int, str],
    context: dict[str, Any],
    target_language: str,
) -> list[dict[str, Any]]:
    source = [{"cue_id": cue.ordinal, "text": cue.source} for cue in document.cues]
    translated = [{"cue_id": cue.ordinal, "text": translations.get(cue.ordinal, "")} for cue in document.cues]
    prompt = f"""
Rà TOÀN BỘ bản dịch SRT sang {target_language}, đặc biệt cách xưng hô, đại từ, kính ngữ,
quan hệ nhân vật và tính nhất quán giữa các cue. So sánh các cue xa nhau trong cả file.
Chỉ đánh dấu lỗi có bằng chứng từ source/context; không đánh dấu khác biệt phong cách tùy chọn.
Không tự sửa. Với mỗi lỗi, trả cue_id, source, current_text, problem, suggested_text, confidence
(high/medium/low). Nếu không có lỗi, issues là []. Trả JSON:
{{"issues":[{{"cue_id":1,"source":"...","current_text":"...","problem":"...","suggested_text":"...","confidence":"high"}}]}}

CONTEXT XƯNG HÔ:
{context}

NGUỒN ĐẦY ĐỦ:
{source}

BẢN DỊCH ĐẦY ĐỦ:
{translated}
""".strip()
    result = client.generate_json(prompt, f"SRT pronoun review {document.path.name}", max_output_tokens=10000)
    if not isinstance(result, dict) or not isinstance(result.get("issues", []), list):
        raise RuntimeError(f"Gemini rà xưng hô không đúng định dạng cho {document.path.name}.")
    valid = {cue.ordinal for cue in document.cues}
    cue_numbers = {cue.ordinal: cue.number for cue in document.cues}
    issues: list[dict[str, Any]] = []
    for item in result.get("issues", []):
        if not isinstance(item, dict):
            continue
        try:
            cue_id = int(item.get("cue_id"))
        except (TypeError, ValueError):
            continue
        if cue_id in valid:
            issues.append({
                "cue_id": cue_id,
                "cue_number": cue_numbers[cue_id],
                "source": str(item.get("source", "")),
                "current_text": str(item.get("current_text", translations.get(cue_id, ""))),
                "problem": str(item.get("problem", "")),
                "suggested_text": str(item.get("suggested_text", "")),
                "confidence": str(item.get("confidence", "medium")),
                "selected": True,
            })
    return issues


def fix_pronouns(
    client: GeminiJsonClient,
    selected_issues: Sequence[dict[str, Any]],
    context: dict[str, Any],
    target_language: str,
    custom_prompt: str,
) -> dict[int, str]:
    payload = [
        {key: issue.get(key, "") for key in ("cue_id", "source", "current_text", "problem", "suggested_text")}
        for issue in selected_issues
    ]
    prompt = f"""
Sửa CHỈ cách xưng hô/đại từ/kính ngữ trong các cue được chọn. Giữ nguyên nội dung và mọi phần
không liên quan. Dùng context xưng hô bên dưới. Không thay cue_id, không sửa timestamp.
Trả JSON duy nhất: {{"fixes":[{{"cue_id":1,"text":"caption đã sửa"}}]}}

HƯỚNG DẪN SỬA RIÊNG:
{custom_prompt}

CONTEXT:
{context}

CÁC CUE ĐƯỢC CHỌN:
{payload}
""".strip()
    result = client.generate_json(prompt, "SRT fix selected pronouns", max_output_tokens=6000)
    if not isinstance(result, dict) or not isinstance(result.get("fixes"), list):
        raise RuntimeError("Gemini trả kết quả sửa xưng hô không đúng định dạng.")
    allowed = {int(issue["cue_id"]) for issue in selected_issues}
    fixes: dict[int, str] = {}
    for item in result["fixes"]:
        if not isinstance(item, dict):
            continue
        try:
            cue_id = int(item.get("cue_id"))
        except (TypeError, ValueError):
            continue
        text = str(item.get("text", "")).strip()
        if cue_id in allowed and text:
            fixes[cue_id] = text
    if allowed - fixes.keys():
        raise RuntimeError("Gemini chưa trả bản sửa cho đủ các cue đã chọn.")
    return fixes

