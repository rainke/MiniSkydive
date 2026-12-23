"""Full-Duplex Realtime WebSocket Bridge for OpenAI Realtime API, Qwen Omni Realtime & Google Gemini Live API.

Runs completely side-by-side with the default `SkyDiveRuntime` HTTP Dual-Mode VLM engine
(zero modification to `runtime.py`, `memory.py`, or `reflector.py`):
  - `openai_realtime`: OpenAI `/v1/realtime` WebSocket (`input_audio_buffer.append` 24kHz PCM16,
    `conversation.item.create` live screen frames & text, `response.text.delta` / `audio_transcript.delta`)
  - `qwen_realtime`: Qwen-Omni-Realtime WebSocket (`session.update` with 16kHz `pcm` input,
    `input_audio_buffer.append` 16kHz PCM16, `input_image_buffer.append` raw base64 JPEG,
    text-only `conversation.item.create` turns and `response.create`). Text-only turns also
    attach the current screenshot by appending a short silent PCM frame + image and committing
    the buffer before `response.create`. WebSocket traffic is
    traced under `runs/<session>/`: `qwen_ws.jsonl` records every JSON event in both directions
    (plus binary frame metadata), and raw binary frames are appended to `qwen_ws_uplink.pcm` /
    `qwen_ws_downlink.pcm`.
  - `gemini_live`: Google `BidiGenerateContent` WebSocket (`realtimeInput` 16kHz PCM16 + live JPEG video frames,
    `clientContent` multi-step GUI continuation, `contextWindowCompression` + `sessionResumption` for 7x24 uptime)
  - Normalizes model coordinates on a `0..1000` grid (`X` horizontal, `Y` vertical) so server-side image
    resizing inside cloud Realtime APIs never causes pixel drift, then maps directly to the session's
    configured `coord_space` and dispatches line-by-line through `_SkydiveWireExecutor`!
"""
from __future__ import annotations

import asyncio
import base64
import importlib.util
import inspect
import json
import time
import urllib.request
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from ..actions.parser import match_instant_clear, parse_action_line
from ..config import LLMConfig, VADConfig, sanitize_api_token, sanitize_ascii_field
from ..types import ActionCommand, ActionResult, ScreenFrame
from .ws_trace import WsTraceLogger


def resolve_realtime_provider(cfg: LLMConfig) -> str | None:
    """Return `'openai_realtime'`, `'gemini_live'`, `'qwen_realtime'`, `'moss_live'`, or `None` (HTTP VLM)."""
    dialect = (cfg.dialect or "").strip().lower()
    model = (cfg.model or "").strip().lower()
    url = (cfg.base_url or "").strip().lower()

    if dialect in ("gemini_live", "gemini-live"):
        return "gemini_live"
    if dialect in ("qwen_realtime", "qwen-realtime", "qwen_omni_realtime", "qwen-omni-realtime"):
        return "qwen_realtime"
    if dialect in ("moss_live", "moss-live"):
        return "moss_live"

    if "bidigeneratecontent" in url or ("gemini" in model and ("-live" in model or "_live" in model or model.endswith("live"))):
        return "gemini_live"
    if "moss-vl" not in model and (
        model.startswith("moss-live") or "api.mosi.cn" in url or "platform.moss.cn" in url
    ):
        return "moss_live"
    if ("qwen" in model and "realtime" in model and "asr" not in model) or (
        "dashscope" in url and "/realtime" in url
    ):
        return "qwen_realtime"
    if dialect in ("openai_realtime", "openai-realtime", "realtime"):
        return "openai_realtime"
    if (url.startswith(("ws://", "wss://")) and "/realtime" in url) or ("realtime" in model and "gemini" not in model):
        return "openai_realtime"
    return None


def _is_loopback_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


def resolve_ws_proxy(ws_url: str) -> str | None:
    """Resolve system/env proxy for WebSocket connections safely on Windows, macOS & Linux.

    On Windows 10/11 (Registry Internet Settings from Clash/v2rayN) and macOS, `getproxies()`
    often returns BOTH `socks` and `https`/`http`. Default `websockets` `proxy=True` prefers
    `socks`, which crashes with `ImportError: python-socks is required` when `python-socks`
    is not installed. Preferring `wss` -> `https` -> `http` uses stdlib HTTP CONNECT cleanly!
    """
    if _is_loopback_url(ws_url):
        return None
    parsed = urlparse(ws_url)
    port = parsed.port or (443 if parsed.scheme == "wss" else 80)
    if parsed.hostname and urllib.request.proxy_bypass(f"{parsed.hostname}:{port}"):
        return None
    proxies = urllib.request.getproxies()
    for scheme in ("wss", "https", "http", "ws"):
        cand = (proxies.get(scheme) or "").strip()
        if cand:
            if cand.startswith("socks") and importlib.util.find_spec("python_socks") is None:
                continue
            return cand
    socks_cand = (proxies.get("socks") or "").strip()
    if socks_cand and importlib.util.find_spec("python_socks") is not None:
        if socks_cand.startswith("http://"):
            return "socks5h://" + socks_cand[7:]
        return socks_cand
    return None


_STALE_DEFAULT_URLS = {
    "",
    "http://127.0.0.1:8000",
    "http://127.0.0.1:8000/v1",
    "http://localhost:8000",
    "http://localhost:8000/v1",
    "https://api.deepseek.com",
    "https://api.deepseek.com/v1",
}


def build_realtime_endpoint(cfg: LLMConfig, provider: str) -> tuple[str, dict[str, str]]:
    """Construct `(ws_url, headers)` for the active realtime provider."""
    if provider == "qwen_realtime":
        from .qwen_realtime import build_qwen_realtime_endpoint

        return build_qwen_realtime_endpoint(cfg)
    if provider == "moss_live":
        from .moss_live import build_moss_realtime_endpoint

        return build_moss_realtime_endpoint(cfg)

    raw_url = sanitize_ascii_field(cfg.base_url).rstrip("/")
    model = sanitize_ascii_field(cfg.model)
    if model in ("", "your-vision-model"):
        model = "gemini-2.0-flash-live-001" if provider == "gemini_live" else "gpt-4o-realtime-preview"
    token = sanitize_api_token(cfg.api_key())

    if provider == "gemini_live":
        if raw_url.startswith(("ws://", "wss://")) and "/v1/realtime" not in raw_url.lower():
            ws_url = raw_url
        else:
            ws_url = (
                "wss://generativelanguage.googleapis.com/ws/"
                "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
            )
        parsed = urlparse(ws_url)
        q = dict(parse_qsl(parsed.query, keep_blank_values=True))
        if token and "key" not in q:
            q["key"] = token
        final_url = urlunparse(parsed._replace(query=urlencode(q)))
        headers: dict[str, str] = {}
        if token:
            headers["x-goog-api-key"] = token
        return final_url, headers

    # OpenAI Realtime (`/v1/realtime?model=...`)
    if raw_url.lower() in _STALE_DEFAULT_URLS or "generativelanguage.googleapis.com" in raw_url.lower():
        ws_url = "wss://api.openai.com/v1/realtime"
    elif raw_url.startswith(("ws://", "wss://")):
        ws_url = raw_url
        if not urlparse(ws_url).path or urlparse(ws_url).path == "/":
            ws_url = ws_url.rstrip("/") + "/v1/realtime"
    else:
        scheme_ws = "ws://" if raw_url.startswith("http://") else "wss://"
        stripped = raw_url.removeprefix("https://").removeprefix("http://") or "api.openai.com/v1"
        if not stripped.endswith("/realtime"):
            if stripped.endswith("/v1"):
                stripped = stripped + "/realtime"
            else:
                stripped = stripped.rstrip("/") + "/v1/realtime"
        ws_url = scheme_ws + stripped

    parsed = urlparse(ws_url)
    q = dict(parse_qsl(parsed.query, keep_blank_values=True))
    if model and "model" not in q:
        q["model"] = model
    final_url = urlunparse(parsed._replace(query=urlencode(q)))
    headers = {"OpenAI-Beta": "realtime=v1"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return final_url, headers


def build_realtime_system_prompt() -> str:
    return (
        "You are MiniSkydive, a real-time 7x24 desktop & mobile visual AI companion with direct GUI control.\n"
        "Output ONLY executable action lines (one command per line, NO markdown fences, NO prose explanations).\n"
        "All screen coordinates use a 0..1000 normalized grid where X is HORIZONTAL (0=left, 1000=right) "
        "and Y is VERTICAL (0=top, 1000=bottom).\n"
        "Allowed commands:\n"
        '  say "concise spoken/caption reply in user\'s language"\n'
        "  click X Y left\n"
        "  double_click X Y\n"
        "  right_click X Y\n"
        "  move X Y\n"
        "  drag X1 Y1 X2 Y2\n"
        "  scroll X Y DX DY\n"
        '  type "text to enter"\n'
        "  press ctrl+l\n"
        '  open_app "App Name"\n'
        '  open_url "https://..."\n'
        "  stroke X1 Y1 X2 Y2 X3 Y3 ...\n"
        "  circle CX CY R\n"
        '  label X Y "callout"\n'
        "  clear\n"
        "  wait 400\n"
        '  done "brief summary"\n'
        "  noop\n"
        "Rules:\n"
        "1. When answering a question or greeting without needing GUI clicks, emit `say \"...\"` followed by `done \"answered\"`.\n"
        "2. When performing GUI steps that change the screen (e.g. open_app, click), emit the immediate safe action(s) and stop so you can verify the updated screenshot on the next turn before emitting `done`.\n"
        "3. Always put horizontal X first and vertical Y second (`click X Y left`)."
    )


def _convert_norm1000_cmd_to_session_space(
    cmd: ActionCommand,
    frame: ScreenFrame | None,
    session_coord_space: str,
) -> ActionCommand:
    """Convert `0..1000` normalized model coordinates to pixel coordinates when session uses `coord_space='pixel'`."""
    if session_coord_space != "pixel":
        return cmd
    w = frame.width if frame and frame.width > 0 else 1280
    h = frame.height if frame and frame.height > 0 else 800

    def _mx(v: Any) -> int:
        f = float(v)
        # If model already emitted >1000 raw pixel, clamp within frame width
        if f > 1000.0:
            return max(0, min(w - 1, int(round(f))))
        return max(0, min(w - 1, int(round((max(0.0, min(1000.0, f)) / 1000.0) * max(1, w - 1)))))

    def _my(v: Any) -> int:
        f = float(v)
        if f > 1000.0:
            return max(0, min(h - 1, int(round(f))))
        return max(0, min(h - 1, int(round((max(0.0, min(1000.0, f)) / 1000.0) * max(1, h - 1)))))

    args = dict(cmd.args)
    if "x" in args and "y" in args and args["x"] is not None and args["y"] is not None:
        args["x"], args["y"] = _mx(args["x"]), _my(args["y"])
    if "x1" in args and "y1" in args:
        args["x1"], args["y1"] = _mx(args["x1"]), _my(args["y1"])
    if "x2" in args and "y2" in args:
        args["x2"], args["y2"] = _mx(args["x2"]), _my(args["y2"])
    if "cx" in args and "cy" in args:
        args["cx"], args["cy"] = _mx(args["cx"]), _my(args["cy"])
        if "r" in args:
            args["r"] = max(2, int(round(float(args["r"]) / 1000.0 * min(w, h))))
        if "rx" in args:
            args["rx"] = max(2, int(round(float(args["rx"]) / 1000.0 * w)))
        if "ry" in args:
            args["ry"] = max(2, int(round(float(args["ry"]) / 1000.0 * h)))
    if "points" in args and isinstance(args["points"], list):
        args["points"] = [(_mx(px), _my(py)) for px, py in args["points"]]
    return ActionCommand(verb=cmd.verb, args=args, raw=cmd.raw)


_NON_GUI_VERBS = {"say", "done", "noop", "clear", "pen", "marker", "label", "caption"}
# 100 ms of silence at 16 kHz mono PCM16; satisfies Qwen's "audio before image" ordering
# requirement so text-only turns can attach the latest screenshot via `input_image_buffer`.
_QWEN_TEXT_TURN_SILENCE_PCM16 = b"\x00\x00" * 1600


class RealtimeSessionBridge:
    """Bidirectional WebSocket bridge connecting a `SkydiveAppSession` to OpenAI Realtime or Gemini Live."""

    def __init__(
        self,
        *,
        cfg_getter: Callable[[], LLMConfig],
        coord_space_getter: Callable[[], str],
        max_steps_getter: Callable[[], int],
        latest_frame_getter: Callable[[], ScreenFrame | None],
        fresh_frame_capturer: Callable[[int], Awaitable[ScreenFrame | None]],
        action_executor: Callable[[ActionCommand, ScreenFrame | None], Awaitable[ActionResult]],
        event_emitter: Callable[..., Awaitable[None]],
        label_setter: Callable[[str, str | None], Awaitable[None]],
        on_task_open: Callable[[str], Awaitable[None]],
        on_task_close: Callable[[str, str], Awaitable[None]],
        pcm24_to_16k: Callable[[bytes], bytes],
        ws_log_dir: str | Path | None = None,
    ) -> None:
        self._get_cfg = cfg_getter
        self._get_coord_space = coord_space_getter
        self._get_max_steps = max_steps_getter
        self._get_latest_frame = latest_frame_getter
        self._capture_fresh = fresh_frame_capturer
        self._execute_action = action_executor
        self._emit = event_emitter
        self._set_label = label_setter
        self._open_task = on_task_open
        self._close_task = on_task_close
        self._pcm24_to_16k = pcm24_to_16k
        self._ws_log_dir = ws_log_dir
        self._ws_log: WsTraceLogger | None = None

        self.provider: str | None = None
        self._ws: Any = None
        self._conn_task: asyncio.Task[Any] | None = None
        self._ready = asyncio.Event()
        self._send_lock = asyncio.Lock()
        self._closed = False

        self._resume_handle: str | None = None
        self._conn_sig: tuple[str, str, str, str] | None = None
        self._openai_supports_image: bool = True
        self._last_openai_goal: str = ""
        self._last_video_sent_at: float = 0.0
        self._frame_dirty_for_openai: bool = True
        self._last_openai_frame_seq: int = -1
        self._qwen_audio_sent: bool = False
        self._qwen_pending_frame: ScreenFrame | None = None
        self._last_qwen_image_sent_at: float = 0.0
        self._qwen_commit_event = asyncio.Event()
        self._qwen_commit_error: str | None = None
        self._qwen_vad: Any = None
        self._qwen_voice_active: bool = False
        self._qwen_voice_commit_event = asyncio.Event()
        self._qwen_voice_commit_error: str | None = None
        self._qwen_voice_commit_task: asyncio.Task[Any] | None = None
        self._qwen_response_pending: bool = False
        self._qwen_audio_preroll = bytearray()

        # Current turn / multi-step task tracking
        self._line_buf: str = ""
        self._turn_acted_gui: bool = False
        self._turn_saw_terminal: bool = False
        self._turn_any_cmd: bool = False
        self._step_count: int = 0
        self._turn_cancelled: bool = False
        self._active_turn_opened_task: bool = False
        self._gemini_transcript_buf: str = ""
        self._exec_queue: asyncio.Queue[str | None] = asyncio.Queue()
        self._exec_worker_task: asyncio.Task[Any] | None = None
        self._turn_t0: float = 0.0
        self.last_ttft_ms: float | None = None

    def active_provider(self) -> str | None:
        return resolve_realtime_provider(self._get_cfg())

    def _config_signature(self, prov: str) -> tuple[str, str, str, str]:
        cfg = self._get_cfg()
        ws_url, _ = build_realtime_endpoint(cfg, prov)
        return (prov, ws_url, sanitize_ascii_field(cfg.model), sanitize_api_token(cfg.api_key()))

    async def on_config_updated(self) -> None:
        prov = self.active_provider()
        if prov is None:
            await self._teardown_socket()
            self._conn_sig = None
            return
        if self._conn_sig is not None and self._config_signature(prov) != self._conn_sig:
            await self._teardown_socket()
            self._conn_sig = None

    async def ensure_connected(self) -> bool:
        prov = self.active_provider()
        if prov is None or self._closed:
            return False
        sig = self._config_signature(prov)
        if (
            self._ws is not None
            and self.provider == prov
            and self._conn_sig == sig
            and self._conn_task is not None
            and not self._conn_task.done()
        ):
            return True
        await self._teardown_socket()
        self.provider = prov
        self._conn_sig = sig
        self._openai_supports_image = True
        self._ready.clear()
        self._conn_task = asyncio.create_task(self._connection_loop(prov, sig))
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=8.0)
            return self._ws is not None
        except TimeoutError:
            return False

    async def _teardown_socket(self) -> None:
        ws = self._ws
        self._ws = None
        self._ready.clear()
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
        if self._conn_task is not None and not self._conn_task.done():
            self._conn_task.cancel()
            await asyncio.gather(self._conn_task, return_exceptions=True)
        self._conn_task = None
        if self._exec_worker_task is not None and not self._exec_worker_task.done():
            self._exec_worker_task.cancel()
            await asyncio.gather(self._exec_worker_task, return_exceptions=True)
        self._exec_worker_task = None
        await self._reset_qwen_voice()

    async def _reset_qwen_voice(self, *, reset_vad: bool = True) -> None:
        self._qwen_voice_active = False
        self._qwen_response_pending = False
        task = self._qwen_voice_commit_task
        self._qwen_voice_commit_task = None
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if reset_vad and self._qwen_vad is not None:
            self._qwen_vad.reset()
        self._qwen_audio_preroll.clear()

    async def aclose(self) -> None:
        self._closed = True
        try:
            await self._teardown_socket()
        finally:
            if self._ws_log is not None:
                self._ws_log.close()

    def _ensure_ws_log(self, provider: str) -> WsTraceLogger | None:
        if provider != "qwen_realtime" or self._ws_log_dir is None:
            return None
        if self._ws_log is None:
            self._ws_log = WsTraceLogger(
                self._ws_log_dir,
                prefix="qwen_ws",
                label="qwen_realtime",
            )
        return self._ws_log

    async def _ws_send(self, obj: dict[str, Any]) -> bool:
        ws = self._ws
        if ws is None:
            return False
        raw = json.dumps(obj, ensure_ascii=False)
        ws_log = self._ws_log if self.provider == "qwen_realtime" else None
        async with self._send_lock:
            if ws_log is not None:
                ws_log.log_outgoing_json(obj, raw)
            try:
                await ws.send(raw)
                return True
            except Exception as exc:
                if ws_log is not None:
                    ws_log.log_send_error(
                        "out",
                        exc,
                        action=str(obj.get("type") or obj.get("action") or ""),
                    )
                return False

    def _reset_turn_state(self, *, reset_steps: bool = False) -> None:
        self._line_buf = ""
        self._turn_acted_gui = False
        self._turn_saw_terminal = False
        self._turn_any_cmd = False
        self._turn_cancelled = False
        self._turn_t0 = time.perf_counter()
        self.last_ttft_ms = None
        if reset_steps:
            self._step_count = 0

    async def cancel_current(self, reason: str = "user_stop", *, reset_vad: bool = True) -> None:
        self._turn_cancelled = True
        self._line_buf = ""
        while not self._exec_queue.empty():
            try:
                self._exec_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        if self.provider == "qwen_realtime":
            await self._reset_qwen_voice(reset_vad=reset_vad)
        if self.provider in ("openai_realtime", "qwen_realtime") and self._ws is not None:
            await self._ws_send({"type": "response.cancel"})
            await self._ws_send({"type": "input_audio_buffer.clear"})
        if self._active_turn_opened_task:
            self._active_turn_opened_task = False
            await self._close_task("cancelled", reason)

    async def push_audio_24k(self, pcm24k: bytes) -> None:
        if not pcm24k or not await self.ensure_connected():
            return
        if self.provider == "gemini_live":
            pcm16k = self._pcm24_to_16k(pcm24k)
            b64 = base64.b64encode(pcm16k).decode("ascii")
            await self._ws_send(
                {
                    "realtimeInput": {
                        "audio": {
                            "mimeType": "audio/pcm;rate=16000",
                            "data": b64,
                        }
                    }
                }
            )
        elif self.provider == "openai_realtime":
            b64 = base64.b64encode(pcm24k).decode("ascii")
            await self._ws_send({"type": "input_audio_buffer.append", "audio": b64})
        elif self.provider == "qwen_realtime":
            await self._push_qwen_audio(pcm24k)

    async def _push_qwen_audio(self, pcm24k: bytes) -> None:
        # Qwen runs in Manual mode: stream only locally-detected speech and commit at speech end.
        if not await self.ensure_connected():
            return
        pcm16k = self._pcm24_to_16k(pcm24k)
        if len(pcm16k) % 2:
            pcm16k = pcm16k[: len(pcm16k) - 1]
        if not pcm16k:
            return
        vad = self._ensure_qwen_vad()
        if vad is None:
            return
        events = vad.feed(pcm16k)
        if not events:
            if not self._qwen_voice_active:
                self._append_qwen_preroll(pcm16k)
            return
        to_send = bytearray()
        started = False
        ended = False
        end_duration_ms = 0.0
        for ev in events:
            if ev.kind == "speech_start":
                started = True
                to_send.extend(ev.pcm)
            elif ev.kind == "speech_chunk":
                to_send.extend(ev.pcm)
            elif ev.kind == "speech_end":
                ended = True
                end_duration_ms = float(getattr(ev, "duration_ms", 0.0) or 0.0)
        if started:
            if self._qwen_audio_preroll:
                to_send = bytearray(self._qwen_audio_preroll) + to_send
            self._qwen_audio_preroll.clear()
        elif not self._qwen_voice_active and not ended:
            self._append_qwen_preroll(pcm16k)
        if ended:
            self._qwen_audio_preroll.clear()
        if started:
            print("[REALTIME:qwen_realtime] local VAD speech_start", flush=True)
            await self.cancel_current(reason="barge_in", reset_vad=False)
            self._reset_turn_state(reset_steps=True)
            await self._emit("live.activity", who="user", active=True)
            await self._set_label("Listening", None)
            self._qwen_voice_active = True
            self._qwen_audio_sent = True
        if to_send:
            b64 = base64.b64encode(bytes(to_send)).decode("ascii")
            sent = await self._ws_send({"type": "input_audio_buffer.append", "audio": b64})
            if sent and started and self._qwen_pending_frame is not None:
                pending = self._qwen_pending_frame
                self._qwen_pending_frame = None
                await self._send_qwen_image(pending)
        if ended:
            print(f"[REALTIME:qwen_realtime] local VAD speech_end ({end_duration_ms:.0f}ms) -> commit", flush=True)
            self._qwen_voice_active = False
            await self._emit("live.activity", who="user", active=False)
            self._turn_t0 = time.perf_counter()
            self._qwen_voice_commit_error = None
            self._qwen_voice_commit_event.clear()
            await self._ws_send({"type": "input_audio_buffer.commit"})
            self._qwen_voice_commit_task = asyncio.create_task(self._finish_qwen_voice_turn())

    def _append_qwen_preroll(self, pcm16: bytes) -> None:
        self._qwen_audio_preroll.extend(pcm16)
        max_preroll = 6400  # 200 ms of 16 kHz mono PCM16
        if len(self._qwen_audio_preroll) > max_preroll:
            del self._qwen_audio_preroll[: len(self._qwen_audio_preroll) - max_preroll]

    def _ensure_qwen_vad(self) -> Any:
        if self._qwen_vad is not None:
            return self._qwen_vad
        try:
            from ..audio.vad import EnergyVAD, make_vad

            cfg = VADConfig(
                silero_threshold=0.35,
                speech_dbfs=-45.0,
                start_ms=64,
                hangover_ms=450,
                streaming_partial=False,
            )
            try:
                self._qwen_vad = make_vad(cfg)
            except Exception:
                self._qwen_vad = EnergyVAD()
        except Exception as exc:
            print(f"[REALTIME:qwen_realtime] local VAD unavailable: {exc}", flush=True)
            self._qwen_vad = None
        return self._qwen_vad

    async def _finish_qwen_voice_turn(self) -> None:
        try:
            try:
                await asyncio.wait_for(self._qwen_voice_commit_event.wait(), timeout=3.0)
            except TimeoutError:
                print("[REALTIME:qwen_realtime] voice commit ack timeout; skipping response", flush=True)
                return
            if self._qwen_voice_commit_error:
                print(
                    f"[REALTIME:qwen_realtime] voice commit failed: {self._qwen_voice_commit_error[:200]}",
                    flush=True,
                )
                return
            self._qwen_response_pending = True
            await self._ws_send({"type": "response.create", "response": {"modalities": ["text"]}})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[REALTIME:qwen_realtime] voice turn finish error: {exc}", flush=True)
        finally:
            if self._qwen_voice_commit_task is asyncio.current_task():
                self._qwen_voice_commit_task = None

    async def push_frame(self, frame: ScreenFrame, change_ratio: float = 0.0) -> None:
        self._frame_dirty_for_openai = True
        provider = self.active_provider()
        if provider == "qwen_realtime":
            await self._push_qwen_frame(frame, change_ratio)
            return
        if provider != "gemini_live":
            return
        now = time.monotonic()
        # Stream changed screen frames into Gemini Live at ~1.25 FPS (or 3s heartbeat)
        if change_ratio < 0.015 and (now - self._last_video_sent_at) < 3.0:
            return
        if (now - self._last_video_sent_at) < 0.75:
            return
        if not await self.ensure_connected():
            return
        self._last_video_sent_at = now
        b64 = base64.b64encode(frame.jpeg_bytes).decode("ascii")
        await self._ws_send(
            {
                "realtimeInput": {
                    "video": {
                        "mimeType": "image/jpeg",
                        "data": b64,
                    }
                }
            }
        )

    async def _push_qwen_frame(self, frame: ScreenFrame, change_ratio: float = 0.0) -> None:
        # Qwen requires at least one `input_audio_buffer.append` before any image append;
        # keep the latest frame pending and flush it once audio starts.
        if self._qwen_response_pending:
            return
        if not self._qwen_audio_sent:
            self._qwen_pending_frame = frame
            return
        now = time.monotonic()
        if change_ratio < 0.015 and (now - self._last_qwen_image_sent_at) < 3.0:
            return
        if (now - self._last_qwen_image_sent_at) < 0.9:
            return
        await self._send_qwen_image(frame)

    async def _send_qwen_image(self, frame: ScreenFrame) -> None:
        if not await self.ensure_connected() or not self._qwen_audio_sent:
            return
        from .qwen_realtime import encode_qwen_image_b64

        b64 = encode_qwen_image_b64(frame.jpeg_bytes)
        if not b64:
            return
        if await self._ws_send({"type": "input_image_buffer.append", "image": b64}):
            self._last_qwen_image_sent_at = time.monotonic()

    async def _send_qwen_text_turn(self, text: str, frame: ScreenFrame | None = None) -> None:
        # Qwen runs in Manual mode. Text-only turns can still carry the latest screenshot: append
        # a short silent PCM frame (satisfies Qwen's audio-before-image ordering), append the image,
        # commit the buffer, then create the input_text item and request a text response.
        if frame is not None:
            from .qwen_realtime import encode_qwen_image_b64

            b64 = encode_qwen_image_b64(frame.jpeg_bytes)
            if b64:
                silence_b64 = base64.b64encode(_QWEN_TEXT_TURN_SILENCE_PCM16).decode("ascii")
                await self._ws_send({"type": "input_audio_buffer.append", "audio": silence_b64})
                await self._ws_send({"type": "input_image_buffer.append", "image": b64})
                self._qwen_commit_error = None
                self._qwen_commit_event.clear()
                await self._ws_send({"type": "input_audio_buffer.commit"})
                try:
                    await asyncio.wait_for(self._qwen_commit_event.wait(), timeout=3.0)
                except TimeoutError:
                    print(
                        "[REALTIME:qwen_realtime] input_audio_buffer.commit ack timeout; continuing text turn",
                        flush=True,
                    )
                if self._qwen_commit_error:
                    print(
                        f"[REALTIME:qwen_realtime] text-turn image commit failed: {self._qwen_commit_error[:200]}",
                        flush=True,
                    )
                self._last_qwen_image_sent_at = time.monotonic()
        await self._ws_send(
            {
                "type": "conversation.item.create",
                "item": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": text}],
                },
            }
        )
        self._qwen_response_pending = True
        await self._ws_send({"type": "response.create", "response": {"modalities": ["text"]}})

    async def _attach_openai_screen_item_if_needed(self, frame: ScreenFrame | None, *, force: bool = False) -> None:
        if frame is None or not self._openai_supports_image or self.provider == "qwen_realtime":
            return
        if not force and not self._frame_dirty_for_openai and frame.seq == self._last_openai_frame_seq:
            return
        self._frame_dirty_for_openai = False
        self._last_openai_frame_seq = frame.seq
        b64 = base64.b64encode(frame.jpeg_bytes).decode("ascii")
        await self._ws_send(
            {
                "type": "conversation.item.create",
                "item": {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {
                            "type": "input_image",
                            "image_url": f"data:image/jpeg;base64,{b64}",
                        },
                        {
                            "type": "input_text",
                            "text": f"[Live screen frame seq={frame.seq} ({frame.width}x{frame.height}); coordinates 0..1000]",
                        },
                    ],
                },
            }
        )

    async def submit_text(self, text: str) -> bool:
        goal = text.strip()
        if not goal:
            return False
        if match_instant_clear(goal):
            await self._emit("ink.draw", shape="clear", params={})
            return True
        if not await self.ensure_connected():
            await self._emit(
                "error",
                code="realtime",
                message=f"Could not connect to {self.active_provider()} WebSocket endpoint.",
            )
            return False

        await self.cancel_current(reason="superseded_by_new_input")
        self._reset_turn_state(reset_steps=True)
        self._active_turn_opened_task = True
        await self._open_task(goal)
        await self._set_label("Working", "Action")

        frame = self._get_latest_frame()
        if self.provider == "qwen_realtime":
            self._last_openai_goal = goal
            await self._send_qwen_text_turn(
                f"User request: {goal}\nEmit executable action line(s) now.",
                frame=frame,
            )
            return True

        if self.provider == "openai_realtime":
            self._last_openai_goal = goal
            content_parts: list[dict[str, Any]] = []
            if frame is not None and self._openai_supports_image:
                b64 = base64.b64encode(frame.jpeg_bytes).decode("ascii")
                content_parts.append({"type": "input_image", "image_url": f"data:image/jpeg;base64,{b64}"})
                self._frame_dirty_for_openai = False
                self._last_openai_frame_seq = frame.seq
            content_parts.append({"type": "input_text", "text": f"User request: {goal}\nEmit executable action line(s) now."})
            await self._ws_send(
                {
                    "type": "conversation.item.create",
                    "item": {"type": "message", "role": "user", "content": content_parts},
                }
            )
            await self._ws_send({"type": "response.create", "response": {"modalities": ["text"]}})
            return True

        # Gemini Live `clientContent`
        parts: list[dict[str, Any]] = []
        if frame is not None:
            b64 = base64.b64encode(frame.jpeg_bytes).decode("ascii")
            parts.append({"inlineData": {"mimeType": "image/jpeg", "data": b64}})
            self._last_video_sent_at = time.monotonic()
        parts.append({"text": f"User request: {goal}\nEmit executable action line(s) now."})
        await self._ws_send(
            {
                "clientContent": {
                    "turns": [{"role": "user", "parts": parts}],
                    "turnComplete": True,
                }
            }
        )
        return True

    def _enqueue_text_delta(self, chunk: str) -> None:
        if self._turn_cancelled or not chunk:
            return
        if self.last_ttft_ms is None and self._turn_t0 > 0:
            self.last_ttft_ms = round((time.perf_counter() - self._turn_t0) * 1000.0, 1)
        self._line_buf += chunk
        while "\n" in self._line_buf:
            line, self._line_buf = self._line_buf.split("\n", 1)
            stripped = line.strip()
            if stripped:
                self._exec_queue.put_nowait(stripped)

    def _enqueue_turn_complete(self) -> None:
        if self._turn_cancelled:
            self._line_buf = ""
            return
        rem = self._line_buf.strip()
        self._line_buf = ""
        if rem:
            self._exec_queue.put_nowait(rem)
        self._exec_queue.put_nowait(None)  # sentinel marking end of model turn

    async def _action_worker_loop(self) -> None:
        while not self._closed:
            item = await self._exec_queue.get()
            if item is None:
                await self._on_turn_finished()
                continue
            if self._turn_cancelled:
                continue
            raw_line = item.strip().strip("`")
            if not raw_line or raw_line.lower() in ("plaintext", "text", "bash"):
                continue
            parsed = parse_action_line(raw_line)
            if parsed is None:
                continue
            self._turn_any_cmd = True
            verb = parsed.verb.lower()
            if verb in ("done", "noop"):
                self._turn_saw_terminal = True
            elif verb not in _NON_GUI_VERBS:
                self._turn_acted_gui = True

            if not self._active_turn_opened_task and verb != "noop":
                self._active_turn_opened_task = True
                await self._open_task("Realtime voice command")

            frame = self._get_latest_frame()
            mapped_cmd = _convert_norm1000_cmd_to_session_space(parsed, frame, self._get_coord_space())
            await self._execute_action(mapped_cmd, frame)

    async def _on_turn_finished(self) -> None:
        if self._turn_cancelled:
            return
        self._step_count += 1
        max_steps = max(1, self._get_max_steps())

        if self._turn_acted_gui and not self._turn_saw_terminal:
            if self._step_count >= max_steps:
                if self._active_turn_opened_task:
                    self._active_turn_opened_task = False
                    await self._close_task("max_steps", "max_steps")
                await self._set_label("Listening", None)
                return

            # Closed-loop GUI continuation: pull fresh post-action confirmation screenshot & request next step!
            await self._set_label("Working", "Planning")
            cur_seq = (self._get_latest_frame().seq + 1) if self._get_latest_frame() else self._step_count
            fresh = await self._capture_fresh(cur_seq)
            next_frame = fresh or self._get_latest_frame()
            if self._turn_cancelled:
                return
            self._reset_turn_state(reset_steps=False)
            await self._set_label("Working", "Action")
            cont_prompt = (
                f"[Step {self._step_count}/{max_steps} executed. Inspect the updated screen above: "
                'emit the next required action line(s), or `done "completed"` if the goal is achieved.]'
            )
            if self.provider == "openai_realtime":
                await self._attach_openai_screen_item_if_needed(next_frame, force=True)
                await self._ws_send(
                    {
                        "type": "conversation.item.create",
                        "item": {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "input_text", "text": cont_prompt}],
                        },
                    }
                )
                await self._ws_send({"type": "response.create", "response": {"modalities": ["text"]}})
            elif self.provider == "qwen_realtime":
                await self._send_qwen_text_turn(cont_prompt, frame=next_frame)
            elif self.provider == "gemini_live":
                parts: list[dict[str, Any]] = []
                if next_frame is not None:
                    b64 = base64.b64encode(next_frame.jpeg_bytes).decode("ascii")
                    parts.append({"inlineData": {"mimeType": "image/jpeg", "data": b64}})
                    self._last_video_sent_at = time.monotonic()
                parts.append({"text": cont_prompt})
                await self._ws_send(
                    {
                        "clientContent": {
                            "turns": [{"role": "user", "parts": parts}],
                            "turnComplete": True,
                        }
                    }
                )
            return

        if self._active_turn_opened_task:
            self._active_turn_opened_task = False
            await self._close_task("completed", "completed")
        await self._set_label("Listening", None)

    async def _connection_loop(self, provider: str, expected_sig: tuple[str, str, str, str]) -> None:
        import websockets

        self._exec_worker_task = asyncio.create_task(self._action_worker_loop())
        conn_params = inspect.signature(websockets.connect).parameters
        while not self._closed and self.active_provider() == provider and self._config_signature(provider) == expected_sig:
            cfg = self._get_cfg()
            ws_url, headers = build_realtime_endpoint(cfg, provider)
            ws_kwargs: dict[str, Any] = {"max_size": 24 * 1024 * 1024}
            if "additional_headers" in conn_params:
                ws_kwargs["additional_headers"] = headers
            elif "extra_headers" in conn_params:
                ws_kwargs["extra_headers"] = headers
            if "proxy" in conn_params:
                ws_kwargs["proxy"] = resolve_ws_proxy(ws_url)
            ws_log = self._ensure_ws_log(provider)
            if ws_log is not None:
                ws_log.open_connection(ws_url)
            close_reason = "closed"
            try:
                async with websockets.connect(ws_url, **ws_kwargs) as ws:
                    self._ws = ws
                    if provider == "openai_realtime":
                        await self._ws_send(
                            {
                                "type": "session.update",
                                "session": {
                                    "modalities": ["text"],
                                    "instructions": build_realtime_system_prompt(),
                                    "input_audio_format": "pcm16",
                                    "input_audio_transcription": {"model": "gpt-4o-mini-transcribe"},
                                    "turn_detection": {
                                        "type": "server_vad",
                                        "threshold": 0.55,
                                        "prefix_padding_ms": 250,
                                        "silence_duration_ms": 450,
                                    },
                                    "temperature": 0.6,
                                },
                            }
                        )
                        self._ready.set()
                        await self._consume_openai_realtime(ws)
                    elif provider == "qwen_realtime":
                        self._ready.clear()
                        self._qwen_audio_sent = False
                        self._qwen_pending_frame = None
                        self._last_qwen_image_sent_at = 0.0
                        self._qwen_commit_event.clear()
                        self._qwen_commit_error = None
                        self._qwen_voice_commit_event.clear()
                        self._qwen_voice_commit_error = None
                        await self._reset_qwen_voice()
                        await self._ws_send(
                            {
                                "type": "session.update",
                                "session": {
                                    "modalities": ["text"],
                                    "instructions": build_realtime_system_prompt(),
                                    "temperature": 0.2,
                                    "input_audio_format": "pcm",
                                    "input_audio_transcription": {"model": "qwen3-asr-flash-realtime"},
                                    "turn_detection": None,
                                },
                            }
                        )
                        grace_task = asyncio.create_task(self._mark_qwen_ready_after_grace(ws))
                        try:
                            await self._consume_openai_realtime(ws)
                        finally:
                            grace_task.cancel()
                            await asyncio.gather(grace_task, return_exceptions=True)
                    else:
                        raw_model = sanitize_ascii_field(cfg.model) or "gemini-2.0-flash-live-001"
                        model_path = raw_model if raw_model.startswith("models/") else f"models/{raw_model}"
                        setup_obj: dict[str, Any] = {
                            "model": model_path,
                            "generationConfig": {
                                "responseModalities": ["TEXT"],
                                "temperature": 0.2,
                            },
                            "systemInstruction": {
                                "parts": [{"text": build_realtime_system_prompt()}],
                            },
                            "inputAudioTranscription": {},
                            "contextWindowCompression": {"slidingWindow": {}},
                        }
                        if self._resume_handle:
                            setup_obj["sessionResumption"] = {"handle": self._resume_handle}
                        else:
                            setup_obj["sessionResumption"] = {}
                        await self._ws_send({"setup": setup_obj})
                        await self._consume_gemini_live(ws)
                close_reason = "closed" if self._closed else "disconnected"
            except asyncio.CancelledError:
                close_reason = "cancelled"
                raise
            except Exception as exc:
                close_reason = f"error: {exc}"
                print(f"[REALTIME:{provider}] Connection error: {exc}", flush=True)
                self._ws = None
                self._ready.set()  # unblock waiters cleanly on fatal auth/connect failure
                if self._closed:
                    break
                await asyncio.sleep(1.5)
            finally:
                if ws_log is not None:
                    ws_log.close_connection(close_reason)
                self._ws = None

    async def _mark_qwen_ready_after_grace(self, ws: Any, grace_s: float = 1.5) -> None:
        await asyncio.sleep(grace_s)
        if self._ws is ws and not self._ready.is_set():
            print("[REALTIME:qwen_realtime] session.updated not received; proceeding after grace", flush=True)
            self._ready.set()

    async def _consume_openai_realtime(self, ws: Any) -> None:
        async for raw in ws:
            if self.provider == "qwen_realtime" and self._ws_log is not None:
                self._ws_log.log_incoming(raw)
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="replace")
            ev = json.loads(raw)
            etype = str(ev.get("type") or "")

            if etype == "session.created":
                continue
            if etype == "session.updated":
                upd_err = ev.get("error")
                if isinstance(upd_err, dict) and upd_err.get("message"):
                    msg = str(upd_err["message"])
                    print(f"[REALTIME:{self.provider}] session.update failed: {msg[:200]}", flush=True)
                    await self._emit("error", code="realtime", message=msg[:200])
                self._ready.set()
                continue
            if etype == "input_audio_buffer.speech_started":
                await self.cancel_current(reason="barge_in")
                self._reset_turn_state(reset_steps=True)
                await self._emit("live.activity", who="user", active=True)
                await self._set_label("Listening", None)
                if self.provider == "openai_realtime":
                    await self._attach_openai_screen_item_if_needed(self._get_latest_frame(), force=False)
            elif etype == "input_audio_buffer.speech_stopped":
                await self._emit("live.activity", who="user", active=False)
                self._turn_t0 = time.perf_counter()
            elif etype == "input_audio_buffer.committed":
                self._qwen_commit_event.set()
                self._qwen_voice_commit_event.set()
            elif etype == "conversation.item.input_audio_transcription.completed":
                tr = str(ev.get("transcript") or "").strip()
                if tr:
                    await self._emit("live.transcript", role="user", text=tr, final=True)
                    if not self._active_turn_opened_task:
                        self._active_turn_opened_task = True
                        await self._open_task(tr)
            elif etype in ("response.text.delta", "response.output_text.delta", "response.audio_transcript.delta"):
                delta = str(ev.get("delta") or "")
                self._enqueue_text_delta(delta)
            elif etype == "response.done":
                if self.provider == "qwen_realtime":
                    self._qwen_response_pending = False
                self._enqueue_turn_complete()
            elif etype == "error":
                err_obj = ev.get("error") or {}
                msg = str(err_obj.get("message") or ev.get("message") or "Realtime API error")
                if self.provider == "qwen_realtime":
                    if not self._qwen_commit_event.is_set():
                        self._qwen_commit_error = msg
                        self._qwen_commit_event.set()
                    if not self._qwen_voice_commit_event.is_set():
                        self._qwen_voice_commit_error = msg
                        self._qwen_voice_commit_event.set()
                if self.provider == "qwen_realtime" and not self._ready.is_set():
                    # Handshake (`session.update` -> `error`) failure: log and unblock waiters cleanly.
                    print(f"[REALTIME:qwen_realtime] session.update failed: {msg[:200]}", flush=True)
                    self._ready.set()
                if self.provider == "openai_realtime" and "input_image" in msg and self._openai_supports_image:
                    # Graceful downgrade for audio/text-only OpenAI Realtime deployments
                    self._openai_supports_image = False
                    if self._last_openai_goal:
                        await self._ws_send(
                            {
                                "type": "conversation.item.create",
                                "item": {
                                    "type": "message",
                                    "role": "user",
                                    "content": [{"type": "input_text", "text": f"User request: {self._last_openai_goal}\nEmit executable action line(s) now."}],
                                },
                            }
                        )
                        await self._ws_send({"type": "response.create", "response": {"modalities": ["text"]}})
                    continue
                if "cancel" not in msg.lower():
                    await self._emit("error", code="realtime", message=msg[:200])

    async def _consume_gemini_live(self, ws: Any) -> None:
        async for raw in ws:
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="replace")
            ev = json.loads(raw)

            if "setupComplete" in ev:
                self._ready.set()
                continue

            if "sessionResumptionUpdate" in ev:
                upd = ev["sessionResumptionUpdate"] or {}
                if upd.get("resumable") and upd.get("newHandle"):
                    self._resume_handle = str(upd["newHandle"])

            sc = ev.get("serverContent")
            if not isinstance(sc, dict):
                continue

            if sc.get("interrupted") is True:
                await self.cancel_current(reason="barge_in")
                self._reset_turn_state(reset_steps=True)
                continue

            in_tr = sc.get("inputTranscription")
            if isinstance(in_tr, dict) and in_tr.get("text"):
                piece = str(in_tr["text"])
                self._gemini_transcript_buf += piece
                clean_tr = self._gemini_transcript_buf.strip()
                if clean_tr:
                    is_fin = bool(in_tr.get("finished", False))
                    await self._emit("live.transcript", role="user", text=clean_tr, final=is_fin)
                    if is_fin:
                        self._gemini_transcript_buf = ""

            mt = sc.get("modelTurn")
            if isinstance(mt, dict):
                if self._turn_t0 <= 0:
                    self._turn_t0 = time.perf_counter()
                for part in mt.get("parts") or []:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        self._enqueue_text_delta(part["text"])

            if sc.get("turnComplete") is True:
                if self._gemini_transcript_buf.strip():
                    tr_done = self._gemini_transcript_buf.strip()
                    self._gemini_transcript_buf = ""
                    await self._emit("live.transcript", role="user", text=tr_done, final=True)
                self._enqueue_turn_complete()
