"""AI thumbnail from the Gemini-written thumbnail_prompt: Gemini image models or fal.ai FLUX
(same models as the TTSForFree video tool). The image is cropped to 1920x1080 (1080x1920 for
vertical videos / Shorts) and saved as a JPEG of at most 2 MB (YouTube accepts up to 50 MB)."""

from __future__ import annotations

import io
import json
import threading
from pathlib import Path
from typing import Callable

from .api_keys import ensure_key, is_quota_error, keys_for, next_fallback, note_for
from .gemini_client import ensure_google_genai, genai, retryable_error, types
from .media_utils import probe_media

try:
    import requests
except ImportError:  # Reported when a fal.ai model is used.
    requests = None  # type: ignore[assignment]

try:
    from PIL import Image
except ImportError:  # Without Pillow the image is saved as returned (not resized).
    Image = None  # type: ignore[assignment]


# label -> provider + model; the first one is the default.
THUMBNAIL_MODELS: dict[str, dict[str, str]] = {
    "Gemini 3 Pro Image (chữ đẹp nhất)": {"provider": "gemini", "id": "gemini-3-pro-image"},
    "Gemini 3.1 Flash Image": {"provider": "gemini", "id": "gemini-3.1-flash-image"},
    "Gemini 3.1 Flash Lite Image (rẻ nhất)": {"provider": "gemini", "id": "gemini-3.1-flash-lite-image"},
    "fal.ai FLUX.1 Kontext": {"provider": "fal", "id": "fal-ai/flux-pro/kontext/text-to-image", "family": "kontext"},
    "fal.ai FLUX.1 Dev": {"provider": "fal", "id": "fal-ai/flux/dev", "family": "flux"},
}
PROVIDER_NAMES = {"gemini": "Gemini", "fal": "fal.ai"}
RETRY_DELAYS = (5, 15, 30)
FAL_TIMEOUT_SECONDS = 180
# Kept small for fast uploads; thumbnails.set itself takes up to 50 MB since 2026-09.
MAX_THUMBNAIL_BYTES = 2 * 1024 * 1024
# The TTSForFree tool kept its fal.ai key in its own settings before the shared key store.
LEGACY_FAL_SETTINGS = Path(__file__).resolve().parents[1] / "gemini_ttsforfree_video_tool.settings.json"


def provider_of(model_label: str) -> str:
    return THUMBNAIL_MODELS.get(model_label, {}).get("provider", "gemini")


def import_legacy_fal_key() -> None:
    """Bring the fal.ai key typed in the TTSForFree tool into the shared key list once."""
    if keys_for("fal"):
        return
    try:
        key = str(json.loads(LEGACY_FAL_SETTINGS.read_text(encoding="utf-8")).get("fal_api_key", ""))
    except (OSError, ValueError, AttributeError):
        return
    ensure_key("fal", key, "Key từ tool TTSForFree")


def thumbnail_path(video: Path) -> Path:
    return video.with_name(video.stem + "_thumbnail.jpg")


def is_vertical(video: Path) -> bool:
    try:
        info = probe_media(video)
    except Exception:
        return False
    return info.height > info.width > 0


def build_prompt(prompt: str, vertical: bool) -> str:
    shape = "vertical 9:16 (1080x1920)" if vertical else "horizontal 16:9 (1920x1080)"
    # Shorts / TikTok draw their title and buttons over the bottom and the right edge.
    safe = (
        "Keep the bottom quarter and the right edge free of text and key details; "
        "put the text in the upper part, below the top 12%. "
        if vertical
        else "Keep the bottom-right corner free (video length badge). "
    )
    return (
        f"{prompt.strip()}\n\n"
        f"Create exactly one finished YouTube thumbnail image, {shape}. {safe}"
        "Eye-catching and instantly readable at small size on a phone: one clear focal subject, "
        "strong emotion, bold high-contrast colors, crisp sharp focus, clean uncluttered background "
        "with depth, professional lighting. If the prompt quotes overlay text, render exactly that "
        "text, correctly spelled with all accents, in huge bold clean letters with a thick outline, "
        "and no other text. No watermark, no logo, no borders, no YouTube interface elements."
    )


def fallback_prompt(title: str, description: str = "") -> str:
    """Build a useful thumbnail prompt from the video's title and description."""
    context = " ".join(description.split())[:1200]
    return (
        f'A high click-through YouTube thumbnail for a video titled "{title.strip()}". '
        + (f"Video description/context: {context}. " if context else "")
        + "Show the most dramatic, concrete visual idea of that topic as one large subject with an "
        + "expressive emotion, cinematic lighting and a saturated high-contrast color palette."
    )


class ThumbnailGenerator:
    def __init__(
        self,
        model_label: str,
        api_key: str,
        logger: Callable[[str], None],
        cancel_event: threading.Event,
    ):
        if model_label not in THUMBNAIL_MODELS:
            raise ValueError(f"Model thumbnail không hợp lệ: {model_label}")
        self.model = THUMBNAIL_MODELS[model_label]
        self.provider = self.model["provider"]
        self.api_key = api_key.strip()
        if not self.api_key:
            raise ValueError(f"Chưa có {PROVIDER_NAMES[self.provider]} API key.")
        if self.provider == "gemini":
            ensure_google_genai()
        elif requests is None:
            raise RuntimeError("Thiếu thư viện requests. Chạy: pip install -U requests")
        self.logger = logger
        self.cancel_event = cancel_event

    def generate(self, prompt: str, output: Path, vertical: bool) -> Path:
        full_prompt = build_prompt(prompt, vertical)
        tried = {self.api_key}
        attempt = 0
        while True:
            if self.cancel_event.is_set():
                raise InterruptedError("Stopped by user.")
            attempt += 1
            try:
                data = self._gemini(full_prompt, vertical) if self.provider == "gemini" else self._fal(full_prompt, vertical)
                return save_thumbnail(data, output, vertical)
            except InterruptedError:
                raise
            except Exception as exc:
                if self.provider == "gemini" and is_quota_error(exc) and self._switch_key(tried):
                    attempt = 0
                    continue
                if attempt > len(RETRY_DELAYS) or not retryable_error(exc):
                    raise
                delay = RETRY_DELAYS[attempt - 1]
                self.logger(f"Lỗi tạo thumbnail: {exc}. Thử lại sau {delay} giây...")
                if self.cancel_event.wait(delay):
                    raise InterruptedError("Stopped by user.")

    def _switch_key(self, tried: set[str]) -> bool:
        new_key = next_fallback("gemini", tried)
        if not new_key:
            return False
        tried.add(new_key)
        self.logger(f"Key {note_for('gemini', self.api_key)} hết quota → chuyển sang key {note_for('gemini', new_key)}")
        self.api_key = new_key
        return True

    def _gemini(self, prompt: str, vertical: bool) -> bytes:
        # Keep the client referenced for the whole call: a temporary Client is closed by
        # google-genai once it is garbage collected ("client has been closed").
        client = genai.Client(api_key=self.api_key)
        response = client.models.generate_content(
            model=self.model["id"],
            contents=prompt,
            config=types.GenerateContentConfig(
                response_modalities=["IMAGE"],
                image_config=types.ImageConfig(aspect_ratio="9:16" if vertical else "16:9"),
            ),
        )
        texts: list[str] = []
        for candidate in getattr(response, "candidates", None) or []:
            for part in getattr(getattr(candidate, "content", None), "parts", None) or []:
                inline = getattr(part, "inline_data", None)
                if inline is not None and getattr(inline, "data", None):
                    return bytes(inline.data)
                if getattr(part, "text", None):
                    texts.append(part.text)
        reason = " ".join(texts)[:300]
        raise RuntimeError(f"{self.model['id']} không trả về ảnh" + (f": {reason}" if reason else "."))

    def _fal(self, prompt: str, vertical: bool) -> bytes:
        body: dict[str, object] = {"prompt": prompt, "num_images": 1, "output_format": "png"}
        if self.model.get("family") == "kontext":
            body["aspect_ratio"] = "9:16" if vertical else "16:9"
        else:
            body["image_size"] = "portrait_16_9" if vertical else "landscape_16_9"
        response = requests.post(
            f"https://fal.run/{self.model['id']}",
            headers={"Authorization": f"Key {self.api_key}", "Content-Type": "application/json"},
            json=body,
            timeout=FAL_TIMEOUT_SECONDS,
        )
        if response.status_code >= 400:
            raise RuntimeError(f"fal.ai {response.status_code}: {response.text[:300]}")
        images = response.json().get("images") or []
        url = images[0].get("url", "") if images and isinstance(images[0], dict) else ""
        if not url:
            raise RuntimeError("fal.ai không trả về ảnh.")
        download = requests.get(url, timeout=FAL_TIMEOUT_SECONDS)
        download.raise_for_status()
        return download.content


def save_thumbnail(data: bytes, output: Path, vertical: bool) -> Path:
    """Center-crop to the exact thumbnail size and keep the JPEG under 2 MB."""
    output.parent.mkdir(parents=True, exist_ok=True)
    if Image is None:
        output.write_bytes(data)
        return output
    width, height = (1080, 1920) if vertical else (1920, 1080)
    image = Image.open(io.BytesIO(data)).convert("RGB")
    scale = max(width / image.width, height / image.height)
    image = image.resize((round(image.width * scale), round(image.height * scale)), Image.LANCZOS)
    left = (image.width - width) // 2
    top = (image.height - height) // 2
    image = image.crop((left, top, left + width, top + height))
    for quality in (95, 90, 85, 80, 70, 60):
        buffer = io.BytesIO()
        image.save(buffer, "JPEG", quality=quality, optimize=True)
        if buffer.tell() <= MAX_THUMBNAIL_BYTES:
            break
    output.write_bytes(buffer.getvalue())
    return output
