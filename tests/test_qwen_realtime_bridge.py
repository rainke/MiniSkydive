"""Offline tests for the Qwen Omni Realtime (`qwen_realtime`) provider."""
from __future__ import annotations

import asyncio
import base64
import io
import json
import socket
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import websockets
from PIL import Image, ImageDraw

from skydive_agent.api.skydive_session import resample_pcm16
from skydive_agent.config import LLMConfig
from skydive_agent.llm.qwen_realtime import encode_qwen_image_b64
from skydive_agent.llm.realtime_bridge import (
    RealtimeSessionBridge,
    build_realtime_endpoint,
    build_realtime_system_prompt,
    resolve_realtime_provider,
)
from skydive_agent.types import ActionCommand, ActionResult, ScreenFrame


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _FakeStartVad:
    """Deterministic local VAD stub: emits speech_start once, then speech_chunk."""

    def __init__(self) -> None:
        self.in_speech = False

    def reset(self) -> None:
        self.in_speech = False

    def feed(self, pcm16: bytes) -> list[Any]:
        if not self.in_speech:
            self.in_speech = True
            return [SimpleNamespace(kind="speech_start", pcm=pcm16)]
        return [SimpleNamespace(kind="speech_chunk", pcm=pcm16)]


class _ScriptedVad:
    def __init__(self, kinds: list[str]) -> None:
        self._kinds = list(kinds)
        self.in_speech = False

    def reset(self) -> None:
        self.in_speech = False

    def feed(self, pcm16: bytes) -> list[Any]:
        if not self._kinds:
            return []
        kind = self._kinds.pop(0)
        if kind == "speech_end":
            self.in_speech = False
            return [SimpleNamespace(kind="speech_end", pcm=pcm16)]
        if kind == "speech_start":
            self.in_speech = True
        return [SimpleNamespace(kind=kind, pcm=pcm16)]


def _make_jpeg(w: int = 800, h: int = 500, color: tuple[int, int, int] = (24, 36, 52)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG", quality=60)
    return buf.getvalue()


async def _wait_until(predicate: Any, timeout: float = 4.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not met before timeout")


# ---------------------------------------------------------------------------
# 1. Provider detection + endpoint builder
# ---------------------------------------------------------------------------
def test_qwen_provider_detection_and_endpoint_builder():
    assert resolve_realtime_provider(LLMConfig(dialect="deepseek", model="qwen3.5-omni-flash-realtime")) == "qwen_realtime"
    assert (
        resolve_realtime_provider(LLMConfig(dialect="deepseek", model="qwen3-omni-flash-realtime-2025-09-15"))
        == "qwen_realtime"
    )
    assert resolve_realtime_provider(LLMConfig(dialect="qwen_realtime", model="your-vision-model")) == "qwen_realtime"

    # OpenAI / Gemini / HTTP VLM detection stays unchanged.
    assert (
        resolve_realtime_provider(LLMConfig(dialect="openai_realtime", model="gpt-4o-realtime-preview"))
        == "openai_realtime"
    )
    assert resolve_realtime_provider(LLMConfig(dialect="gemini_live", model="gemini-2.0-flash-exp")) == "gemini_live"
    assert resolve_realtime_provider(LLMConfig(dialect="deepseek", model="deepseek-v4")) is None

    # Empty/stale default URL + placeholder model -> DashScope default host & default model.
    default_url, default_hdr = build_realtime_endpoint(
        LLMConfig(
            dialect="qwen_realtime",
            base_url="http://127.0.0.1:8000/v1",
            model="your-vision-model",
            api_key_value="sk-qwen-123",
        ),
        "qwen_realtime",
    )
    assert default_url == "wss://dashscope.aliyuncs.com/api-ws/v1/realtime?model=qwen3.5-omni-flash-realtime"
    assert default_hdr == {"Authorization": "Bearer sk-qwen-123"}
    assert "OpenAI-Beta" not in default_hdr
    assert "sk-qwen-123" not in default_url

    # DashScope HTTP origin and compatible-mode URL -> default WS endpoint.
    for base_url in (
        "https://dashscope.aliyuncs.com",
        "https://dashscope.aliyuncs.com/compatible-mode/v1",
    ):
        url, hdr = build_realtime_endpoint(
            LLMConfig(
                dialect="qwen_realtime",
                base_url=base_url,
                model="qwen3.5-omni-flash-realtime",
                api_key_value="sk-dash",
            ),
            "qwen_realtime",
        )
        assert url == "wss://dashscope.aliyuncs.com/api-ws/v1/realtime?model=qwen3.5-omni-flash-realtime"
        assert hdr == {"Authorization": "Bearer sk-dash"}
        assert "OpenAI-Beta" not in hdr

    # International host is preserved.
    intl_url, intl_hdr = build_realtime_endpoint(
        LLMConfig(
            dialect="qwen_realtime",
            base_url="https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
            model="qwen3-omni-flash-realtime-2025-09-15",
            api_key_value="sk-intl",
        ),
        "qwen_realtime",
    )
    assert intl_url == (
        "wss://dashscope-intl.aliyuncs.com/api-ws/v1/realtime?model=qwen3-omni-flash-realtime-2025-09-15"
    )
    assert intl_hdr == {"Authorization": "Bearer sk-intl"}

    # Workspace ws(s) URL with explicit path is preserved verbatim (plus ?model=).
    ws_base = "wss://ws-abc123.cn-beijing.maas.aliyuncs.com/api-ws/v1/realtime"
    ws_url, ws_hdr = build_realtime_endpoint(
        LLMConfig(
            dialect="qwen_realtime",
            base_url=ws_base,
            model="qwen3.5-omni-flash-realtime",
            api_key_value="sk-ws",
        ),
        "qwen_realtime",
    )
    assert ws_url == f"{ws_base}?model=qwen3.5-omni-flash-realtime"
    assert ws_hdr == {"Authorization": "Bearer sk-ws"}
    assert "OpenAI-Beta" not in ws_hdr

    # Workspace ws(s) URL without path gets `/api-ws/v1/realtime` appended.
    ws_root_url, _ = build_realtime_endpoint(
        LLMConfig(
            dialect="qwen_realtime",
            base_url="wss://ws-abc123.cn-beijing.maas.aliyuncs.com",
            model="qwen3.5-omni-flash-realtime",
            api_key_value="sk-ws",
        ),
        "qwen_realtime",
    )
    assert ws_root_url == f"{ws_base}?model=qwen3.5-omni-flash-realtime"

    # https arriving with a realtime path converts scheme to wss and keeps the path.
    converted_url, _ = build_realtime_endpoint(
        LLMConfig(
            dialect="qwen_realtime",
            base_url="https://ws-abc123.cn-beijing.maas.aliyuncs.com/api-ws/v1/realtime",
            model="qwen3.5-omni-flash-realtime",
            api_key_value="sk-ws",
        ),
        "qwen_realtime",
    )
    assert converted_url == f"{ws_base}?model=qwen3.5-omni-flash-realtime"

    # Existing query params are preserved; model is added only when absent, and never auth in query.
    query_url, _ = build_realtime_endpoint(
        LLMConfig(
            dialect="qwen_realtime",
            base_url=f"{ws_base}?foo=bar",
            model="qwen3.5-omni-flash-realtime",
            api_key_value="sk-secret",
        ),
        "qwen_realtime",
    )
    assert query_url == f"{ws_base}?foo=bar&model=qwen3.5-omni-flash-realtime"
    assert "sk-secret" not in query_url
    kept_model_url, _ = build_realtime_endpoint(
        LLMConfig(
            dialect="qwen_realtime",
            base_url=f"{ws_base}?model=custom-model",
            model="ignored-model",
            api_key_value="sk-secret",
        ),
        "qwen_realtime",
    )
    assert kept_model_url == f"{ws_base}?model=custom-model"

    # No token -> no Authorization header (and no OpenAI-Beta).
    _, empty_hdr = build_realtime_endpoint(
        LLMConfig(
            dialect="qwen_realtime",
            base_url="",
            model="qwen3.5-omni-flash-realtime",
            api_key_value="",
            api_key_cleared=True,
        ),
        "qwen_realtime",
    )
    assert empty_hdr == {}


# ---------------------------------------------------------------------------
# 2. Image encoder caps base64 payload and downscales large screenshots
# ---------------------------------------------------------------------------
def test_qwen_image_encoder_downscales_and_caps_base64():
    rng = np.random.default_rng(7)
    noisy = rng.integers(0, 256, size=(1080, 1920, 3), dtype=np.uint8)
    buf = io.BytesIO()
    Image.fromarray(noisy).save(buf, format="JPEG", quality=95)
    big_jpeg = buf.getvalue()

    b64 = encode_qwen_image_b64(big_jpeg)
    assert b64 is not None
    assert not b64.startswith("data:")
    assert len(b64) <= 262144

    decoded = base64.b64decode(b64)
    assert decoded[:2] == b"\xff\xd8"
    with Image.open(io.BytesIO(decoded)) as img:
        assert max(img.size) <= 1280

    # A normal 1280x720 screen capture stays at full 720p instead of shrinking to 960px.
    screen = Image.new("RGB", (1280, 720), (36, 40, 46))
    draw = ImageDraw.Draw(screen)
    for row in range(5):
        for col in range(10):
            x0, y0 = 40 + col * 118, 110 + row * 105
            draw.rounded_rectangle((x0, y0, x0 + 92, y0 + 78), radius=28, fill=(74, 78, 86))
    buf = io.BytesIO()
    screen.save(buf, format="JPEG", quality=72)
    b64 = encode_qwen_image_b64(buf.getvalue())
    assert b64 is not None and len(b64) <= 262144
    with Image.open(io.BytesIO(base64.b64decode(b64))) as img:
        assert img.size == (1280, 720)

    assert encode_qwen_image_b64(b"not-a-jpeg") is None
    assert encode_qwen_image_b64(b"") is None


# ---------------------------------------------------------------------------
# 3. Bridge end-to-end against a local mock Qwen Realtime WebSocket server
# ---------------------------------------------------------------------------
def test_qwen_realtime_bridge_handshake_audio_image_text_and_continuation():
    port = _free_port()
    received: list[dict[str, Any]] = []
    response_turn = {"n": 0}

    async def handler(ws: Any) -> None:
        await ws.send(json.dumps({"type": "session.created", "session": {"id": "sess-qwen-mock"}}))
        async for raw in ws:
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="replace")
            ev = json.loads(raw)
            received.append(ev)
            etype = ev.get("type")
            if etype == "session.update":
                await ws.send(json.dumps({"type": "session.updated", "session": ev.get("session")}))
            elif etype == "input_audio_buffer.commit":
                await ws.send(json.dumps({"type": "input_audio_buffer.committed"}))
            elif etype == "response.create":
                response_turn["n"] += 1
                if response_turn["n"] == 1:
                    await ws.send(
                        json.dumps(
                            {
                                "type": "response.text.delta",
                                "delta": 'say "你好 Qwen"\nclick 500 500 left\n',
                            }
                        )
                    )
                    await ws.send(json.dumps({"type": "response.done"}))
                else:
                    await ws.send(json.dumps({"type": "response.text.delta", "delta": 'done "clicked"\n'}))
                    await ws.send(json.dumps({"type": "response.done"}))

    async def scenario() -> None:
        cfg = LLMConfig(
            dialect="qwen_realtime",
            base_url=f"ws://127.0.0.1:{port}/api-ws/v1/realtime",
            model="qwen3.5-omni-flash-realtime",
            api_key_value="sk-qwen-local",
        )
        events: list[tuple[str, dict[str, Any]]] = []
        actions: list[ActionCommand] = []
        task_history: list[tuple[Any, ...]] = []
        labels: list[tuple[str, str | None]] = []
        latest: dict[str, Any] = {
            "frame": ScreenFrame(jpeg_bytes=_make_jpeg(1600, 1000), width=1600, height=1000, seq=1)
        }

        async def emit(event_type: str, **data: Any) -> None:
            events.append((event_type, data))

        async def set_label(text: str, detail: str | None = None) -> None:
            labels.append((text, detail))

        async def open_task(title: str) -> None:
            task_history.append(("open", title))

        async def close_task(outcome: str, reason: str) -> None:
            task_history.append(("close", outcome, reason))

        async def execute_action(cmd: ActionCommand, frame: ScreenFrame | None) -> ActionResult:
            actions.append(cmd)
            return ActionResult(command=cmd, ok=True)

        async def capture_fresh(seq: int) -> ScreenFrame | None:
            frame = ScreenFrame(jpeg_bytes=_make_jpeg(480, 320, (70, 90, 120)), width=480, height=320, seq=seq)
            latest["frame"] = frame
            return frame

        bridge = RealtimeSessionBridge(
            cfg_getter=lambda: cfg,
            coord_space_getter=lambda: "norm1000",
            max_steps_getter=lambda: 3,
            latest_frame_getter=lambda: latest["frame"],
            fresh_frame_capturer=capture_fresh,
            action_executor=execute_action,
            event_emitter=emit,
            label_setter=set_label,
            on_task_open=open_task,
            on_task_close=close_task,
            pcm24_to_16k=lambda pcm: resample_pcm16(pcm, 24000, 16000),
        )
        try:
            assert await bridge.ensure_connected() is True
            bridge._qwen_vad = _FakeStartVad()

            session_updates = [m for m in received if m.get("type") == "session.update"]
            assert len(session_updates) == 1
            session = session_updates[0]["session"]
            assert session["modalities"] == ["text"]
            assert session["instructions"] == build_realtime_system_prompt()
            assert session["temperature"] == 0.2
            assert session["input_audio_format"] == "pcm"
            assert session["input_audio_transcription"] == {"model": "qwen3-asr-flash-realtime"}
            assert session["turn_detection"] is None
            assert "gpt-4o-mini-transcribe" not in json.dumps(session_updates[0])

            # A frame before any audio is kept pending and NOT sent yet.
            await bridge.push_frame(latest["frame"], 0.5)
            await asyncio.sleep(0.05)
            assert not any(m.get("type") == "input_image_buffer.append" for m in received)

            # First 24 kHz audio chunk -> resampled 16 kHz append, then pending image flushes.
            pcm24k = np.zeros(2400, dtype=np.int16).tobytes()
            await bridge.push_audio_24k(pcm24k)
            await _wait_until(lambda: any(m.get("type") == "input_image_buffer.append" for m in received))
            await _wait_until(lambda: any(e[0] == "live.activity" for e in events))

            audio_msgs = [m for m in received if m.get("type") == "input_audio_buffer.append"]
            image_msgs = [m for m in received if m.get("type") == "input_image_buffer.append"]
            assert len(audio_msgs) >= 1 and len(image_msgs) == 1

            raw16k = base64.b64decode(audio_msgs[0]["audio"])
            assert len(raw16k) % 2 == 0
            assert len(raw16k) < len(pcm24k)
            # 2400 samples @ 24 kHz -> 1600 samples @ 16 kHz = 3200 bytes.
            assert abs(len(raw16k) - 3200) <= 4

            audio_idx = next(i for i, m in enumerate(received) if m.get("type") == "input_audio_buffer.append")
            image_idx = next(i for i, m in enumerate(received) if m.get("type") == "input_image_buffer.append")
            assert image_idx > audio_idx

            img_b64 = image_msgs[0]["image"]
            assert not img_b64.startswith("data:")
            assert len(img_b64) <= 262144
            assert base64.b64decode(img_b64)[:2] == b"\xff\xd8"

            # Qwen send rate limiting: ~0.9s minimum interval, 3s heartbeat on stable screens.
            bridge._last_qwen_image_sent_at = time.monotonic() - 1.0
            await bridge.push_frame(latest["frame"], 0.0)
            await asyncio.sleep(0.05)
            assert len([m for m in received if m.get("type") == "input_image_buffer.append"]) == 1

            bridge._last_qwen_image_sent_at = time.monotonic() - 1.0
            await bridge.push_frame(latest["frame"], 0.5)
            await _wait_until(
                lambda: len([m for m in received if m.get("type") == "input_image_buffer.append"]) == 2
            )

            bridge._last_qwen_image_sent_at = time.monotonic() - 0.1
            await bridge.push_frame(latest["frame"], 0.5)
            await asyncio.sleep(0.05)
            assert len([m for m in received if m.get("type") == "input_image_buffer.append"]) == 2

            bridge._last_qwen_image_sent_at = time.monotonic() - 3.1
            await bridge.push_frame(latest["frame"], 0.0)
            await _wait_until(
                lambda: len([m for m in received if m.get("type") == "input_image_buffer.append"]) == 3
            )

            # Text task -> text-only turn still attaches current screenshot via
            # silence+image buffer commit, then input_text item -> 2-step GUI continuation.
            assert await bridge.submit_text("Click the button") is True
            await _wait_until(
                lambda: any(len(t) >= 2 and t[0] == "close" and t[1] == "completed" for t in task_history),
                timeout=5.0,
            )
            await _wait_until(lambda: any(lbl[0] == "Listening" for lbl in labels), timeout=2.0)

            assert [cmd.verb for cmd in actions] == ["say", "click", "done"]
            assert actions[0].args.get("text") == "你好 Qwen"
            assert float(actions[1].args.get("x")) == 500.0
            assert float(actions[1].args.get("y")) == 500.0
            assert ("open", "Click the button") in task_history
            assert ("close", "completed", "completed") in task_history

            item_msgs = [m for m in received if m.get("type") == "conversation.item.create"]
            assert len(item_msgs) == 2
            for item_msg in item_msgs:
                assert item_msg["item"]["type"] == "message"
                assert item_msg["item"]["role"] == "user"
                assert [part["type"] for part in item_msg["item"]["content"]] == ["input_text"]
            assert "Click the button" in item_msgs[0]["item"]["content"][0]["text"]
            assert "[Step 1/" in item_msgs[1]["item"]["content"][0]["text"]

            # Qwen stays in Manual mode for both voice and text turns.
            all_session_updates = [m for m in received if m.get("type") == "session.update"]
            assert len(all_session_updates) == 1

            # Both text turns append a silent 100ms audio frame + screenshot and commit
            # the buffer before creating the input_text item. Existing 3 live frames + 2
            # text-turn screenshots (initial + continuation fresh frame) = 5 image appends.
            all_images = [m for m in received if m.get("type") == "input_image_buffer.append"]
            assert len(all_images) == 5
            commit_indices = [i for i, m in enumerate(received) if m.get("type") == "input_audio_buffer.commit"]
            item_indices = [i for i, m in enumerate(received) if m.get("type") == "conversation.item.create"]
            assert len(commit_indices) == 2 and len(item_indices) == 2
            for commit_idx, item_idx in zip(commit_indices, item_indices):
                assert commit_idx < item_idx
                assert [received[j].get("type") for j in (commit_idx - 2, commit_idx - 1)] == [
                    "input_audio_buffer.append",
                    "input_image_buffer.append",
                ]
            all_audio_msgs = [m for m in received if m.get("type") == "input_audio_buffer.append"]
            text_turn_audio = [base64.b64decode(m["audio"]) for m in all_audio_msgs[1:]]
            assert len(text_turn_audio) == 2
            assert all(len(raw) == 3200 and raw == b"\x00" * 3200 for raw in text_turn_audio)

            response_creates = [m for m in received if m.get("type") == "response.create"]
            assert len(response_creates) == 2
            assert all(m.get("response", {}).get("modalities") == ["text"] for m in response_creates)

            # Never emit OpenAI `input_image` content items for Qwen.
            for msg in received:
                item = msg.get("item")
                if isinstance(item, dict):
                    for part in item.get("content") or []:
                        assert part.get("type") != "input_image"
            assert not any(m.get("type") == "input_image" for m in received)

            # Qwen cancel/barge-in sends both response.cancel and input_audio_buffer.clear.
            assert any(m.get("type") == "response.cancel" for m in received)
            assert any(m.get("type") == "input_audio_buffer.clear" for m in received)
        finally:
            await bridge.aclose()

    async def run_all() -> None:
        async with websockets.serve(handler, "127.0.0.1", port):
            await scenario()

    asyncio.run(run_all())


# ---------------------------------------------------------------------------
# 3b. Local-VAD manual voice turn: start/chunk/end -> commit + response.create
# ---------------------------------------------------------------------------
def test_qwen_realtime_local_vad_voice_turn_commits_and_responds():
    port = _free_port()
    received: list[dict[str, Any]] = []

    async def handler(ws: Any) -> None:
        await ws.send(json.dumps({"type": "session.created", "session": {"id": "sess-qwen-voice"}}))
        async for raw in ws:
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="replace")
            ev = json.loads(raw)
            received.append(ev)
            etype = ev.get("type")
            if etype == "session.update":
                await ws.send(json.dumps({"type": "session.updated", "session": ev.get("session")}))
            elif etype == "input_audio_buffer.commit":
                await ws.send(json.dumps({"type": "input_audio_buffer.committed"}))
                await ws.send(
                    json.dumps(
                        {
                            "type": "conversation.item.input_audio_transcription.completed",
                            "transcript": "你好 Qwen",
                        }
                    )
                )
            elif etype == "response.create":
                await ws.send(
                    json.dumps({"type": "response.text.delta", "delta": 'say "收到"\ndone "ok"\n'})
                )
                await ws.send(json.dumps({"type": "response.done"}))

    async def scenario() -> None:
        cfg = LLMConfig(
            dialect="qwen_realtime",
            base_url=f"ws://127.0.0.1:{port}/api-ws/v1/realtime",
            model="qwen3.5-omni-flash-realtime",
            api_key_value="sk-qwen-local",
        )
        events: list[tuple[str, dict[str, Any]]] = []
        actions: list[ActionCommand] = []
        task_history: list[tuple[Any, ...]] = []
        frame = ScreenFrame(jpeg_bytes=_make_jpeg(320, 200), width=320, height=200, seq=1)

        async def emit(event_type: str, **data: Any) -> None:
            events.append((event_type, data))

        async def noop(*_args: Any, **_kwargs: Any) -> None:
            return None

        async def execute_action(cmd: ActionCommand, _frame: ScreenFrame | None) -> ActionResult:
            actions.append(cmd)
            return ActionResult(command=cmd, ok=True)

        async def open_task(title: str) -> None:
            task_history.append(("open", title))

        async def close_task(outcome: str, reason: str) -> None:
            task_history.append(("close", outcome, reason))

        bridge = RealtimeSessionBridge(
            cfg_getter=lambda: cfg,
            coord_space_getter=lambda: "norm1000",
            max_steps_getter=lambda: 2,
            latest_frame_getter=lambda: frame,
            fresh_frame_capturer=lambda _seq: noop(),
            action_executor=execute_action,
            event_emitter=emit,
            label_setter=noop,
            on_task_open=open_task,
            on_task_close=close_task,
            pcm24_to_16k=lambda pcm: resample_pcm16(pcm, 24000, 16000),
        )
        bridge._qwen_vad = _ScriptedVad(["speech_start", "speech_chunk", "speech_end"])
        try:
            assert await bridge.ensure_connected() is True
            pcm24k = np.zeros(2400, dtype=np.int16).tobytes()

            await bridge.push_audio_24k(pcm24k)
            await _wait_until(lambda: any(e[0] == "live.activity" for e in events))
            await _wait_until(lambda: len([m for m in received if m.get("type") == "input_audio_buffer.append"]) == 1)
            assert not any(m.get("type") == "input_audio_buffer.commit" for m in received)

            await bridge.push_audio_24k(pcm24k)
            await _wait_until(lambda: len([m for m in received if m.get("type") == "input_audio_buffer.append"]) == 2)
            assert not any(m.get("type") == "input_audio_buffer.commit" for m in received)

            await bridge.push_audio_24k(pcm24k)
            await _wait_until(lambda: any(m.get("type") == "response.create" for m in received))
            await _wait_until(lambda: any(cmd.verb == "done" for cmd in actions), timeout=4.0)
            types = [m.get("type") for m in received]
            assert types.count("input_audio_buffer.append") == 2
            assert types.count("input_audio_buffer.commit") == 1
            assert types.count("response.create") == 1
            assert types.index("input_audio_buffer.commit") < types.index("response.create")
            assert ("open", "你好 Qwen") in task_history
            assert any(e[0] == "live.activity" and e[1].get("active") is False for e in events)
            assert [cmd.verb for cmd in actions] == ["say", "done"]
            assert actions[0].args.get("text") == "收到"
        finally:
            await bridge.aclose()

    async def run_all() -> None:
        async with websockets.serve(handler, "127.0.0.1", port):
            await scenario()

    asyncio.run(run_all())


# ---------------------------------------------------------------------------
# 4. Handshake failure (session.update -> error) emits error & unblocks waiters
# ---------------------------------------------------------------------------
def test_qwen_realtime_handshake_error_unblocks_without_image_downgrade():
    port = _free_port()
    received: list[dict[str, Any]] = []

    async def handler(ws: Any) -> None:
        await ws.send(json.dumps({"type": "session.created", "session": {"id": "sess-qwen-err"}}))
        async for raw in ws:
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="replace")
            ev = json.loads(raw)
            received.append(ev)
            if ev.get("type") == "session.update":
                await ws.send(
                    json.dumps(
                        {
                            "type": "error",
                            "error": {"message": "input_image is not a valid session field"},
                        }
                    )
                )

    async def scenario() -> None:
        cfg = LLMConfig(
            dialect="qwen_realtime",
            base_url=f"ws://127.0.0.1:{port}/api-ws/v1/realtime",
            model="qwen3.5-omni-flash-realtime",
            api_key_value="sk-qwen-local",
        )
        events: list[tuple[str, dict[str, Any]]] = []

        async def emit(event_type: str, **data: Any) -> None:
            events.append((event_type, data))

        async def noop(*_args: Any, **_kwargs: Any) -> None:
            return None

        async def execute_action(cmd: ActionCommand, frame: ScreenFrame | None) -> ActionResult:
            return ActionResult(command=cmd, ok=True)

        async def capture_fresh(_seq: int) -> ScreenFrame | None:
            return None

        bridge = RealtimeSessionBridge(
            cfg_getter=lambda: cfg,
            coord_space_getter=lambda: "norm1000",
            max_steps_getter=lambda: 2,
            latest_frame_getter=lambda: None,
            fresh_frame_capturer=capture_fresh,
            action_executor=execute_action,
            event_emitter=emit,
            label_setter=noop,
            on_task_open=noop,
            on_task_close=noop,
            pcm24_to_16k=lambda pcm: resample_pcm16(pcm, 24000, 16000),
        )
        try:
            started = time.monotonic()
            connected = await bridge.ensure_connected()
            elapsed = time.monotonic() - started
            assert connected is True
            assert elapsed < 1.2  # error unblocks well before the 1.5s session.updated grace
            await _wait_until(lambda: any(e[0] == "error" for e in events))
            err_events = [e for e in events if e[0] == "error"]
            assert err_events[0][1]["code"] == "realtime"
            assert "input_image is not a valid session field" in err_events[0][1]["message"]
            # Error must NOT trigger OpenAI input_image downgrade/resend for Qwen.
            assert not any(m.get("type") == "conversation.item.create" for m in received)
        finally:
            await bridge.aclose()

    async def run_all() -> None:
        async with websockets.serve(handler, "127.0.0.1", port):
            await scenario()

    asyncio.run(run_all())


# ---------------------------------------------------------------------------
# 5. WebSocket trace written into runs/<session>/ (mirrors moss_live)
# ---------------------------------------------------------------------------
def test_qwen_realtime_ws_trace_written_to_runs(tmp_path: Path):
    port = _free_port()
    received: list[dict[str, Any]] = []
    binary_marker = b'{"type": "trace.binary"}'
    binary_sent = {"done": False}

    async def handler(ws: Any) -> None:
        await ws.send(json.dumps({"type": "session.created", "session": {"id": "sess-qwen-trace"}}))
        async for raw in ws:
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="replace")
            ev = json.loads(raw)
            received.append(ev)
            etype = ev.get("type")
            if etype == "session.update":
                await ws.send(json.dumps({"type": "session.updated", "session": ev.get("session")}))
                if not binary_sent["done"]:
                    binary_sent["done"] = True
                    await ws.send(binary_marker)
            elif etype == "input_audio_buffer.commit":
                await ws.send(json.dumps({"type": "input_audio_buffer.committed"}))
            elif etype == "response.create":
                await ws.send(json.dumps({"type": "response.text.delta", "delta": 'say "trace ok"\n'}))
                await ws.send(json.dumps({"type": "response.done"}))

    async def scenario() -> None:
        cfg = LLMConfig(
            dialect="qwen_realtime",
            base_url=f"ws://127.0.0.1:{port}/api-ws/v1/realtime",
            model="qwen3.5-omni-flash-realtime",
            api_key_value="sk-qwen-trace-secret",
        )
        frame = ScreenFrame(jpeg_bytes=_make_jpeg(320, 200), width=320, height=200, seq=1)

        async def emit(_event_type: str, **_data: Any) -> None:
            return None

        async def noop(*_args: Any, **_kwargs: Any) -> None:
            return None

        async def execute_action(cmd: ActionCommand, _frame: ScreenFrame | None) -> ActionResult:
            return ActionResult(command=cmd, ok=True)

        async def capture_fresh(_seq: int) -> ScreenFrame | None:
            return None

        bridge = RealtimeSessionBridge(
            cfg_getter=lambda: cfg,
            coord_space_getter=lambda: "norm1000",
            max_steps_getter=lambda: 2,
            latest_frame_getter=lambda: frame,
            fresh_frame_capturer=capture_fresh,
            action_executor=execute_action,
            event_emitter=emit,
            label_setter=noop,
            on_task_open=noop,
            on_task_close=noop,
            pcm24_to_16k=lambda pcm: resample_pcm16(pcm, 24000, 16000),
            ws_log_dir=tmp_path,
        )
        try:
            assert await bridge.ensure_connected() is True
            bridge._qwen_vad = _FakeStartVad()

            pcm24k = np.zeros(2400, dtype=np.int16).tobytes()
            await bridge.push_audio_24k(pcm24k)
            await bridge.push_frame(frame, 0.5)
            await _wait_until(
                lambda: any(m.get("type") == "input_image_buffer.append" for m in received)
            )

            assert await bridge.submit_text("Check trace") is True
            trace_path = tmp_path / "qwen_ws.jsonl"
            await _wait_until(
                lambda: trace_path.exists() and "response.done" in trace_path.read_text(encoding="utf-8")
            )
            await bridge.cancel_current("test_done")
        finally:
            await bridge.aclose()

        trace_text = trace_path.read_text(encoding="utf-8")
        assert "sk-qwen-trace-secret" not in trace_text
        records = [json.loads(line) for line in trace_text.splitlines() if line.strip()]

        out_json = [r for r in records if r.get("dir") == "out" and r.get("kind") == "json"]
        in_json = [r for r in records if r.get("dir") == "in" and r.get("kind") == "json"]
        out_actions = [r.get("action") for r in out_json]
        in_actions = [r.get("action") for r in in_json]
        assert out_actions[0] == "session.update"
        assert "input_audio_buffer.append" in out_actions
        assert "input_image_buffer.append" in out_actions
        assert "input_audio_buffer.commit" in out_actions
        commit_out_idx = next(
            i for i, r in enumerate(records)
            if r.get("dir") == "out" and r.get("action") == "input_audio_buffer.commit"
        )
        item_out_idx = next(
            i for i, r in enumerate(records)
            if r.get("dir") == "out" and r.get("action") == "conversation.item.create"
        )
        assert commit_out_idx < item_out_idx
        assert any(
            records[j].get("dir") == "in" and records[j].get("action") == "input_audio_buffer.committed"
            for j in range(commit_out_idx, item_out_idx)
        )
        assert "conversation.item.create" in out_actions
        assert "response.create" in out_actions
        assert "response.cancel" in out_actions
        assert "input_audio_buffer.clear" in out_actions
        assert "session.created" in in_actions
        assert "session.updated" in in_actions
        assert "response.text.delta" in in_actions
        assert "response.done" in in_actions
        assert any(r.get("dir") == "sys" and r.get("kind") == "open" for r in records)
        assert any(r.get("dir") == "sys" and r.get("kind") == "close" for r in records)

        session_update = next(r for r in out_json if r.get("action") == "session.update")
        assert session_update["payload"]["type"] == "session.update"
        assert session_update["payload"]["session"]["input_audio_format"] == "pcm"
        assert session_update["bytes"] > 0

        in_bin = [r for r in records if r.get("dir") == "in" and r.get("kind") == "binary"]
        assert in_bin and in_bin[0]["bytes"] == len(binary_marker)
        assert in_bin[0]["stream"] == "qwen_ws_downlink.pcm"
        assert in_bin[0]["offset"] == 0
        assert (tmp_path / "qwen_ws_downlink.pcm").read_bytes() == binary_marker

    async def run_all() -> None:
        async with websockets.serve(handler, "127.0.0.1", port):
            await scenario()

    asyncio.run(run_all())
