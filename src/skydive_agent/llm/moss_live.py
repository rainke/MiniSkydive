"""MOSS Live 1.1 realtime WebSocket bridge (`moss_live`).

Protocol summary implemented here:
  - `wss://api.mosi.cn/v1/realtime?model=moss-live-1.1` with `Authorization: Bearer <key>`
  - JSON events use `action` (client `{"action": ...}`, server `{"action": ..., "data": {...}}`)
  - Strict handshake: attach_session -> session_attached -> session.update -> session.updated
    -> media.configure(profile=standard, playback=server) -> media.configured -> mic_state(enabled=true)
  - Uplink audio is raw binary PCM16 16 kHz mono frames (no JSON/base64 wrapper)
  - Screen vision uses `conversation.item.create` user messages with `input_image` data URLs;
    there is no continuous VP8/VP9 video track in this bridge.
  - Desktop control is delegated through the `skydive_action` function tool: the model sends
    MiniSkydive action lines as tool arguments, the bridge executes them, returns
    `function_call_output`, attaches a fresh screenshot and continues via `response.create.call_ids`.
  - When MOSS reports `input.completed.outcome == "no_response"` for a genuine utterance, the
    bridge forces a reply with `response.create.instructions` so the task still runs.
  - Full-duplex WebSocket traffic is traced under `runs/<session>/`: `moss_ws.jsonl` records
    every JSON event in both directions (plus binary frame metadata), and raw binary audio
    frames are appended to `moss_ws_uplink.pcm` / `moss_ws_downlink.pcm`.
"""
from __future__ import annotations

import asyncio
import collections
import inspect
import json
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, BinaryIO, Callable, TextIO
from urllib.parse import urlencode, urlparse, urlunparse

from ..actions.parser import match_instant_clear, parse_action_line
from ..config import LLMConfig, sanitize_api_token, sanitize_ascii_field
from ..types import ActionCommand, ActionResult, ScreenFrame, format_ts
from .realtime_bridge import (
    _convert_norm1000_cmd_to_session_space,
    build_realtime_system_prompt,
    resolve_realtime_provider,
    resolve_ws_proxy,
)

_DEFAULT_MOSS_MODEL = "moss-live-1.1"
_DEFAULT_MOSS_URL = "wss://api.mosi.cn/v1/realtime"
_STALE_DEFAULT_URLS = {
    "",
    "http://127.0.0.1:8000",
    "http://127.0.0.1:8000/v1",
    "http://localhost:8000",
    "http://localhost:8000/v1",
    "https://api.deepseek.com",
    "https://api.deepseek.com/v1",
}
_PLACEHOLDER_MODELS = {"", "your-vision-model", "your-model", "model"}
_MAX_IMAGE_BYTES = 8 * 1024 * 1024
_MAX_INSTRUCTIONS_CHARS = 16000
_MAX_PERSONA_CHARS = 8000
_MAX_RESPONSE_INSTRUCTIONS_CHARS = 4000
_CONNECT_TIMEOUT = 10.0
_HANDSHAKE_STEP_TIMEOUT = 8.0
_QUEUE_FULL_RETRY_DELAY = 0.8
_MAX_QUEUE_FULL_RETRIES = 2
_NON_GUI_VERBS = {"say", "done", "noop", "clear", "pen", "marker", "label", "caption"}
_MOSS_ACTION_TOOL_NAME = "skydive_action"
_MOSS_ACTION_TOOL: dict[str, Any] = {
    "type": "function",
    "name": _MOSS_ACTION_TOOL_NAME,
    "description": (
        "Execute MiniSkydive desktop GUI action lines on the user's device. "
        "Call this tool for ANY request that involves the computer screen: open apps, "
        "click, type, scroll, drag, draw, or run a multi-step desktop task."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "lines": {
                "type": "string",
                "description": (
                    "One or more MiniSkydive action lines separated by newlines, using the "
                    "0..1000 normalized coordinate grid (X horizontal, Y vertical). Examples: "
                    'open_app "Calculator" ; click 500 500 left ; say "done".'
                ),
            }
        },
        "required": ["lines"],
    },
}
_MOSS_TOOL_GUIDE = (
    "MOSS Live tool contract:\n"
    "- You MUST call the `skydive_action` tool for every request that needs desktop control "
    "(looking at the screen, opening apps, clicking, typing, scrolling, drawing, etc.).\n"
    "- Put the executable MiniSkydive action line(s) in `skydive_action.lines`, one per line, "
    "following the action format above.\n"
    "- NEVER say you cannot control the computer and never output prose instead of calling the tool.\n"
    "- For GUI actions that change the screen, send only the immediate next action(s) first. "
    "After the tool result and the updated screen frame come back, verify the screen and either "
    "call `skydive_action` again with the next step(s) or include `done \"summary\"` when finished."
)
_TRIVIAL_TRANSCRIPTS = {
    "嗯", "啊", "呃", "哦", "唉", "喂", "对", "好的", "好吧", "行", "是的", "谢谢", "うん", "ん", "あ",
    "uh", "um", "hm", "hmm", "ah", "oh", "okay", "ok", "yeah", "yep", "yes", "thanks", "thank you",
}
_PERSONA_PROMPT = (
    "MiniSkydive is a real-time visual desktop companion with direct GUI control. "
    "Be concise, inspect the live screen frame, and operate the computer by calling the "
    "`skydive_action` tool with executable action lines."
)
_SUBMIT_INSTRUCTIONS = (
    "Respond to the user's request now using the attached live screen frame. "
    "You MUST call the `skydive_action` tool with the executable MiniSkydive action line(s) for "
    "the request. Do not reply with plain natural-language text and never say you cannot control "
    'the computer. For pure conversation, call `skydive_action` with say "..." and done "answered".'
)
_CONTINUATION_INSTRUCTIONS = (
    "Continue the task: inspect the updated screen frame and MUST call `skydive_action` with the next "
    'required executable MiniSkydive action line(s), or with done "completed" if the goal is achieved. '
    "Do not reply with plain natural-language text."
)


def _is_trivial_transcript(text: str) -> bool:
    cleaned = text.strip().strip("。，！？,.!?…~～、 ")
    if not cleaned:
        return True
    return cleaned.lower() in _TRIVIAL_TRANSCRIPTS


@dataclass
class _ToolCall:
    call_id: str
    lines: list[str]
    raw_arguments: str = ""


def _moss_model(raw_model: str | None) -> str:
    model = sanitize_ascii_field(raw_model).strip()
    if model.lower() in _PLACEHOLDER_MODELS:
        return _DEFAULT_MOSS_MODEL
    return model


def _moss_instructions() -> str:
    return (build_realtime_system_prompt() + "\n\n" + _MOSS_TOOL_GUIDE)[:_MAX_INSTRUCTIONS_CHARS]


def _normalize_moss_ws_url(raw_url: str) -> str:
    raw = raw_url.strip()
    if raw.lower().rstrip("/") in _STALE_DEFAULT_URLS:
        return _DEFAULT_MOSS_URL
    if "://" not in raw:
        raw = "https://" + raw
    parsed = urlparse(raw)
    scheme_in = (parsed.scheme or "").lower()
    scheme = "ws" if scheme_in in ("ws", "http") else "wss"
    netloc = parsed.netloc or "api.mosi.cn"
    path = (parsed.path or "").rstrip("/")
    if path in ("", "/"):
        path = "/v1/realtime"
    elif path == "/v1":
        path = "/v1/realtime"
    return urlunparse((scheme, netloc, path, "", "", ""))


def build_moss_realtime_endpoint(cfg: LLMConfig) -> tuple[str, dict[str, str]]:
    """Return `(ws_url, headers)` for MOSS Live 1.1 (only `model` query, Bearer auth header)."""
    model = _moss_model(cfg.model)
    token = sanitize_api_token(cfg.api_key())
    ws_url = _normalize_moss_ws_url(sanitize_ascii_field(cfg.base_url))
    parsed = urlparse(ws_url)
    final_url = urlunparse(parsed._replace(query=urlencode({"model": model})))
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return final_url, headers


class _MossWsLogger:
    """Append-only trace of MOSS WebSocket traffic under `runs/<session>/`.

    JSON frames are stored verbatim in `moss_ws.jsonl`. Binary audio frames are appended to
    `moss_ws_uplink.pcm` (client -> server) and `moss_ws_downlink.pcm` (server -> client),
    with each JSONL binary record carrying the sidecar file name and byte offset.
    """

    def __init__(self, log_dir: str | Path | None) -> None:
        self._dir: Path | None = None
        self._text: TextIO | None = None
        self._bin_files: dict[str, BinaryIO] = {}
        self._bin_offsets: dict[str, int] = {}
        self._conn: int = 0
        self._trace_id = uuid.uuid4().hex[:8]
        if log_dir is None:
            return
        try:
            root = Path(log_dir).expanduser()
            root.mkdir(parents=True, exist_ok=True)
            self._text = (root / "moss_ws.jsonl").open("a", encoding="utf-8")
            self._dir = root
        except OSError as exc:
            print(f"[REALTIME:moss_live] ws trace disabled: {exc}", flush=True)
            self._dir = None
            self._text = None

    def _write(self, direction: str, kind: str, **fields: Any) -> None:
        fh = self._text
        if fh is None:
            return
        now = time.time()
        rec: dict[str, Any] = {
            "ts": round(now, 3),
            "ts_str": format_ts(now),
            "trace": self._trace_id,
            "conn": self._conn,
            "dir": direction,
            "kind": kind,
            **fields,
        }
        try:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            fh.flush()
        except Exception as exc:
            print(f"[REALTIME:moss_live] ws trace write failed: {exc}", flush=True)
            try:
                fh.close()
            except Exception:
                pass
            self._text = None

    def open_connection(self, url: str) -> None:
        if self._text is None:
            return
        self._conn += 1
        self._write("sys", "open", url=url)

    def close_connection(self, reason: str = "") -> None:
        self._write("sys", "close", reason=reason)

    def log_outgoing_json(self, obj: dict[str, Any], raw: str) -> None:
        if self._text is None:
            return
        self._write(
            "out",
            "json",
            action=str(obj.get("action") or ""),
            bytes=len(raw.encode("utf-8")),
            payload=obj,
        )

    def log_incoming(self, raw: Any) -> None:
        if self._text is None:
            return
        if isinstance(raw, (bytes, bytearray, memoryview)):
            self.log_binary("in", bytes(raw))
            return
        if isinstance(raw, str):
            text = raw
        elif isinstance(raw, (bytes, bytearray)):
            text = bytes(raw).decode("utf-8", errors="replace")
        else:
            text = str(raw)
        try:
            ev = json.loads(text)
        except Exception:
            self._write("in", "text", raw=str(text))
            return
        if isinstance(ev, dict):
            self._write(
                "in",
                "json",
                action=str(ev.get("action") or ""),
                bytes=len(str(text).encode("utf-8")),
                payload=ev,
            )
        else:
            self._write("in", "text", raw=str(text))

    def log_binary(self, direction: str, data: bytes) -> None:
        root = self._dir
        if self._text is None or root is None:
            return
        stream = "moss_ws_uplink.pcm" if direction == "out" else "moss_ws_downlink.pcm"
        offset = self._bin_offsets.get(stream)
        try:
            if offset is None:
                path = root / stream
                offset = path.stat().st_size if path.exists() else 0
                self._bin_files[stream] = path.open("ab", buffering=0)
            fh = self._bin_files[stream]
            written = fh.write(data)
            if written != len(data):
                raise OSError(f"short write {written}/{len(data)}")
            self._bin_offsets[stream] = offset + len(data)
        except OSError as exc:
            stale = self._bin_files.pop(stream, None)
            if stale is not None:
                try:
                    stale.close()
                except Exception:
                    pass
            self._bin_offsets.pop(stream, None)
            self._write(direction, "binary", bytes=len(data), error=str(exc))
            return
        self._write(direction, "binary", bytes=len(data), stream=stream, offset=offset)

    def log_send_error(self, direction: str, error: Exception | str, **fields: Any) -> None:
        self._write(direction, "send_error", error=str(error), **fields)

    def close(self) -> None:
        fh = self._text
        self._text = None
        if fh is not None:
            try:
                fh.close()
            except Exception:
                pass
        for bfh in self._bin_files.values():
            try:
                bfh.close()
            except Exception:
                pass
        self._bin_files.clear()
        self._bin_offsets.clear()


class _MossHandshakeError(RuntimeError):
    pass


def _stringify_error(err: Any) -> str:
    if isinstance(err, dict):
        return str(err.get("message") or err.get("code") or err)
    return str(err)


def _extract_error_message(ev: dict[str, Any]) -> str:
    data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
    err = data.get("error") if isinstance(data, dict) else None
    if err is None:
        err = ev.get("error")
    if err is not None:
        return _stringify_error(err)
    return str(data.get("message") or ev.get("message") or "MOSS Live API error")


def _frame_caption(frame: ScreenFrame) -> str:
    return (
        f"[Live screen frame seq={frame.seq} ({frame.width}x{frame.height}); "
        "coordinates 0..1000]"
    )


class MossLiveBridge:
    """Bidirectional bridge between `SkydiveAppSession` and MOSS Live 1.1."""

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
        self._ws_log = _MossWsLogger(ws_log_dir)

        self.provider: str = "moss_live"
        self._ws: Any = None
        self._conn_task: asyncio.Task[Any] | None = None
        self._ready = asyncio.Event()
        self._send_lock = asyncio.Lock()
        self._closed = False
        self._conn_sig: tuple[str, str, str, str] | None = None
        self._last_session_usage: Any = None

        # Current turn / multi-step task tracking
        self._line_buf: str = ""
        self._turn_acted_gui: bool = False
        self._turn_saw_terminal: bool = False
        self._turn_any_cmd: bool = False
        self._step_count: int = 0
        self._turn_cancelled: bool = False
        self._active_turn_opened_task: bool = False
        self._exec_queue: asyncio.Queue[Any] = asyncio.Queue()
        self._pending_inputs: collections.deque[str] = collections.deque(maxlen=8)
        self._deferred_no_response: int = 0
        self._last_user_text: str = ""
        self._tool_retry_done: bool = False
        self._task_had_action: bool = False
        self._task_executed_lines: list[str] = []
        self._item_created_event = asyncio.Event()
        self._created_call_ids: set[str] = set()
        self._message_item_created_count: int = 0
        self._exec_worker_task: asyncio.Task[Any] | None = None
        self._turn_t0: float = 0.0
        self.last_ttft_ms: float | None = None

        # Output transcript / response-run tracking
        self._run_states: dict[str, dict[str, Any]] = {}
        self._ignored_runs: set[str] = set()
        self._turn_serial: int = 0
        self._current_run_key: str = "turn-0"
        self._current_run_bound: bool = False
        self._last_seen_run_id: str | None = None
        self._awaiting_barge_interrupt: bool = False
        self._utterance_frame_sent: bool = False
        self._response_active: bool = False
        self._started_response: bool = False
        # Client-initiated `response.create(instructions)` requests awaiting response.created.
        # MOSS queues at most 8 such requests; track them by event_id so superseded ones can
        # be withdrawn before they pile up into `response_queue_full`.
        self._pending_response_creates: dict[str, dict[str, Any]] = {}
        self._response_event_seq: int = 0
        self._turn_epoch: int = 0
        self._queue_full_retry_task: asyncio.Task[Any] | None = None
        self._audio_frames_rx: int = 0
        self._audio_bytes_rx: int = 0
        self._first_audio_logged: bool = False
        self._recent_actions: collections.deque[str] = collections.deque(maxlen=8)

    # ------------------------------------------------------------------
    # Public API (mirrors `RealtimeSessionBridge`)
    # ------------------------------------------------------------------
    def active_provider(self) -> str | None:
        return resolve_realtime_provider(self._get_cfg())

    def _config_signature(self) -> tuple[str, str, str, str]:
        cfg = self._get_cfg()
        ws_url, _ = build_moss_realtime_endpoint(cfg)
        return (
            "moss_live",
            ws_url,
            sanitize_ascii_field(cfg.model),
            sanitize_api_token(cfg.api_key()),
        )

    async def on_config_updated(self) -> None:
        prov = self.active_provider()
        if prov is None:
            await self._teardown_socket()
            self._conn_sig = None
            return
        if self._conn_sig is not None and self._config_signature() != self._conn_sig:
            await self._teardown_socket()
            self._conn_sig = None

    async def ensure_connected(self) -> bool:
        if self._closed:
            return False
        if self.active_provider() != "moss_live":
            return False
        sig = self._config_signature()
        if (
            self._conn_task is not None
            and not self._conn_task.done()
            and self._conn_sig == sig
        ):
            if self._ws is not None:
                return True
            try:
                await asyncio.wait_for(self._ready.wait(), timeout=_CONNECT_TIMEOUT)
            except TimeoutError:
                return False
            return self._ws is not None
        await self._teardown_socket()
        self.provider = "moss_live"
        self._conn_sig = sig
        self._ready.clear()
        self._conn_task = asyncio.create_task(self._connection_loop(sig))
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=_CONNECT_TIMEOUT)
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
        await self._cancel_queue_full_retry()
        self._pending_response_creates.clear()
        self._response_active = False
        self._started_response = False

    async def aclose(self) -> None:
        self._closed = True
        if self._ws is not None:
            await self._ws_send({"action": "session.close"})
        try:
            await self._teardown_socket()
        finally:
            self._ws_log.close()

    async def push_audio_24k(self, pcm24k: bytes) -> None:
        if not pcm24k or self._closed:
            return
        if self._ws is None:
            if not await self.ensure_connected():
                return
        ws = self._ws
        if ws is None:
            return
        pcm16k = self._pcm24_to_16k(pcm24k)
        if len(pcm16k) % 2:
            pcm16k = pcm16k[: len(pcm16k) - 1]
        if not pcm16k:
            return
        self._audio_frames_rx += 1
        self._audio_bytes_rx += len(pcm16k)
        if not self._first_audio_logged:
            self._first_audio_logged = True
            print(
                f"[REALTIME:moss_live] first audio uplink frame: {len(pcm24k)}B@24k -> {len(pcm16k)}B@16k",
                flush=True,
            )
        async with self._send_lock:
            self._ws_log.log_binary("out", pcm16k)
            try:
                await ws.send(pcm16k)
            except Exception as exc:
                self._ws_log.log_send_error("out", exc, action="binary", bytes=len(pcm16k))

    async def push_frame(self, frame: ScreenFrame, change_ratio: float = 0.0) -> None:
        # MOSS Live 1.1 uses screenshot conversation items, not a continuous video track.
        return None

    async def cancel_current(self, reason: str = "user_stop") -> None:
        await self._cancel_local_state(reason, send_remote=True)

    async def _cancel_local_state(self, reason: str, *, send_remote: bool) -> None:
        self._turn_cancelled = True
        self._turn_epoch += 1
        self._line_buf = ""
        while not self._exec_queue.empty():
            try:
                self._exec_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        self._mark_current_run_ignored()
        await self._cancel_queue_full_retry()
        # Withdraw queued client-initiated requests that have not started yet; otherwise
        # they keep occupying MOSS's 8-slot response queue and surface `response_queue_full`.
        await self._cancel_pending_response_creates()
        # MOSS rejects `response.cancel` with `unknown_response` when no reply is active,
        # so only send it when we actually started a response that has not finished yet.
        should_cancel = bool(
            send_remote and self._ws is not None and self._response_active and self._started_response
        )
        self._response_active = False
        self._started_response = False
        if should_cancel:
            await self._ws_send({"action": "response.cancel"})
        if self._active_turn_opened_task:
            self._active_turn_opened_task = False
            await self._close_task("cancelled", reason)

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
        self._last_user_text = goal
        self._active_turn_opened_task = True
        await self._open_task(goal)
        await self._set_label("Working", "Action")

        frame = self._get_latest_frame()
        content: list[dict[str, Any]] = []
        if frame is not None and len(frame.jpeg_bytes) <= _MAX_IMAGE_BYTES:
            content.append({"type": "input_image", "image_url": frame.data_url()})
        content.append({"type": "input_text", "text": f"User request: {goal}"})
        await self._ws_send(
            {
                "action": "conversation.item.create",
                "item": {"type": "message", "role": "user", "content": content},
            }
        )
        await self._request_response(_SUBMIT_INSTRUCTIONS)
        self._turn_t0 = time.perf_counter()
        return True

    # ------------------------------------------------------------------
    # WebSocket plumbing / handshake
    # ------------------------------------------------------------------
    async def _ws_send(self, obj: dict[str, Any]) -> bool:
        ws = self._ws
        if ws is None:
            return False
        return await self._ws_send_to(ws, obj)

    async def _ws_send_to(self, ws: Any, obj: dict[str, Any]) -> bool:
        raw = json.dumps(obj, ensure_ascii=False)
        action = str(obj.get("action") or "")
        summary = action
        if action == "conversation.item.create":
            item = obj.get("item") if isinstance(obj.get("item"), dict) else {}
            content = item.get("content")
            if isinstance(content, list):
                types = ",".join(str(c.get("type")) for c in content if isinstance(c, dict))
                summary = f"{action}(content=[{types}])"
            else:
                summary = f"{action}({item.get('type')})"
        elif action == "response.create":
            resp = obj.get("response") if isinstance(obj.get("response"), dict) else {}
            summary = f"{action}(keys={sorted(resp)})"
        self._recent_actions.append(f"{time.monotonic():.2f}:{summary}")
        async with self._send_lock:
            self._ws_log.log_outgoing_json(obj, raw)
            try:
                await ws.send(raw)
                return True
            except Exception as exc:
                self._ws_log.log_send_error("out", exc, action=action)
                return False

    def _next_response_event_id(self) -> str:
        self._response_event_seq += 1
        return f"msd-{self._turn_epoch}-{self._response_event_seq}"

    def _pop_pending_response_for_start(self, client_event_id: str | None = None) -> None:
        if not self._pending_response_creates:
            return
        if client_event_id:
            self._pending_response_creates.pop(client_event_id, None)
            return
        oldest = next(iter(self._pending_response_creates))
        self._pending_response_creates.pop(oldest, None)

    async def _cancel_pending_response_creates(
        self, *, kinds: tuple[str, ...] | None = None
    ) -> int:
        if not self._pending_response_creates:
            return 0
        cancelled: list[str] = []
        for event_id, meta in list(self._pending_response_creates.items()):
            if kinds is not None and meta.get("kind") not in kinds:
                continue
            self._pending_response_creates.pop(event_id, None)
            cancelled.append(event_id)
        if not cancelled:
            return 0
        if self._ws is not None:
            for event_id in cancelled:
                await self._ws_send({"action": "response.cancel", "event_id": event_id})
        return len(cancelled)

    async def _cancel_queue_full_retry(self) -> None:
        task = self._queue_full_retry_task
        self._queue_full_retry_task = None
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def _schedule_queue_full_retry(self, request: dict[str, Any]) -> None:
        existing = self._queue_full_retry_task
        if existing is not None and not existing.done():
            return
        instr = str(request.get("instructions") or _SUBMIT_INSTRUCTIONS)
        epoch = int(request.get("epoch") or 0)
        attempts = int(request.get("attempts") or 0) + 1

        async def _retry() -> None:
            try:
                await asyncio.sleep(_QUEUE_FULL_RETRY_DELAY)
                if self._closed or self._ws is None:
                    return
                if self._turn_epoch != epoch or self._turn_cancelled:
                    return
                print(
                    f"[REALTIME:moss_live] retrying response.create after response_queue_full "
                    f"(attempt {attempts})",
                    flush=True,
                )
                await self._request_response(
                    instr,
                    attempts=attempts,
                    epoch=epoch,
                    from_queue_full_retry=True,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"[REALTIME:moss_live] queue_full retry failed: {exc}", flush=True)

        self._queue_full_retry_task = asyncio.create_task(_retry())

    async def _request_response(
        self,
        instructions: str,
        *,
        attempts: int = 0,
        epoch: int | None = None,
        from_queue_full_retry: bool = False,
    ) -> bool:
        instr = (instructions or "").strip()[:_MAX_RESPONSE_INSTRUCTIONS_CHARS] or _SUBMIT_INSTRUCTIONS
        if from_queue_full_retry:
            if self._pending_response_creates:
                return False
        else:
            await self._cancel_queue_full_retry()
            # Only one forced/proactive reply should ever be outstanding: withdraw an older
            # queued request before submitting its replacement.
            await self._cancel_pending_response_creates(kinds=("instructions",))
        event_id = self._next_response_event_id()
        payload = {
            "action": "response.create",
            "event_id": event_id,
            "response": {"instructions": instr, "interrupt": True},
        }
        # Register before awaiting send: response.created can race with ws.send().
        self._pending_response_creates[event_id] = {
            "kind": "instructions",
            "instructions": instr,
            "attempts": attempts,
            "epoch": self._turn_epoch if epoch is None else epoch,
        }
        self._response_active = True
        self._awaiting_barge_interrupt = False
        sent = await self._ws_send(payload)
        if not sent:
            self._pending_response_creates.pop(event_id, None)
            self._response_active = bool(self._pending_response_creates) or self._started_response
        return sent

    async def _send_screen_frame_item(self, frame: ScreenFrame | None, caption: str) -> bool:
        if frame is None or len(frame.jpeg_bytes) > _MAX_IMAGE_BYTES:
            return False
        return await self._ws_send(
            {
                "action": "conversation.item.create",
                "item": {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {"type": "input_image", "image_url": frame.data_url()},
                        {"type": "input_text", "text": caption},
                    ],
                },
            }
        )

    async def _emit_error(self, message: str, *, code: str = "", ev: dict[str, Any] | None = None) -> None:
        msg = str(message or "MOSS Live API error")[:200]
        detail = f"code={code or '-'} message={msg}"
        if ev is not None:
            try:
                detail += " event=" + json.dumps(ev, ensure_ascii=False)[:400]
            except Exception:
                pass
        recent = " | ".join(self._recent_actions)
        print(f"[REALTIME:moss_live] Error: {detail} recent_sent=[{recent}]", flush=True)
        ui_msg = f"{msg} [{code}]" if code else msg
        try:
            await self._emit("error", code="realtime", message=ui_msg)
        except Exception:
            pass

    async def _wait_for_action(
        self,
        ws: Any,
        expected: str,
        *,
        timeout: float = _HANDSHAKE_STEP_TIMEOUT,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Timed out waiting for MOSS {expected}")
            raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
            self._ws_log.log_incoming(raw)
            if isinstance(raw, (bytes, bytearray)):
                continue
            try:
                ev = json.loads(raw)
            except Exception:
                continue
            if not isinstance(ev, dict):
                continue
            action = str(ev.get("action") or "")
            data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
            if action == "error":
                msg = _extract_error_message(ev)
                err_obj = data.get("error") if isinstance(data.get("error"), dict) else {}
                await self._emit_error(msg, code=str(err_obj.get("code") or ""), ev=ev)
                raise _MossHandshakeError(msg)
            if action != expected:
                continue
            err = data.get("error") if isinstance(data, dict) else None
            if err is None:
                err = ev.get("error")
            if err:
                msg = _stringify_error(err)
                await self._emit_error(msg)
                raise _MossHandshakeError(msg)
            return ev

    async def _handshake(self, ws: Any) -> None:
        await self._ws_send_to(ws, {"action": "attach_session", "session_id": None})
        await self._wait_for_action(ws, "session_attached")

        await self._ws_send_to(
            ws,
            {
                "action": "session.update",
                "session": {
                    "persona": {
                        "name": "MiniSkydive",
                        "prompt": _PERSONA_PROMPT[:_MAX_PERSONA_CHARS],
                    },
                    "instructions": _moss_instructions(),
                    "tools": [_MOSS_ACTION_TOOL],
                },
            },
        )
        await self._wait_for_action(ws, "session.updated")

        await self._ws_send_to(
            ws,
            {"action": "media.configure", "profile": "standard", "playback": "server"},
        )
        await self._wait_for_action(ws, "media.configured")

        await self._ws_send_to(ws, {"action": "mic_state", "enabled": True})

    async def _connection_loop(self, expected_sig: tuple[str, str, str, str]) -> None:
        import websockets

        self._exec_worker_task = asyncio.create_task(self._action_worker_loop())
        conn_params = inspect.signature(websockets.connect).parameters
        backoff = 1.0
        while (
            not self._closed
            and self.active_provider() == "moss_live"
            and self._config_signature() == expected_sig
        ):
            cfg = self._get_cfg()
            ws_url, headers = build_moss_realtime_endpoint(cfg)
            ws_kwargs: dict[str, Any] = {"max_size": 24 * 1024 * 1024}
            if "additional_headers" in conn_params:
                ws_kwargs["additional_headers"] = headers
            elif "extra_headers" in conn_params:
                ws_kwargs["extra_headers"] = headers
            if "proxy" in conn_params:
                ws_kwargs["proxy"] = resolve_ws_proxy(ws_url)
            self._ready.clear()
            self._ws_log.open_connection(ws_url)
            close_reason = "closed"
            try:
                print(f"[REALTIME:moss_live] connecting {ws_url}", flush=True)
                async with websockets.connect(ws_url, **ws_kwargs) as ws:
                    await self._handshake(ws)
                    self._ws = ws
                    self._response_active = False
                    self._started_response = False
                    self._pending_response_creates.clear()
                    self._audio_frames_rx = 0
                    self._audio_bytes_rx = 0
                    self._first_audio_logged = False
                    print("[REALTIME:moss_live] session ready (attached/configured/mic on)", flush=True)
                    self._ready.set()
                    backoff = 1.0
                    await self._consume(ws)
                self._ws = None
                self._response_active = False
                self._started_response = False
                self._pending_response_creates.clear()
                close_reason = "closed" if self._closed else "disconnected"
                if self._closed:
                    break
                await asyncio.sleep(0.25)
            except asyncio.CancelledError:
                close_reason = "cancelled"
                raise
            except Exception as exc:
                close_reason = f"error: {exc}"
                print(f"[REALTIME:moss_live] Connection error: {exc}", flush=True)
                self._ws = None
                self._pending_response_creates.clear()
                self._response_active = False
                self._started_response = False
                self._ready.set()  # unblock waiters cleanly on handshake/connect failure
                if self._closed:
                    break
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 10.0)
            finally:
                self._ws_log.close_connection(close_reason)
                self._ws = None

    # ------------------------------------------------------------------
    # Server event consumption
    # ------------------------------------------------------------------
    async def _consume(self, ws: Any) -> None:
        async for raw in ws:
            self._ws_log.log_incoming(raw)
            if isinstance(raw, (bytes, bytearray)):
                # Downlink audio (playback=server) is intentionally ignored in text-only UI mode.
                continue
            try:
                ev = json.loads(raw)
            except Exception:
                continue
            if not isinstance(ev, dict):
                continue
            action = str(ev.get("action") or "")
            data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
            try:
                if await self._handle_server_event(action, data, ev):
                    return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(
                    f"[REALTIME:moss_live] Event handler error for {action!r}: {exc}",
                    flush=True,
                )

    async def _handle_server_event(
        self, action: str, data: dict[str, Any], ev: dict[str, Any]
    ) -> bool:
        """Handle one server event; returns True when the connection should be re-established."""
        if action == "conversation.item.created":
            item = data.get("item") if isinstance(data.get("item"), dict) else {}
            itype = str(item.get("type") or "")
            if itype == "function_call_output":
                cid = str(item.get("call_id") or "").strip()
                if cid:
                    self._created_call_ids.add(cid)
                    if len(self._created_call_ids) > 128:
                        self._created_call_ids.clear()
                        self._created_call_ids.add(cid)
            elif itype == "message":
                self._message_item_created_count += 1
            self._item_created_event.set()
            return False

        if action in ("session_attached", "session.updated", "media.configured"):
            err = data.get("error") if isinstance(data, dict) else None
            if err:
                await self._emit_error(_stringify_error(err))
            return False

        if action == "response.created":
            cid = str(data.get("client_event_id") or "").strip() or None
            self._pop_pending_response_for_start(cid)
            raw_run_id = self._raw_run_id(data)
            if raw_run_id is not None:
                self._run_key({"run_id": raw_run_id}, bind=True, pop_pending=False)
            self._response_active = True
            self._started_response = True

        if action in (
            "input.speech.started",
            "input.speech.stopped",
            "input.transcript.done",
            "output.transcript.done",
            "response.created",
            "response.ended",
            "response.interrupted",
            "response.function_call_arguments.done",
            "input.completed",
            "session.paused",
            "session.resumed",
        ):
            brief = ""
            if isinstance(data, dict):
                if data.get("text"):
                    brief = f" text={str(data.get('text'))[:120]!r}"
                elif data.get("name"):
                    brief = f" name={data.get('name')} call_id={data.get('call_id')}"
                elif data.get("status"):
                    brief = f" status={data.get('status')}"
                elif data.get("outcome"):
                    brief = f" outcome={data.get('outcome')}"
            print(f"[REALTIME:moss_live] event {action}{brief}", flush=True)

        if action == "input.speech.started":
            await self._cancel_local_state("barge_in", send_remote=False)
            self._reset_turn_state(reset_steps=True)
            self._awaiting_barge_interrupt = True
            await self._emit("live.activity", who="user", active=True)
            await self._set_label("Listening", None)
            if not self._utterance_frame_sent:
                self._utterance_frame_sent = True
                frame = self._get_latest_frame()
                if frame is not None:
                    try:
                        await self._send_screen_frame_item(frame, _frame_caption(frame))
                    except Exception:
                        pass
            return False

        if action == "input.speech.stopped":
            await self._emit("live.activity", who="user", active=False)
            self._turn_t0 = time.perf_counter()
            return False

        if action == "input.transcript.updated":
            text = str(data.get("text") or "")
            if text:
                await self._emit("live.transcript", role="user", text=text, final=False)
            return False

        if action == "input.transcript.done":
            text = str(data.get("text") or "").strip()
            self._utterance_frame_sent = False
            if text:
                self._last_user_text = text
                await self._emit("live.transcript", role="user", text=text, final=True)
                if not self._active_turn_opened_task:
                    self._active_turn_opened_task = True
                    self._tool_retry_done = False
                    self._task_had_action = False
                    await self._open_task(text)
                if self._deferred_no_response > 0:
                    # input.completed arrived before its transcript.done: pair them now.
                    self._deferred_no_response -= 1
                    await self._maybe_force_reply(text)
                else:
                    self._pending_inputs.append(text)
            return False

        if action == "input.transcript.revised":
            text = str(data.get("text") or "").strip()
            if text:
                self._last_user_text = text
                if self._pending_inputs:
                    self._pending_inputs[-1] = text
                await self._emit("live.transcript", role="user", text=text, final=True)
            return False

        if action == "output.transcript.updated":
            run_id = self._run_key(data, bind=True)
            if run_id in self._ignored_runs:
                return False
            text = str(data.get("text") or "")
            if text:
                self._apply_output_snapshot(run_id, text)
            return False

        if action == "output.transcript.done":
            run_id = self._run_key(data, bind=True)
            if run_id in self._ignored_runs:
                return False
            st = self._get_run_state(run_id)
            if st["finalized"]:
                return False
            text = str(data.get("text") or "")
            st["done_text"] = text
            if text:
                self._apply_output_snapshot(run_id, text)
            if st["ended"] and not st["finalized"]:
                self._finalize_run(run_id)
            return False

        if action == "response.ended":
            await self._handle_response_ended(data)
            return False

        if action == "response.interrupted":
            await self._handle_response_interrupted(data)
            return False

        if action == "response.cancelled":
            cid = str(data.get("client_event_id") or "").strip()
            if cid and self._pending_response_creates.pop(cid, None) is not None:
                if not self._pending_response_creates and not self._started_response:
                    self._response_active = False
            return False

        if action == "response.function_call_arguments.done":
            await self._handle_function_call(data)
            return False

        if action == "input.completed":
            outcome = str(data.get("outcome") or "")
            text = self._pending_inputs.popleft() if self._pending_inputs else ""
            if not text:
                if outcome == "no_response":
                    self._deferred_no_response = min(self._deferred_no_response + 1, 4)
                return False
            if outcome == "no_response":
                await self._maybe_force_reply(text)
            return False

        if action == "response.done":
            # Tool-call summary only; never treated as turn completion.
            return False

        if action.startswith("response.audio."):
            return False

        if action == "error":
            err_obj = data.get("error") if isinstance(data.get("error"), dict) else {}
            code = str(err_obj.get("code") or "")
            msg = _extract_error_message(ev)
            cid = str(err_obj.get("client_event_id") or data.get("client_event_id") or "").strip()
            if cid and self._pending_response_creates.pop(cid, None) is not None:
                if not self._pending_response_creates and not self._started_response:
                    self._response_active = False
            if code == "unknown_response":
                # Stale cancel/race against an already-ended reply: harmless, log only.
                print(
                    f"[REALTIME:moss_live] Ignored stale error: code={code} message={msg}",
                    flush=True,
                )
                return False
            if code == "response_queue_full":
                await self._handle_response_queue_full(msg, code, ev, cid)
                return False
            await self._emit_error(msg, code=code, ev=ev)
            return False

        if action == "session.closed":
            self._last_session_usage = data.get("usage") or data or None
            print(
                f"[REALTIME:moss_live] session closed (audio_rx={self._audio_frames_rx} frames/{self._audio_bytes_rx}B)",
                flush=True,
            )
            return True

        # Unknown events are ignored gracefully (MOSS adds events without notice).
        return False

    async def _handle_response_queue_full(
        self, msg: str, code: str, ev: dict[str, Any], client_event_id: str
    ) -> None:
        rejected: dict[str, Any] | None = None
        if client_event_id and client_event_id in self._pending_response_creates:
            rejected = self._pending_response_creates.pop(client_event_id, None)
        elif self._pending_response_creates:
            last_id = next(reversed(self._pending_response_creates))
            rejected = self._pending_response_creates.pop(last_id, None)
        # Free remaining slots before retrying.
        await self._cancel_pending_response_creates()
        self._response_active = bool(self._pending_response_creates) or self._started_response
        recent = " | ".join(self._recent_actions)
        print(
            f"[REALTIME:moss_live] Recoverable error: code={code} message={msg} "
            f"rejected={'yes' if rejected else 'no'} recent_sent=[{recent}]",
            flush=True,
        )
        if rejected is not None and rejected.get("kind") == "instructions":
            attempts = int(rejected.get("attempts") or 0)
            if attempts < _MAX_QUEUE_FULL_RETRIES:
                self._schedule_queue_full_retry(rejected)
                return
            await self._emit_error(msg, code=code, ev=ev)

    async def _handle_response_ended(self, data: dict[str, Any]) -> None:
        raw_id = self._raw_run_id(data)
        if raw_id is not None and raw_id in self._ignored_runs:
            return
        if self._current_run_bound and raw_id is not None and raw_id != self._current_run_key:
            self._ignore_run(raw_id)
            return
        if not self._current_run_bound and self._awaiting_barge_interrupt:
            self._ignore_run(raw_id or self._current_run_key)
            self._awaiting_barge_interrupt = False
            return
        if raw_id is not None and not self._current_run_bound:
            self._current_run_key = raw_id
            self._current_run_bound = True
            self._awaiting_barge_interrupt = False
        run_id = raw_id or self._current_run_key
        self._response_active = False
        self._started_response = False
        st = self._get_run_state(run_id)
        if st["finalized"]:
            return
        st["ended"] = True
        if data.get("text") is not None and st.get("done_text") is None:
            st["done_text"] = str(data.get("text"))
        self._finalize_run(run_id)

    async def _handle_response_interrupted(self, data: dict[str, Any]) -> None:
        raw_id = self._raw_run_id(data)
        if raw_id is not None and raw_id in self._ignored_runs:
            return
        if self._current_run_bound and raw_id is not None and raw_id != self._current_run_key:
            self._ignore_run(raw_id)
            return
        if not self._current_run_bound and self._awaiting_barge_interrupt:
            self._ignore_run(raw_id or self._current_run_key)
            self._awaiting_barge_interrupt = False
            return
        run_id = raw_id or self._current_run_key
        self._response_active = False
        self._started_response = False
        st = self._get_run_state(run_id)
        if st["finalized"]:
            return
        st["finalized"] = True
        self._ignored_runs.add(run_id)
        self._trim_ignored()
        # No sentinel is enqueued for interrupted replies; cancel local work & close task directly.
        await self._cancel_local_state("interrupted", send_remote=False)

    # ------------------------------------------------------------------
    # Output transcript delta / run tracking
    # ------------------------------------------------------------------
    def _raw_run_id(self, data: dict[str, Any]) -> str | None:
        rid = data.get("run_id")
        if rid is None:
            rid = data.get("turn_id")
        if rid is None:
            return None
        s = str(rid).strip()
        return s or None

    def _run_key(self, data: dict[str, Any], *, bind: bool, pop_pending: bool = True) -> str:
        raw = self._raw_run_id(data)
        if raw is None:
            return self._current_run_key
        if raw in self._ignored_runs:
            return raw
        if bind:
            bound_new = False
            if not self._current_run_bound:
                self._current_run_key = raw
                self._current_run_bound = True
                self._awaiting_barge_interrupt = False
                bound_new = True
            elif raw != self._current_run_key and self._current_run_key in self._ignored_runs:
                self._current_run_key = raw
                self._current_run_bound = True
                self._awaiting_barge_interrupt = False
                bound_new = True
            if bound_new:
                # The response clearly started even if response.created carried no
                # client_event_id (older gateways / test doubles).
                if pop_pending:
                    self._pop_pending_response_for_start(None)
                self._response_active = True
                self._started_response = True
            self._last_seen_run_id = raw
        return raw

    def _get_run_state(self, run_id: str) -> dict[str, Any]:
        st = self._run_states.get(run_id)
        if st is None:
            st = {"emitted": "", "done_text": None, "ended": False, "finalized": False}
            self._run_states[run_id] = st
            if len(self._run_states) > 64:
                oldest = next(iter(self._run_states))
                if oldest != self._current_run_key:
                    self._run_states.pop(oldest, None)
        return st

    def _ignore_run(self, run_id: str) -> None:
        st = self._get_run_state(run_id)
        st["finalized"] = True
        self._ignored_runs.add(run_id)
        self._trim_ignored()

    def _trim_ignored(self) -> None:
        if len(self._ignored_runs) > 128:
            for old in list(self._ignored_runs)[:64]:
                self._ignored_runs.discard(old)

    def _mark_current_run_ignored(self) -> None:
        if self._current_run_bound:
            self._ignored_runs.add(self._current_run_key)
        if self._last_seen_run_id:
            self._ignored_runs.add(self._last_seen_run_id)
        self._trim_ignored()

    def _apply_output_snapshot(self, run_id: str, text: str) -> None:
        st = self._get_run_state(run_id)
        if st["finalized"]:
            return
        old = st["emitted"]
        if text == old:
            return
        if text.startswith(old):
            suffix = text[len(old):]
            st["emitted"] = text
            if suffix:
                self._enqueue_text_delta(suffix)
        elif old.startswith(text):
            return
        else:
            # Diverged revision: skip without re-executing previously emitted lines.
            st["emitted"] = text

    def _finalize_run(self, run_id: str) -> None:
        st = self._get_run_state(run_id)
        if st["finalized"]:
            return
        final_text = st.get("done_text")
        if final_text is not None:
            self._apply_output_snapshot(run_id, final_text)
        st["finalized"] = True
        self._ignored_runs.add(run_id)
        self._trim_ignored()
        if run_id == self._current_run_key:
            self._enqueue_turn_complete()

    # ------------------------------------------------------------------
    # Turn state / action execution
    # ------------------------------------------------------------------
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
            self._tool_retry_done = False
            self._task_had_action = False
            self._task_executed_lines = []
        self._turn_serial += 1
        self._current_run_key = f"turn-{self._turn_serial}"
        self._current_run_bound = False
        self._last_seen_run_id = None
        self._awaiting_barge_interrupt = False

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
        self._exec_queue.put_nowait(None)

    async def _maybe_force_reply(self, text: str) -> None:
        """MOSS often decides `no_response` for genuine commands; force a reply so the task runs."""
        cleaned = (text or "").strip()
        if not cleaned or self._turn_cancelled or self._ws is None:
            return
        if _is_trivial_transcript(cleaned):
            return
        print(
            f"[REALTIME:moss_live] input.completed no_response -> forcing response for {cleaned[:80]!r}",
            flush=True,
        )
        await self._set_label("Working", "Action")
        await self._request_response(_SUBMIT_INSTRUCTIONS)

    async def _handle_function_call(self, data: dict[str, Any]) -> None:
        """Handle a MOSS `response.function_call_arguments.done` for `skydive_action`."""
        name = str(data.get("name") or "")
        if name != _MOSS_ACTION_TOOL_NAME:
            print(f"[REALTIME:moss_live] ignoring tool call for unknown tool {name!r}", flush=True)
            return
        raw_arguments = data.get("arguments")
        args: Any = raw_arguments
        if isinstance(raw_arguments, str):
            try:
                args = json.loads(raw_arguments)
            except Exception:
                args = {"lines": raw_arguments}
        lines_val = args.get("lines") if isinstance(args, dict) else None
        if isinstance(lines_val, str):
            lines = [ln.strip() for ln in lines_val.splitlines() if ln.strip()]
        elif isinstance(lines_val, list):
            lines = [str(ln).strip() for ln in lines_val if str(ln).strip()]
        else:
            lines = []
        call_id = str(data.get("call_id") or data.get("item_id") or "").strip()
        if not call_id or not lines:
            print(
                f"[REALTIME:moss_live] ignoring malformed tool call call_id={call_id!r} args={str(raw_arguments)[:200]!r}",
                flush=True,
            )
            return
        if self._turn_cancelled:
            return
        run_id = str(data.get("response_id") or data.get("run_id") or "").strip()
        if run_id:
            self._run_key({"run_id": run_id}, bind=True)
        self._response_active = True
        self._started_response = True
        self._awaiting_barge_interrupt = False
        if not self._active_turn_opened_task:
            self._active_turn_opened_task = True
            title = self._last_user_text[:120] if self._last_user_text else "Realtime voice command"
            await self._open_task(title)
        print(
            f"[REALTIME:moss_live] tool call {name} call_id={call_id} lines={lines}",
            flush=True,
        )
        self._exec_queue.put_nowait(_ToolCall(call_id=call_id, lines=lines, raw_arguments=str(raw_arguments or "")))

    async def _action_worker_loop(self) -> None:
        while not self._closed:
            item = await self._exec_queue.get()
            if item is None:
                await self._on_turn_finished()
                continue
            if isinstance(item, _ToolCall):
                await self._run_tool_call(item)
                continue
            if self._turn_cancelled:
                continue
            await self._execute_action_line(str(item))

    async def _execute_action_line(self, item: str) -> Any:
        raw_line = item.strip().strip("`")
        if not raw_line or raw_line.lower() in ("plaintext", "text", "bash"):
            return None
        parsed = parse_action_line(raw_line)
        if parsed is None:
            return None
        self._turn_any_cmd = True
        self._task_had_action = True
        self._task_executed_lines.append(raw_line)
        if len(self._task_executed_lines) > 32:
            del self._task_executed_lines[:-32]
        verb = parsed.verb.lower()
        if verb in ("done", "noop"):
            self._turn_saw_terminal = True
        elif verb not in _NON_GUI_VERBS:
            self._turn_acted_gui = True

        if not self._active_turn_opened_task and verb != "noop":
            self._active_turn_opened_task = True
            await self._open_task("Realtime voice command")

        frame = self._get_latest_frame()
        mapped_cmd = _convert_norm1000_cmd_to_session_space(
            parsed, frame, self._get_coord_space()
        )
        await self._execute_action(mapped_cmd, frame)
        return parsed

    async def _create_item_and_wait(self, item: dict[str, Any], *, timeout: float = 2.5) -> None:
        item_type = str(item.get("type") or "")
        call_id = str(item.get("call_id") or "").strip()
        if item_type == "function_call_output" and call_id:
            self._created_call_ids.discard(call_id)
            self._item_created_event.clear()
            await self._ws_send({"action": "conversation.item.create", "item": item})
            deadline = time.monotonic() + timeout
            while call_id not in self._created_call_ids:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._item_created_event.clear()
                try:
                    await asyncio.wait_for(self._item_created_event.wait(), timeout=remaining)
                except TimeoutError:
                    break
            return
        if item_type == "message":
            target = self._message_item_created_count + 1
            self._item_created_event.clear()
            await self._ws_send({"action": "conversation.item.create", "item": item})
            deadline = time.monotonic() + timeout
            while self._message_item_created_count < target:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._item_created_event.clear()
                try:
                    await asyncio.wait_for(self._item_created_event.wait(), timeout=remaining)
                except TimeoutError:
                    break
            return
        await self._ws_send({"action": "conversation.item.create", "item": item})

    async def _run_tool_call(self, tc: _ToolCall) -> None:
        executed: list[str] = []
        if not self._turn_cancelled:
            for line in tc.lines:
                if self._turn_cancelled:
                    break
                parsed = await self._execute_action_line(line)
                if parsed is not None:
                    executed.append(line)

        status = "cancelled" if self._turn_cancelled else "ok"
        output = json.dumps(
            {
                "status": status,
                "executed": executed,
                "acted_gui": bool(self._turn_acted_gui),
                "terminal": bool(self._turn_saw_terminal),
            },
            ensure_ascii=False,
        )
        if self._ws is not None:
            await self._create_item_and_wait(
                {
                    "type": "function_call_output",
                    "call_id": tc.call_id,
                    "output": output,
                }
            )
        if self._turn_cancelled:
            self._response_active = False
            self._started_response = False
            return

        # `done` already executed: finish the task without another model turn.
        if self._turn_saw_terminal:
            self._response_active = False
            self._started_response = False
            self._mark_current_run_ignored()
            if self._active_turn_opened_task:
                self._active_turn_opened_task = False
                await self._close_task("completed", "completed")
            await self._set_label("Listening", None)
            self._reset_turn_state(reset_steps=True)
            return

        # Tool call produced only non-GUI lines (e.g. `say`): treat the turn as complete.
        if not self._turn_acted_gui:
            self._response_active = False
            self._started_response = False
            self._mark_current_run_ignored()
            if self._active_turn_opened_task:
                self._active_turn_opened_task = False
                await self._close_task("completed", "completed")
            await self._set_label("Listening", None)
            self._reset_turn_state(reset_steps=True)
            return

        self._step_count += 1
        max_steps = max(1, self._get_max_steps())
        if self._step_count >= max_steps:
            self._response_active = False
            self._started_response = False
            if self._active_turn_opened_task:
                self._active_turn_opened_task = False
                await self._close_task("max_steps", "max_steps")
            await self._set_label("Listening", None)
            self._reset_turn_state(reset_steps=True)
            return

        # Closed-loop GUI continuation: capture a fresh post-action screenshot, submit it with
        # the tool result, then continue the same MOSS reply via `response.create.call_ids`.
        await self._set_label("Working", "Planning")
        latest = self._get_latest_frame()
        cur_seq = (latest.seq + 1) if latest else self._step_count
        fresh = await self._capture_fresh(cur_seq)
        next_frame = fresh or latest
        if self._turn_cancelled:
            self._response_active = False
            return
        self._reset_turn_state(reset_steps=False)
        self._tool_retry_done = False
        await self._set_label("Working", "Action")
        content: list[dict[str, Any]] = []
        if next_frame is not None and len(next_frame.jpeg_bytes) <= _MAX_IMAGE_BYTES:
            content.append({"type": "input_image", "image_url": next_frame.data_url()})
        content.append(
            {
                "type": "input_text",
                "text": (
                    f"[Step {self._step_count}/{max_steps} executed. Inspect the updated screen above: "
                    "call `skydive_action` with the next required action line(s), or include "
                    '`done "completed"` if the goal is achieved.]'
                ),
            }
        )
        await self._create_item_and_wait(
            {"type": "message", "role": "user", "content": content}
        )
        self._response_active = True
        self._started_response = True
        sent = await self._ws_send(
            {"action": "response.create", "response": {"call_ids": [tc.call_id]}}
        )
        if not sent:
            self._response_active = bool(self._pending_response_creates) or self._started_response

    async def _send_continuation_retry_message(self) -> None:
        """Re-attach a fresh screenshot and restate the goal after a prose-only continuation.

        MOSS often completes a `response.create.call_ids` continuation silently or with prose
        instead of issuing the next tool call. A new user message with the current screen and
        the original request reliably restarts the tool-call loop for the remaining steps.
        """
        latest = self._get_latest_frame()
        cur_seq = (latest.seq + 1) if latest else self._step_count
        fresh = await self._capture_fresh(cur_seq)
        next_frame = fresh or latest
        if self._turn_cancelled:
            return
        content: list[dict[str, Any]] = []
        if next_frame is not None and len(next_frame.jpeg_bytes) <= _MAX_IMAGE_BYTES:
            content.append({"type": "input_image", "image_url": next_frame.data_url()})
        executed = "; ".join(self._task_executed_lines[-4:])
        lines = ["[Task continuation]"]
        if self._last_user_text:
            lines.append(f"Original user request: {self._last_user_text}")
        if executed:
            lines.append(f"Executed so far: {executed}")
        lines.append(
            "Continue the task now. Inspect the updated screen above and call `skydive_action` "
            "with the next required executable action line(s), or with `done \"completed\"` if "
            "the goal is fully achieved. Do not repeat already executed actions and do not reply "
            "with plain natural-language text."
        )
        content.append({"type": "input_text", "text": "\n".join(lines)})
        await self._create_item_and_wait(
            {"type": "message", "role": "user", "content": content}
        )

    async def _on_turn_finished(self) -> None:
        if self._turn_cancelled:
            return
        # MOSS sometimes answers a real command (or a tool continuation) with prose instead of
        # calling the action tool. Retry once per response with the strict tool-calling
        # instruction before giving up on this utterance.
        if (
            not self._turn_acted_gui
            and not self._turn_saw_terminal
            and not self._turn_any_cmd
            and self._active_turn_opened_task
            and self._last_user_text
            and not self._tool_retry_done
        ):
            self._tool_retry_done = True
            mid_task = self._task_had_action or self._step_count > 0
            print(
                "[REALTIME:moss_live] reply had no tool call/action -> "
                f"retrying with forced {'continuation' if mid_task else 'tool'} instructions",
                flush=True,
            )
            await self._set_label("Working", "Action")
            if mid_task:
                await self._send_continuation_retry_message()
                self._turn_t0 = time.perf_counter()
                await self._request_response(_CONTINUATION_INSTRUCTIONS)
            else:
                await self._request_response(_SUBMIT_INSTRUCTIONS)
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

            # Closed-loop GUI continuation: capture a fresh post-action screenshot & request next step.
            await self._set_label("Working", "Planning")
            latest = self._get_latest_frame()
            cur_seq = (latest.seq + 1) if latest else self._step_count
            fresh = await self._capture_fresh(cur_seq)
            next_frame = fresh or latest
            if self._turn_cancelled:
                return
            self._reset_turn_state(reset_steps=False)
            self._tool_retry_done = False
            await self._set_label("Working", "Action")
            cont_prompt = (
                f"[Step {self._step_count}/{max_steps} executed. Inspect the updated screen above: "
                'emit the next required action line(s), or `done "completed"` if the goal is achieved.]'
            )
            content: list[dict[str, Any]] = []
            if next_frame is not None and len(next_frame.jpeg_bytes) <= _MAX_IMAGE_BYTES:
                content.append({"type": "input_image", "image_url": next_frame.data_url()})
            content.append({"type": "input_text", "text": cont_prompt})
            await self._ws_send(
                {
                    "action": "conversation.item.create",
                    "item": {"type": "message", "role": "user", "content": content},
                }
            )
            await self._request_response(_CONTINUATION_INSTRUCTIONS)
            return

        if self._active_turn_opened_task:
            self._active_turn_opened_task = False
            await self._close_task("completed", "completed")
        await self._set_label("Listening", None)
