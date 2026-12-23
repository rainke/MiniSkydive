"""Qwen-Omni-Realtime WebSocket endpoint builder and image encoder.

Qwen-Omni-Realtime (`dashscope` / `dashscope-intl` / workspace MaaS hosts) uses the
OpenAI-Realtime-style event stream over `/api-ws/v1/realtime`, but with Qwen-specific
session fields (16 kHz PCM input, `qwen3-asr-flash-realtime` transcription) and
`input_image_buffer.append` for live screen frames.
"""
from __future__ import annotations

import base64
import io
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from ..config import LLMConfig, sanitize_api_token, sanitize_ascii_field

QWEN_REALTIME_DEFAULT_MODEL = "qwen3.5-omni-flash-realtime"
_QWEN_REALTIME_PATH = "/api-ws/v1/realtime"
_QWEN_DEFAULT_WS_URL = f"wss://dashscope.aliyuncs.com{_QWEN_REALTIME_PATH}"
_QWEN_INTL_WS_URL = f"wss://dashscope-intl.aliyuncs.com{_QWEN_REALTIME_PATH}"

_QWEN_STALE_DEFAULT_URLS = {
    "",
    "http://127.0.0.1:8000",
    "http://127.0.0.1:8000/v1",
    "http://localhost:8000",
    "http://localhost:8000/v1",
    "https://api.deepseek.com",
    "https://api.deepseek.com/v1",
}

_QWEN_IMAGE_MAX_B64_BYTES = 262144
# Keep the full 1280x720 (720p) screen capture: Qwen's button-level grounding degrades
# noticeably when the screenshot is downscaled further to 960px.
_QWEN_IMAGE_PREFERRED_LONG_SIDE = 1280
_QWEN_IMAGE_FALLBACK_LONG_SIDES = (960, 720, 480, 320)


def build_qwen_realtime_endpoint(cfg: LLMConfig) -> tuple[str, dict[str, str]]:
    """Construct `(ws_url, headers)` for the Qwen-Omni-Realtime WebSocket.

    Auth is carried only in the `Authorization: Bearer <key>` header; the model is the
    only query parameter we add (`?model=...`), and `OpenAI-Beta` must NOT be sent.
    """
    raw_url = sanitize_ascii_field(cfg.base_url).strip()
    model = sanitize_ascii_field(cfg.model)
    if model in ("", "your-vision-model"):
        model = QWEN_REALTIME_DEFAULT_MODEL
    token = sanitize_api_token(cfg.api_key())

    lowered = raw_url.lower()
    if lowered in _QWEN_STALE_DEFAULT_URLS:
        ws_url = _QWEN_DEFAULT_WS_URL
    elif lowered.startswith(("ws://", "wss://")):
        parsed = urlparse(raw_url)
        if parsed.path in ("", "/"):
            parsed = parsed._replace(path=_QWEN_REALTIME_PATH)
        ws_url = urlunparse(parsed)
    elif lowered.startswith(("http://", "https://")):
        parsed = urlparse(raw_url)
        path = parsed.path.rstrip("/")
        host = (parsed.hostname or "").lower()
        if path.endswith(_QWEN_REALTIME_PATH) or path.endswith("/realtime"):
            ws_scheme = "ws" if parsed.scheme == "http" else "wss"
            ws_url = urlunparse(parsed._replace(scheme=ws_scheme))
        elif "dashscope-intl" in host:
            ws_url = _QWEN_INTL_WS_URL
        elif "dashscope" in host or not host:
            ws_url = _QWEN_DEFAULT_WS_URL
        else:
            ws_scheme = "ws" if parsed.scheme == "http" else "wss"
            ws_url = urlunparse(parsed._replace(scheme=ws_scheme, path=_QWEN_REALTIME_PATH))
    else:
        ws_url = _QWEN_DEFAULT_WS_URL

    parsed = urlparse(ws_url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    if model and "model" not in query:
        query["model"] = model
    final_url = urlunparse(parsed._replace(query=urlencode(query)))

    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return final_url, headers


def encode_qwen_image_b64(jpeg_bytes: bytes) -> str | None:
    """Encode a screen JPEG as raw base64 compliant with Qwen `input_image_buffer.append`.

    Qwen rejects data URLs and caps the base64 payload at 256 KB; keep up to a 1280px
    long side (720p) for coordinate accuracy, then step JPEG quality and size down until
    it fits. Larger screenshots are downscaled before compression.
    """
    if not jpeg_bytes:
        return None
    from PIL import Image

    try:
        img = Image.open(io.BytesIO(jpeg_bytes)).convert("RGB")
    except Exception:
        return None

    resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS")
    w, h = img.size
    source_long = max(w, h)
    sizes: list[int] = []
    for max_long in (_QWEN_IMAGE_PREFERRED_LONG_SIDE, *_QWEN_IMAGE_FALLBACK_LONG_SIDES):
        target = min(source_long, max_long)
        if target > 0 and target not in sizes:
            sizes.append(target)

    for target in sizes:
        if target >= source_long:
            candidate = img
        else:
            scale = target / float(source_long)
            candidate = img.resize(
                (max(1, int(round(w * scale))), max(1, int(round(h * scale)))),
                resample,
            )
        for quality in (80, 70, 60, 50, 40, 30, 20):
            buf = io.BytesIO()
            candidate.save(buf, format="JPEG", quality=quality)
            b64 = base64.b64encode(buf.getvalue()).decode("ascii")
            if len(b64) <= _QWEN_IMAGE_MAX_B64_BYTES:
                return b64
    return None
