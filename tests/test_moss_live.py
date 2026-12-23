"""Offline tests for MOSS Live 1.1 (`moss_live`) provider + bridge."""
from __future__ import annotations

import asyncio
import base64
import io
import json
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from skydive_agent.api.skydive_session import resample_pcm16
from skydive_agent.config import LLMConfig
from skydive_agent.llm.moss_live import MossLiveBridge, build_moss_realtime_endpoint
from skydive_agent.llm.realtime_bridge import build_realtime_endpoint, resolve_realtime_provider
from skydive_agent.types import ActionCommand, ActionResult, ScreenFrame


def _make_jpeg(w: int = 800, h: int = 500, color: tuple[int, int, int] = (24, 36, 52)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG", quality=60)
    return buf.getvalue()


async def _wait_until(predicate: Any, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return False


class _MockMossServer:
    """Strict MOSS Live 1.1 mock server: validates handshake order/fields and protocol hygiene."""

    _ALLOWED_ACTIONS = {
        "attach_session",
        "session.update",
        "media.configure",
        "mic_state",
        "conversation.item.create",
        "response.create",
        "response.cancel",
        "session.close",
    }

    def __init__(self) -> None:
        self.received: list[Any] = []
        self.wire_order: list[str] = []
        self.binary_frames: list[bytes] = []
        self.errors: list[str] = []
        self.response_cancel_count = 0
        self.connection_count = 0
        self.handshake_done = asyncio.Event()
        self._out: asyncio.Queue[Any] = asyncio.Queue()
        self._server: Any = None
        self._sender_tasks: list[asyncio.Task[Any]] = []
        self._stage = 0
        self.port = 0

    async def start(self) -> None:
        import websockets

        self._server = await websockets.serve(self._handler, "127.0.0.1", 0)
        self.port = int(self._server.sockets[0].getsockname()[1])

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
        for task in self._sender_tasks:
            if not task.done():
                task.cancel()
        if self._sender_tasks:
            await asyncio.gather(*self._sender_tasks, return_exceptions=True)
        self._sender_tasks.clear()

    async def send(self, ev: dict[str, Any]) -> None:
        await self._out.put(ev)

    def dict_messages(self, action: str | None = None) -> list[dict[str, Any]]:
        return [
            m
            for m in self.received
            if isinstance(m, dict) and (action is None or m.get("action") == action)
        ]

    async def _send_now(self, ws: Any, ev: dict[str, Any]) -> None:
        await ws.send(json.dumps(ev, ensure_ascii=False))

    async def _sender(self, ws: Any) -> None:
        while True:
            item = await self._out.get()
            if item is None:
                return
            try:
                if isinstance(item, (bytes, bytearray)):
                    await ws.send(bytes(item))
                else:
                    await ws.send(json.dumps(item, ensure_ascii=False))
            except Exception:
                return

    async def _handler(self, ws: Any) -> None:
        self.connection_count += 1
        self._stage = 0
        sender = asyncio.create_task(self._sender(ws))
        self._sender_tasks.append(sender)
        try:
            async for raw in ws:
                if isinstance(raw, (bytes, bytearray)):
                    data = bytes(raw)
                    self.binary_frames.append(data)
                    self.received.append(data)
                    self.wire_order.append("binary")
                    continue
                try:
                    ev = json.loads(raw)
                except Exception:
                    self.errors.append(f"non-json client text frame: {raw!r}")
                    continue
                if not isinstance(ev, dict):
                    self.errors.append(f"non-object client message: {ev!r}")
                    continue
                self.received.append(ev)
                action = ev.get("action")
                self.wire_order.append(str(action))
                self._validate(ev)
                if action == "attach_session":
                    await self._send_now(
                        ws,
                        {
                            "action": "session_attached",
                            "data": {"session_id": "moss-sess-1", "max_connection_seconds": 900},
                        },
                    )
                elif action == "session.update":
                    await self._send_now(ws, {"action": "session.updated", "data": {}})
                elif action == "media.configure":
                    await self._send_now(ws, {"action": "media.configured", "data": {}})
                elif action == "mic_state":
                    self.handshake_done.set()
                elif action == "response.cancel":
                    self.response_cancel_count += 1
                elif action == "conversation.item.create":
                    item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
                    created_item: dict[str, Any] = {
                        "id": item.get("call_id") or "item_test",
                        "type": item.get("type"),
                    }
                    if item.get("type") == "function_call_output":
                        created_item["call_id"] = item.get("call_id")
                    await self.send(
                        {
                            "action": "conversation.item.created",
                            "data": {
                                "type": "conversation.item.created",
                                "item": created_item,
                            },
                        }
                    )
        finally:
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)

    def _validate(self, ev: dict[str, Any]) -> None:
        action = ev.get("action")
        if action not in self._ALLOWED_ACTIONS:
            self.errors.append(f"unexpected action {action!r}")
            return
        if action == "attach_session":
            if self._stage != 0:
                self.errors.append(f"attach_session out of order at stage {self._stage}")
            if set(ev.keys()) != {"action", "session_id"} or ev.get("session_id") is not None:
                self.errors.append(f"bad attach_session payload: {ev!r}")
            self._stage = 1
        elif action == "session.update":
            if self._stage != 1:
                self.errors.append(f"session.update out of order at stage {self._stage}")
            if set(ev.keys()) != {"action", "session"}:
                self.errors.append(f"session.update unknown top-level fields: {ev!r}")
            session = ev.get("session")
            if not isinstance(session, dict) or set(session.keys()) != {"persona", "instructions", "tools"}:
                self.errors.append(f"session.update unknown session fields: {session!r}")
            else:
                persona = session.get("persona")
                if not isinstance(persona, dict) or set(persona.keys()) != {"name", "prompt"}:
                    self.errors.append(f"session.update unknown persona fields: {persona!r}")
                else:
                    if persona.get("name") != "MiniSkydive":
                        self.errors.append(f"bad persona name: {persona.get('name')!r}")
                    prompt = persona.get("prompt")
                    if not isinstance(prompt, str) or not (0 < len(prompt) <= 8000):
                        self.errors.append(f"bad persona prompt length: {len(prompt) if isinstance(prompt, str) else prompt!r}")
                instructions = session.get("instructions")
                if not isinstance(instructions, str) or not (0 < len(instructions) <= 16000):
                    self.errors.append(
                        f"bad instructions length: {len(instructions) if isinstance(instructions, str) else instructions!r}"
                    )
                tools = session.get("tools")
                if not isinstance(tools, list) or len(tools) != 1:
                    self.errors.append(f"bad tools list: {tools!r}")
                else:
                    tool = tools[0]
                    if not isinstance(tool, dict) or set(tool.keys()) != {"type", "name", "description", "parameters"}:
                        self.errors.append(f"bad tool definition: {tool!r}")
                    else:
                        if tool.get("type") != "function" or tool.get("name") != "skydive_action":
                            self.errors.append(f"bad tool type/name: {tool!r}")
                        if not isinstance(tool.get("description"), str) or not tool["description"].strip():
                            self.errors.append(f"bad tool description: {tool!r}")
                        params = tool.get("parameters")
                        if (
                            not isinstance(params, dict)
                            or not isinstance(params.get("properties"), dict)
                            or "lines" not in params["properties"]
                            or params.get("required") != ["lines"]
                        ):
                            self.errors.append(f"bad tool parameters: {params!r}")
            self._stage = 2
        elif action == "media.configure":
            if self._stage != 2:
                self.errors.append(f"media.configure out of order at stage {self._stage}")
            if (
                set(ev.keys()) != {"action", "profile", "playback"}
                or ev.get("profile") != "standard"
                or ev.get("playback") != "server"
            ):
                self.errors.append(f"bad media.configure payload: {ev!r}")
            self._stage = 3
        elif action == "mic_state":
            if self._stage != 3:
                self.errors.append(f"mic_state out of order at stage {self._stage}")
            if set(ev.keys()) != {"action", "enabled"} or ev.get("enabled") is not True:
                self.errors.append(f"bad mic_state payload: {ev!r}")
            self._stage = 4
        elif action == "conversation.item.create":
            self._validate_item(ev)
        elif action == "response.create":
            self._validate_response_create(ev)
        elif action == "response.cancel":
            if set(ev.keys()) not in ({"action"}, {"action", "event_id"}, {"action", "run_id"}):
                self.errors.append(f"bad response.cancel fields: {ev!r}")
            elif "event_id" in ev and (
                not isinstance(ev.get("event_id"), str) or not ev["event_id"].strip()
            ):
                self.errors.append(f"bad response.cancel event_id: {ev!r}")
            elif "run_id" in ev and (
                not isinstance(ev.get("run_id"), str) or not ev["run_id"].strip()
            ):
                self.errors.append(f"bad response.cancel run_id: {ev!r}")
        elif action == "session.close":
            if set(ev.keys()) != {"action"}:
                self.errors.append(f"{action} must not carry extra fields: {ev!r}")

    def _validate_item(self, ev: dict[str, Any]) -> None:
        if set(ev.keys()) != {"action", "item"}:
            self.errors.append(f"conversation.item.create unknown fields: {ev!r}")
            return
        item = ev.get("item")
        if not isinstance(item, dict):
            self.errors.append(f"bad item fields: {item!r}")
            return
        if item.get("type") == "function_call_output":
            if set(item.keys()) != {"type", "call_id", "output"}:
                self.errors.append(f"bad function_call_output fields: {item!r}")
                return
            if not isinstance(item.get("call_id"), str) or not item["call_id"].strip():
                self.errors.append(f"bad function_call_output call_id: {item!r}")
            if not isinstance(item.get("output"), str) or not item["output"].strip():
                self.errors.append(f"bad function_call_output output: {item!r}")
            return
        if set(item.keys()) != {"type", "role", "content"}:
            self.errors.append(f"bad item fields: {item!r}")
            return
        if item.get("type") != "message" or item.get("role") != "user":
            self.errors.append(f"bad item type/role: {item!r}")
        content = item.get("content")
        if not isinstance(content, list) or not content:
            self.errors.append(f"bad item content: {content!r}")
            return
        image_count = 0
        for part in content:
            if not isinstance(part, dict):
                self.errors.append(f"non-object content part: {part!r}")
                continue
            ptype = part.get("type")
            if ptype == "input_image":
                image_count += 1
                if set(part.keys()) != {"type", "image_url"}:
                    self.errors.append(f"bad input_image fields: {part!r}")
                    continue
                url = part.get("image_url")
                if not isinstance(url, str) or not url.startswith(("data:image/jpeg;base64,", "data:image/png;base64,", "data:image/gif;base64,")):
                    self.errors.append(f"bad image_url data URL: {str(url)[:60]!r}")
                    continue
                try:
                    decoded = base64.b64decode(url.split(",", 1)[1], validate=True)
                except Exception as exc:
                    self.errors.append(f"invalid base64 image: {exc}")
                    continue
                if len(decoded) > 8 * 1024 * 1024:
                    self.errors.append("decoded image exceeds 8 MiB")
            elif ptype == "input_text":
                if set(part.keys()) != {"type", "text"} or not isinstance(part.get("text"), str) or not part["text"].strip():
                    self.errors.append(f"bad input_text part: {part!r}")
            else:
                self.errors.append(f"unknown content part type: {ptype!r}")
        if image_count > 4:
            self.errors.append(f"too many images in one item: {image_count}")

    def _validate_response_create(self, ev: dict[str, Any]) -> None:
        if set(ev.keys()) not in ({"action", "response"}, {"action", "response", "event_id"}):
            self.errors.append(f"response.create unknown top-level fields: {ev!r}")
            return
        if "event_id" in ev and (
            not isinstance(ev.get("event_id"), str) or not ev["event_id"].strip()
        ):
            self.errors.append(f"response.create bad event_id: {ev!r}")
        response = ev.get("response")
        if not isinstance(response, dict):
            self.errors.append(f"response.create missing response object: {ev!r}")
            return
        if "instructions" in response:
            if set(response.keys()) not in ({"instructions"}, {"instructions", "interrupt"}):
                self.errors.append(f"response.create(instructions) unknown fields: {response!r}")
            instructions = response.get("instructions")
            if not isinstance(instructions, str) or not (1 <= len(instructions) <= 4000):
                self.errors.append(
                    f"bad response.instructions length: {len(instructions) if isinstance(instructions, str) else instructions!r}"
                )
            if "interrupt" in response and not isinstance(response.get("interrupt"), bool):
                self.errors.append(f"bad response.interrupt: {response!r}")
        elif "call_ids" in response:
            if set(response.keys()) != {"call_ids"}:
                self.errors.append(f"response.create(call_ids) unknown fields: {response!r}")
            call_ids = response.get("call_ids")
            if not isinstance(call_ids, list) or not call_ids or not all(isinstance(c, str) and c for c in call_ids):
                self.errors.append(f"bad response.call_ids: {call_ids!r}")
        else:
            self.errors.append(
                f"response.create must carry only response.instructions or response.call_ids: {response!r}"
            )
        if "modalities" in json.dumps(ev):
            self.errors.append("response.create must not send modalities")


def _make_bridge(
    cfg: LLMConfig,
    *,
    frame: ScreenFrame,
    fresh_frame: ScreenFrame | None,
    max_steps: int = 5,
    ws_log_dir: Path | None = None,
) -> tuple[MossLiveBridge, dict[str, Any]]:
    rec: dict[str, Any] = {
        "events": [],
        "labels": [],
        "opens": [],
        "closes": [],
        "executed": [],
        "fresh_calls": [],
        "holder": {"frame": frame},
    }

    async def _emit(kind: str, **data: Any) -> None:
        rec["events"].append((kind, data))

    async def _set_label(label: str, detail: str | None = None) -> None:
        rec["labels"].append((label, detail))

    async def _open_task(title: str) -> None:
        rec["opens"].append(title)

    async def _close_task(outcome: str, reason: str) -> None:
        rec["closes"].append((outcome, reason))

    async def _execute(cmd: ActionCommand, f: ScreenFrame | None) -> ActionResult:
        rec["executed"].append((cmd, f))
        return ActionResult(command=cmd, ok=True, elapsed_ms=1.0)

    async def _fresh(seq: int) -> ScreenFrame | None:
        rec["fresh_calls"].append(seq)
        return fresh_frame

    bridge = MossLiveBridge(
        cfg_getter=lambda: cfg,
        coord_space_getter=lambda: "pixel",
        max_steps_getter=lambda: max_steps,
        latest_frame_getter=lambda: rec["holder"]["frame"],
        fresh_frame_capturer=_fresh,
        action_executor=_execute,
        event_emitter=_emit,
        label_setter=_set_label,
        on_task_open=_open_task,
        on_task_close=_close_task,
        pcm24_to_16k=lambda pcm: resample_pcm16(pcm, 24000, 16000),
        ws_log_dir=ws_log_dir,
    )
    return bridge, rec


# ---------------------------------------------------------------------------
# 1. Provider detection & endpoint normalization
# ---------------------------------------------------------------------------
def test_moss_live_provider_and_endpoint_normalization():
    assert resolve_realtime_provider(LLMConfig(dialect="deepseek", model="moss-live-1.1")) == "moss_live"
    assert resolve_realtime_provider(LLMConfig(dialect="moss_live", model="anything")) == "moss_live"
    assert resolve_realtime_provider(LLMConfig(dialect="deepseek", base_url="https://api.mosi.cn/v1", model="custom")) == "moss_live"

    url, headers = build_moss_realtime_endpoint(
        LLMConfig(dialect="moss_live", base_url="", model="", api_key_value="sk-moss")
    )
    assert url == "wss://api.mosi.cn/v1/realtime?model=moss-live-1.1"
    assert headers == {"Authorization": "Bearer sk-moss"}
    assert "OpenAI-Beta" not in headers

    url2, headers2 = build_realtime_endpoint(
        LLMConfig(dialect="moss_live", base_url="https://api.mosi.cn", model="moss-live-1.1", api_key_value="sk-2"),
        "moss_live",
    )
    assert url2 == "wss://api.mosi.cn/v1/realtime?model=moss-live-1.1"
    assert headers2 == {"Authorization": "Bearer sk-2"}

    for base in (
        "https://api.mosi.cn/v1",
        "https://api.mosi.cn/v1/realtime",
        "wss://api.mosi.cn/v1/realtime",
        "wss://api.mosi.cn",
    ):
        u, h = build_moss_realtime_endpoint(
            LLMConfig(dialect="moss_live", base_url=base, model="moss-live-1.1", api_key_value="")
        )
        assert u == "wss://api.mosi.cn/v1/realtime?model=moss-live-1.1", base
        assert h == {}

    # Extra base_url query params are dropped; only `model` remains.
    u, h = build_moss_realtime_endpoint(
        LLMConfig(
            dialect="moss_live",
            base_url="https://api.mosi.cn/v1/realtime?foo=bar&model=old",
            model="moss-live-1.1",
            api_key_value="",
        )
    )
    assert u == "wss://api.mosi.cn/v1/realtime?model=moss-live-1.1"
    assert h == {}

    # Custom / workspace host and path are preserved.
    u, h = build_moss_realtime_endpoint(
        LLMConfig(
            dialect="moss_live",
            base_url="wss://workspace.example.com/ws/moss/v1/realtime?x=1",
            model="moss-live-1.1",
            api_key_value="sk-w",
        )
    )
    assert u == "wss://workspace.example.com/ws/moss/v1/realtime?model=moss-live-1.1"
    assert h == {"Authorization": "Bearer sk-w"}


# ---------------------------------------------------------------------------
# 2. Strict handshake, binary audio uplink, submit_text, multi-step GUI loop
# ---------------------------------------------------------------------------
def test_moss_live_bridge_handshake_audio_and_multistep_gui():
    asyncio.run(_run_handshake_and_multistep_gui())


async def _run_handshake_and_multistep_gui() -> None:
    server = _MockMossServer()
    await server.start()
    try:
        frame1 = ScreenFrame(jpeg_bytes=_make_jpeg(800, 500, (24, 36, 52)), width=800, height=500, seq=1)
        frame2 = ScreenFrame(jpeg_bytes=_make_jpeg(800, 500, (80, 120, 160)), width=800, height=500, seq=2)
        cfg = LLMConfig(
            dialect="moss_live",
            base_url=f"ws://127.0.0.1:{server.port}/v1/realtime",
            model="moss-live-1.1",
            api_key_value="sk-local-moss",
        )
        bridge, rec = _make_bridge(cfg, frame=frame1, fresh_frame=frame2, max_steps=5)
        assert bridge.provider == "moss_live"
        assert bridge.active_provider() == "moss_live"

        assert await bridge.ensure_connected() is True
        await asyncio.wait_for(server.handshake_done.wait(), timeout=3.0)
        assert server.errors == []

        assert server.wire_order[:4] == ["attach_session", "session.update", "media.configure", "mic_state"]
        reqs = server.dict_messages()
        assert reqs[0] == {"action": "attach_session", "session_id": None}
        session_update = reqs[1]
        assert set(session_update.keys()) == {"action", "session"}
        assert set(session_update["session"].keys()) == {"persona", "instructions", "tools"}
        assert set(session_update["session"]["persona"].keys()) == {"name", "prompt"}
        assert session_update["session"]["persona"]["name"] == "MiniSkydive"
        assert 0 < len(session_update["session"]["instructions"]) <= 16000
        tools = session_update["session"]["tools"]
        assert len(tools) == 1 and tools[0]["type"] == "function"
        assert tools[0]["name"] == "skydive_action"
        assert reqs[2] == {"action": "media.configure", "profile": "standard", "playback": "server"}
        assert reqs[3] == {"action": "mic_state", "enabled": True}

        # 24k -> 16k raw binary PCM16 uplink (2400 samples -> ~1600 samples = ~3200 bytes).
        pcm24 = (np.sin(np.linspace(0.0, 20.0, 2400)) * 8000).astype(np.int16).tobytes()
        await bridge.push_audio_24k(pcm24)
        assert await _wait_until(lambda: len(server.binary_frames) == 1)
        expected16 = resample_pcm16(pcm24, 24000, 16000)
        assert server.binary_frames[0] == expected16
        assert len(server.binary_frames[0]) % 2 == 0
        assert abs(len(server.binary_frames[0]) - 3200) <= 4
        assert server.wire_order.index("binary") > server.wire_order.index("mic_state")

        # No continuous video frames are sent for pushed screen frames.
        before = len(server.received)
        await bridge.push_frame(frame1, 0.9)
        await asyncio.sleep(0.05)
        assert len(server.received) == before

        # submit_text: conversation.item.create(image + text) then response.create(instructions).
        assert await bridge.submit_text("Click the center button") is True
        assert await _wait_until(
            lambda: len(server.dict_messages("conversation.item.create")) == 1
            and len(server.dict_messages("response.create")) == 1
        )
        assert server.response_cancel_count == 0  # no active response yet -> no stale response.cancel
        item1 = server.dict_messages("conversation.item.create")[0]
        content1 = item1["item"]["content"]
        assert [p["type"] for p in content1] == ["input_image", "input_text"]
        assert content1[0]["image_url"] == frame1.data_url()
        assert content1[1]["text"] == "User request: Click the center button"
        rc1 = server.dict_messages("response.create")[0]
        assert set(rc1.keys()) == {"action", "response", "event_id"}
        assert isinstance(rc1["event_id"], str) and rc1["event_id"].strip()
        assert set(rc1["response"].keys()) == {"instructions", "interrupt"}
        assert rc1["response"]["interrupt"] is True
        assert 1 <= len(rc1["response"]["instructions"]) <= 4000
        assert "modalities" not in json.dumps(rc1)

        # Run 1: partial snapshot -> full snapshot -> done -> response.done (must NOT finish turn).
        await server.send(
            {"action": "output.transcript.updated", "data": {"run_id": "run-1", "text": "click 500"}}
        )
        assert await _wait_until(lambda: bridge.last_ttft_ms is not None)
        assert bridge.last_ttft_ms is not None and bridge.last_ttft_ms >= 0.0
        await server.send(
            {
                "action": "output.transcript.updated",
                "data": {"run_id": "run-1", "text": 'click 500 500 left\nsay "step one"\n'},
            }
        )
        await server.send(
            {
                "action": "output.transcript.done",
                "data": {"run_id": "run-1", "text": 'click 500 500 left\nsay "step one"\n'},
            }
        )
        await server.send({"action": "response.done", "data": {"run_id": "run-1"}})
        assert await _wait_until(lambda: len(rec["executed"]) == 2)
        await asyncio.sleep(0.1)
        assert len(rec["executed"]) == 2
        assert rec["fresh_calls"] == []
        assert rec["closes"] == []
        assert rec["opens"] == ["Click the center button"]
        assert [c.verb for c, _ in rec["executed"]] == ["click", "say"]
        click_cmd = rec["executed"][0][0]
        assert click_cmd.args["x"] == 400 and click_cmd.args["y"] == 250
        assert rec["executed"][1][0].args["text"] == "step one"

        # response.ended triggers closed-loop continuation with fresh frame + second item/response.create.
        await server.send({"action": "response.ended", "data": {"run_id": "run-1", "status": "completed"}})
        assert await _wait_until(
            lambda: len(rec["fresh_calls"]) == 1
            and len(server.dict_messages("conversation.item.create")) == 2
            and len(server.dict_messages("response.create")) == 2
        )
        item2 = server.dict_messages("conversation.item.create")[1]
        content2 = item2["item"]["content"]
        assert [p["type"] for p in content2] == ["input_image", "input_text"]
        assert content2[0]["image_url"] == frame2.data_url()
        assert "[Step 1/5 executed." in content2[1]["text"]
        assert 'done "completed"' in content2[1]["text"]
        rc2 = server.dict_messages("response.create")[1]
        assert set(rc2.keys()) == {"action", "response", "event_id"}
        assert set(rc2["response"].keys()) == {"instructions", "interrupt"}
        assert rc2["response"]["interrupt"] is True
        assert rc2["event_id"] != rc1["event_id"]
        assert "modalities" not in json.dumps(rc2)
        assert ("Working", "Planning") in rec["labels"]
        assert ("Working", "Action") in rec["labels"]

        # Run 2: terminal `done` finishes the task.
        await server.send(
            {
                "action": "output.transcript.updated",
                "data": {"run_id": "run-2", "text": 'say "all done"\ndone "clicked"\n'},
            }
        )
        await server.send(
            {
                "action": "output.transcript.done",
                "data": {"run_id": "run-2", "text": 'say "all done"\ndone "clicked"\n'},
            }
        )
        await server.send({"action": "response.ended", "data": {"run_id": "run-2", "status": "completed"}})
        assert await _wait_until(lambda: len(rec["closes"]) == 1 and len(rec["executed"]) == 4)
        assert rec["closes"] == [("completed", "completed")]
        assert rec["labels"][-1] == ("Listening", None)
        assert [c.verb for c, _ in rec["executed"]] == ["click", "say", "say", "done"]
        assert rec["executed"][2][0].args["text"] == "all done"
        assert rec["opens"] == ["Click the center button"]
        assert [e for e in rec["events"] if e[0] == "error"] == []
        assert server.errors == []

        # cancel_current only sends response.cancel when a reply is actually active.
        await bridge.cancel_current("user_stop")
        await asyncio.sleep(0.05)
        assert server.response_cancel_count == 0
        assert await bridge.submit_text("cancel me")
        assert await _wait_until(lambda: len(server.dict_messages("response.create")) == 3)
        await bridge.cancel_current("user_stop")
        assert await _wait_until(lambda: server.response_cancel_count == 1)

        await bridge.aclose()
        assert await _wait_until(lambda: len(server.dict_messages("session.close")) == 1)
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# 3. Voice transcripts, barge-in, interrupted finalization, error handling
# ---------------------------------------------------------------------------
def test_moss_live_voice_transcript_barge_in_and_interrupt():
    asyncio.run(_run_voice_barge_in_and_interrupt())


async def _run_voice_barge_in_and_interrupt() -> None:
    server = _MockMossServer()
    await server.start()
    try:
        frame1 = ScreenFrame(jpeg_bytes=_make_jpeg(800, 500, (24, 36, 52)), width=800, height=500, seq=1)
        cfg = LLMConfig(
            dialect="moss_live",
            base_url=f"ws://127.0.0.1:{server.port}/v1/realtime",
            model="moss-live-1.1",
            api_key_value="sk-local-moss",
        )
        bridge, rec = _make_bridge(cfg, frame=frame1, fresh_frame=None, max_steps=5)
        assert await bridge.ensure_connected() is True
        await asyncio.wait_for(server.handshake_done.wait(), timeout=3.0)
        assert server.errors == []

        # Speech start attaches latest screen frame item (once per utterance).
        await server.send({"action": "input.speech.started", "data": {}})
        assert await _wait_until(
            lambda: len(server.dict_messages("conversation.item.create")) == 1
            and any(k == "live.activity" and d.get("active") is True for k, d in rec["events"])
        )
        item = server.dict_messages("conversation.item.create")[0]
        content = item["item"]["content"]
        assert [p["type"] for p in content] == ["input_image", "input_text"]
        assert content[0]["image_url"] == frame1.data_url()
        assert "[Live screen frame" in content[1]["text"]

        # Duplicate speech.started for the same utterance does not re-send screenshot item.
        await server.send({"action": "input.speech.started", "data": {}})
        await asyncio.sleep(0.05)
        assert len(server.dict_messages("conversation.item.create")) == 1

        await server.send({"action": "input.speech.stopped", "data": {}})
        assert await _wait_until(
            lambda: any(k == "live.activity" and d.get("active") is False for k, d in rec["events"])
        )
        assert bridge._turn_t0 > 0

        await server.send({"action": "input.transcript.updated", "data": {"text": "打开"}})
        assert await _wait_until(
            lambda: any(
                k == "live.transcript" and d.get("text") == "打开" and d.get("final") is False
                for k, d in rec["events"]
            )
        )
        await server.send({"action": "input.transcript.done", "data": {"text": "打开计算器"}})
        assert await _wait_until(
            lambda: any(
                k == "live.transcript" and d.get("text") == "打开计算器" and d.get("final") is True
                for k, d in rec["events"]
            )
            and rec["opens"] == ["打开计算器"]
        )
        assert bridge._active_turn_opened_task is True

        # Active voice response begins; then user barges in.
        await server.send(
            {"action": "output.transcript.updated", "data": {"run_id": "run-voice-1", "text": "click 100 200 left\n"}}
        )
        assert await _wait_until(lambda: len(rec["executed"]) == 1)
        assert rec["executed"][0][0].verb == "click"
        assert rec["executed"][0][0].args["x"] == 80 and rec["executed"][0][0].args["y"] == 100

        await server.send({"action": "input.speech.started", "data": {}})
        assert await _wait_until(
            lambda: rec["closes"] == [("cancelled", "barge_in")]
            and len(server.dict_messages("conversation.item.create")) == 2
        )
        # Barge-in must NOT send response.cancel; MOSS handles natural interruption server-side.
        assert server.response_cancel_count == 0
        assert bridge._turn_cancelled is False
        assert bridge._exec_queue.empty()
        assert rec["labels"][-1] == ("Listening", None)
        assert any(k == "live.activity" and d.get("active") is True for k, d in rec["events"])

        # Late interrupted event for the barged-in run is ignored without double sentinel/close.
        await server.send(
            {"action": "response.interrupted", "data": {"run_id": "run-voice-1", "text": "click 100"}}
        )
        await asyncio.sleep(0.1)
        assert rec["closes"] == [("cancelled", "barge_in")]
        assert rec["fresh_calls"] == []
        assert bridge._step_count == 0
        assert bridge._turn_cancelled is False

        # New utterance opens a task, then an active response is interrupted server-side.
        await server.send({"action": "input.speech.stopped", "data": {}})
        await server.send({"action": "input.transcript.done", "data": {"text": "新的请求"}})
        assert await _wait_until(lambda: rec["opens"] == ["打开计算器", "新的请求"])
        await server.send(
            {"action": "output.transcript.updated", "data": {"run_id": "run-voice-2", "text": 'say "hello"\n'}}
        )
        assert await _wait_until(lambda: len(rec["executed"]) == 2)
        await server.send(
            {"action": "response.interrupted", "data": {"run_id": "run-voice-2", "text": 'say "hel'}}
        )
        assert await _wait_until(lambda: len(rec["closes"]) == 2)
        assert rec["closes"] == [("cancelled", "barge_in"), ("cancelled", "interrupted")]
        assert len(rec["executed"]) == 2
        assert rec["fresh_calls"] == []
        assert bridge._step_count == 0
        assert server.response_cancel_count == 0

        # Late response.ended for the interrupted run is deduped.
        await server.send({"action": "response.ended", "data": {"run_id": "run-voice-2", "status": "aborted"}})
        await asyncio.sleep(0.05)
        assert rec["closes"] == [("cancelled", "barge_in"), ("cancelled", "interrupted")]
        assert rec["fresh_calls"] == []
        assert [e for e in rec["events"] if e[0] == "error"] == []

        # `response.done` and unknown events are ignored gracefully.
        await server.send({"action": "response.done", "data": {"run_id": "run-voice-2"}})
        await server.send({"action": "future.unknown.event", "data": {"x": 1}})
        # Stale cancel race (`unknown_response`) is logged but must not raise a UI error bubble.
        await server.send(
            {
                "action": "error",
                "data": {"type": "error", "error": {"code": "unknown_response", "message": "request could not be accepted"}},
            }
        )
        await asyncio.sleep(0.05)
        assert [e for e in rec["events"] if e[0] == "error"] == []
        assert bridge._ws is not None

        # `error` event emits code=realtime without crashing.
        await server.send(
            {"action": "error", "data": {"error": {"code": "bad_request", "message": "boom test"}}}
        )
        assert await _wait_until(
            lambda: any(
                k == "error" and d.get("code") == "realtime" and "boom test" in str(d.get("message"))
                for k, d in rec["events"]
            )
        )
        assert server.errors == []

        await bridge.aclose()
        assert await _wait_until(lambda: len(server.dict_messages("session.close")) == 1)
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# 4. MOSS tool calls (skydive_action) + input.completed no_response forcing
# ---------------------------------------------------------------------------
def test_moss_live_tool_call_and_no_response_force():
    asyncio.run(_run_tool_call_and_no_response_force())


async def _run_tool_call_and_no_response_force() -> None:
    server = _MockMossServer()
    await server.start()
    try:
        frame1 = ScreenFrame(jpeg_bytes=_make_jpeg(800, 500, (24, 36, 52)), width=800, height=500, seq=1)
        frame2 = ScreenFrame(jpeg_bytes=_make_jpeg(800, 500, (80, 120, 160)), width=800, height=500, seq=2)
        cfg = LLMConfig(
            dialect="moss_live",
            base_url=f"ws://127.0.0.1:{server.port}/v1/realtime",
            model="moss-live-1.1",
            api_key_value="sk-local-moss",
        )
        bridge, rec = _make_bridge(cfg, frame=frame1, fresh_frame=frame2, max_steps=5)
        assert await bridge.ensure_connected() is True
        await asyncio.wait_for(server.handshake_done.wait(), timeout=3.0)
        assert server.errors == []

        # Voice transcript arrives, but MOSS decides not to answer -> bridge must force response.create.
        await server.send({"action": "input.speech.started", "data": {}})
        await server.send({"action": "input.speech.stopped", "data": {}})
        await server.send({"action": "input.transcript.done", "data": {"text": "打开计算器"}})
        await server.send({"action": "input.completed", "data": {"outcome": "no_response"}})
        assert await _wait_until(lambda: len(server.dict_messages("response.create")) == 1)
        forced = server.dict_messages("response.create")[0]
        assert set(forced["response"].keys()) == {"instructions", "interrupt"}
        assert forced["response"]["interrupt"] is True
        assert "skydive_action" in forced["response"]["instructions"]
        assert bridge._response_active is True

        # MOSS calls the skydive_action tool with executable action lines.
        await server.send(
            {"action": "response.created", "data": {"kind": "speech", "run_id": "run-tool-1", "turn_id": "1"}}
        )
        await server.send(
            {
                "action": "response.function_call_arguments.done",
                "data": {
                    "name": "skydive_action",
                    "call_id": "call_1",
                    "response_id": "run-tool-1",
                    "arguments": json.dumps({"lines": "click 500 500 left\n"}, ensure_ascii=False),
                },
            }
        )
        assert await _wait_until(lambda: len(rec["executed"]) == 1)
        assert rec["executed"][0][0].verb == "click"
        assert rec["executed"][0][0].args["x"] == 400 and rec["executed"][0][0].args["y"] == 250

        # Bridge acknowledges the tool result, attaches a fresh screen frame, and continues via call_ids.
        assert await _wait_until(
            lambda: any(
                m["item"].get("type") == "function_call_output"
                and m["item"].get("call_id") == "call_1"
                for m in server.dict_messages("conversation.item.create")
            )
            and len(server.dict_messages("response.create")) == 2
        )
        tool_out = [
            m
            for m in server.dict_messages("conversation.item.create")
            if m["item"].get("type") == "function_call_output"
        ][0]
        out_payload = json.loads(tool_out["item"]["output"])
        assert out_payload["status"] == "ok" and out_payload["executed"] == ["click 500 500 left"]
        cont_rc = server.dict_messages("response.create")[1]
        assert cont_rc["response"] == {"call_ids": ["call_1"]}
        # Fresh post-action frame item is sent for closed-loop verification.
        frame_items = [
            m
            for m in server.dict_messages("conversation.item.create")
            if m["item"].get("type") == "message" and "[Step 1/5 executed." in json.dumps(m["item"])
        ]
        assert len(frame_items) == 1
        assert "[Step 1/5 executed." in frame_items[0]["item"]["content"][1]["text"]
        assert server.errors == []

        # Continuation finishes with prose instead of a tool call -> bridge forces one retry
        # with strict continuation instructions instead of closing the task immediately.
        await server.send(
            {
                "action": "output.transcript.updated",
                "data": {"run_id": "run-tool-1", "text": "计算器已经打开了。"},
            }
        )
        await server.send(
            {
                "action": "output.transcript.done",
                "data": {"run_id": "run-tool-1", "text": "计算器已经打开了。"},
            }
        )
        await server.send({"action": "response.ended", "data": {"run_id": "run-tool-1", "status": "completed"}})
        assert await _wait_until(lambda: len(server.dict_messages("response.create")) == 3)
        retry_rc = server.dict_messages("response.create")[2]
        assert set(retry_rc["response"].keys()) == {"instructions", "interrupt"}
        assert "Continue the task" in retry_rc["response"]["instructions"]
        assert "skydive_action" in retry_rc["response"]["instructions"]
        assert rec["closes"] == []

        # Retry also returns prose (no tool call): do not loop; complete the task.
        await server.send(
            {"action": "response.created", "data": {"kind": "speech", "run_id": "run-tool-1b", "turn_id": "2"}}
        )
        await server.send(
            {
                "action": "output.transcript.updated",
                "data": {"run_id": "run-tool-1b", "text": "好的，计算器已经打开了。"},
            }
        )
        await server.send(
            {
                "action": "output.transcript.done",
                "data": {"run_id": "run-tool-1b", "text": "好的，计算器已经打开了。"},
            }
        )
        await server.send({"action": "response.ended", "data": {"run_id": "run-tool-1b", "status": "completed"}})
        assert await _wait_until(lambda: rec["closes"] == [("completed", "completed")])
        assert rec["labels"][-1] == ("Listening", None)
        assert len(rec["executed"]) == 1  # natural-language reply must not be executed as action lines
        assert len(server.dict_messages("response.create")) == 3  # retry capped per response

        # Second utterance: tool lines already contain `done` -> execute and finish without extra continuation.
        await server.send({"action": "input.speech.started", "data": {}})
        await server.send({"action": "input.transcript.done", "data": {"text": "打开计算器并结束"}})
        await server.send({"action": "input.completed", "data": {"outcome": "no_response"}})
        assert await _wait_until(lambda: len(server.dict_messages("response.create")) == 4)
        await server.send(
            {"action": "response.created", "data": {"kind": "speech", "run_id": "run-tool-2", "turn_id": "2"}}
        )
        await server.send(
            {
                "action": "response.function_call_arguments.done",
                "data": {
                    "name": "skydive_action",
                    "call_id": "call_2",
                    "response_id": "run-tool-2",
                    "arguments": json.dumps(
                        {"lines": 'open_app "计算器"\ndone "计算器已打开"'}, ensure_ascii=False
                    ),
                },
            }
        )
        assert await _wait_until(lambda: len(rec["closes"]) == 2)
        assert rec["closes"][-1] == ("completed", "completed")
        assert [c.verb for c, _ in rec["executed"]] == ["click", "open_app", "done"]
        assert len(server.dict_messages("response.create")) == 4  # no continuation after done
        assert server.errors == []

        await bridge.aclose()
        assert await _wait_until(lambda: len(server.dict_messages("session.close")) == 1)
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# 5. MOSS response queue backpressure: withdraw superseded requests, recover from queue_full
# ---------------------------------------------------------------------------
def test_moss_live_response_queue_backpressure():
    asyncio.run(_run_response_queue_backpressure())


async def _run_response_queue_backpressure() -> None:
    server = _MockMossServer()
    await server.start()
    try:
        frame = ScreenFrame(jpeg_bytes=_make_jpeg(800, 500, (24, 36, 52)), width=800, height=500, seq=1)
        cfg = LLMConfig(
            dialect="moss_live",
            base_url=f"ws://127.0.0.1:{server.port}/v1/realtime",
            model="moss-live-1.1",
            api_key_value="sk-local-moss",
        )
        bridge, rec = _make_bridge(cfg, frame=frame, fresh_frame=None)
        assert await bridge.ensure_connected() is True
        await asyncio.wait_for(server.handshake_done.wait(), timeout=3.0)
        assert server.errors == []

        # A second request supersedes the still-pending first one: withdraw it by event_id.
        assert await bridge.submit_text("第一步") is True
        assert await _wait_until(lambda: len(server.dict_messages("response.create")) == 1)
        rc1 = server.dict_messages("response.create")[0]
        assert set(rc1["response"].keys()) == {"instructions", "interrupt"}
        assert rc1["event_id"] in bridge._pending_response_creates

        assert await bridge.submit_text("第二步") is True
        assert await _wait_until(lambda: len(server.dict_messages("response.create")) == 2)
        rc2 = server.dict_messages("response.create")[1]
        assert rc2["event_id"] != rc1["event_id"]
        cancels = server.dict_messages("response.cancel")
        assert any(c.get("event_id") == rc1["event_id"] for c in cancels)
        assert list(bridge._pending_response_creates) == [rc2["event_id"]]
        assert server.wire_order.count("response.cancel") == 1

        # queue_full is recoverable: do not bubble it to the UI, clear pending, retry once.
        await server.send(
            {
                "action": "error",
                "data": {
                    "type": "error",
                    "error": {
                        "code": "response_queue_full",
                        "message": "request could not be accepted [response_queue_full]",
                    },
                },
            }
        )
        assert await _wait_until(lambda: not bridge._pending_response_creates)
        await asyncio.sleep(0.05)
        assert [e for e in rec["events"] if e[0] == "error"] == []
        assert await _wait_until(lambda: len(server.dict_messages("response.create")) == 3)
        rc3 = server.dict_messages("response.create")[2]
        assert rc3["event_id"] != rc2["event_id"]
        assert set(rc3["response"].keys()) == {"instructions", "interrupt"}
        assert rc3["response"]["interrupt"] is True

        # response.created with the echoed client_event_id clears tracking and starts the reply.
        await server.send(
            {
                "action": "response.created",
                "data": {
                    "kind": "speech",
                    "run_id": "run-q1",
                    "turn_id": "1",
                    "client_event_id": rc3["event_id"],
                },
            }
        )
        assert await _wait_until(
            lambda: not bridge._pending_response_creates and bridge._started_response is True
        )
        assert server.errors == []

        await bridge.aclose()
        assert await _wait_until(lambda: len(server.dict_messages("session.close")) == 1)
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# 6. Full-duplex WebSocket trace written into runs/<session>/
# ---------------------------------------------------------------------------
def test_moss_live_ws_trace_written_to_runs(tmp_path: Path):
    asyncio.run(_run_ws_trace(tmp_path))


async def _run_ws_trace(log_dir: Path) -> None:
    server = _MockMossServer()
    await server.start()
    try:
        frame = ScreenFrame(jpeg_bytes=_make_jpeg(320, 200), width=320, height=200, seq=1)
        cfg = LLMConfig(
            dialect="moss_live",
            base_url=f"ws://127.0.0.1:{server.port}/v1/realtime",
            model="moss-live-1.1",
            api_key_value="sk-local-moss",
        )
        bridge, rec = _make_bridge(cfg, frame=frame, fresh_frame=None, ws_log_dir=log_dir)
        assert await bridge.ensure_connected() is True
        await asyncio.wait_for(server.handshake_done.wait(), timeout=3.0)
        assert server.errors == []

        pcm24 = (np.sin(np.linspace(0.0, 20.0, 2400)) * 8000).astype(np.int16).tobytes()
        await bridge.push_audio_24k(pcm24)
        expected16 = resample_pcm16(pcm24, 24000, 16000)
        assert await _wait_until(lambda: len(server.binary_frames) == 1)

        downlink = bytes(range(64)) * 4
        await server.send(downlink)
        assert await _wait_until(
            lambda: (log_dir / "moss_ws_downlink.pcm").exists()
            and (log_dir / "moss_ws_downlink.pcm").read_bytes() == downlink
        )

        assert await bridge.submit_text("检查屏幕") is True
        assert await _wait_until(lambda: len(server.dict_messages("response.create")) == 1)
        await server.send(
            {"action": "output.transcript.updated", "data": {"run_id": "run-trace", "text": "ok"}}
        )
        assert await _wait_until(
            lambda: (log_dir / "moss_ws.jsonl").exists()
            and "output.transcript.updated" in (log_dir / "moss_ws.jsonl").read_text(encoding="utf-8")
        )
        await bridge.cancel_current("test_done")
        await bridge.aclose()
        assert server.errors == []

        trace_path = log_dir / "moss_ws.jsonl"
        records = [json.loads(ln) for ln in trace_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        out_actions = [r.get("action") for r in records if r.get("dir") == "out" and r.get("kind") == "json"]
        in_actions = [r.get("action") for r in records if r.get("dir") == "in" and r.get("kind") == "json"]
        assert out_actions[:4] == ["attach_session", "session.update", "media.configure", "mic_state"]
        assert "conversation.item.create" in out_actions
        assert "response.create" in out_actions
        assert "session.close" in out_actions
        assert "session_attached" in in_actions
        assert "session.updated" in in_actions
        assert "media.configured" in in_actions
        assert "output.transcript.updated" in in_actions
        assert any(r.get("kind") == "open" and r.get("dir") == "sys" for r in records)
        assert any(r.get("kind") == "close" and r.get("dir") == "sys" for r in records)

        rc = next(
            r for r in records
            if r.get("dir") == "out" and r.get("kind") == "json" and r.get("action") == "response.create"
        )
        assert rc["payload"]["action"] == "response.create"
        assert rc["payload"]["response"]["instructions"]
        assert "sk-local-moss" not in trace_path.read_text(encoding="utf-8")

        out_bin = [r for r in records if r.get("dir") == "out" and r.get("kind") == "binary"]
        assert out_bin and out_bin[0]["bytes"] == len(expected16)
        assert out_bin[0]["stream"] == "moss_ws_uplink.pcm"
        assert out_bin[0]["offset"] == 0
        assert (log_dir / "moss_ws_uplink.pcm").read_bytes() == expected16

        in_bin = [r for r in records if r.get("dir") == "in" and r.get("kind") == "binary"]
        assert in_bin and in_bin[0]["bytes"] == len(downlink)
        assert in_bin[0]["stream"] == "moss_ws_downlink.pcm"
        assert in_bin[0]["offset"] == 0
        assert (log_dir / "moss_ws_downlink.pcm").read_bytes() == downlink
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# 7. Multi-step tool continuation: prose after open_app must be forced into the next tool call
# ---------------------------------------------------------------------------
def test_moss_live_forces_next_tool_call_after_continuation_prose():
    asyncio.run(_run_continuation_prose_retry())


async def _run_continuation_prose_retry() -> None:
    server = _MockMossServer()
    await server.start()
    try:
        frame1 = ScreenFrame(jpeg_bytes=_make_jpeg(800, 500, (24, 36, 52)), width=800, height=500, seq=1)
        frame2 = ScreenFrame(jpeg_bytes=_make_jpeg(800, 500, (80, 120, 160)), width=800, height=500, seq=2)
        cfg = LLMConfig(
            dialect="moss_live",
            base_url=f"ws://127.0.0.1:{server.port}/v1/realtime",
            model="moss-live-1.1",
            api_key_value="sk-local-moss",
        )
        bridge, rec = _make_bridge(cfg, frame=frame1, fresh_frame=frame2, max_steps=5)
        assert await bridge.ensure_connected() is True
        await asyncio.wait_for(server.handshake_done.wait(), timeout=3.0)
        assert server.errors == []

        assert await bridge.submit_text("打开计算器，点击数字7") is True
        assert await _wait_until(lambda: len(server.dict_messages("response.create")) == 1)
        await server.send(
            {"action": "response.created", "data": {"kind": "speech", "run_id": "run-calc-1", "turn_id": "1"}}
        )
        await server.send(
            {
                "action": "response.function_call_arguments.done",
                "data": {
                    "name": "skydive_action",
                    "call_id": "call_open",
                    "response_id": "run-calc-1",
                    "arguments": json.dumps({"lines": 'open_app "Calculator"'}, ensure_ascii=False),
                },
            }
        )
        assert await _wait_until(lambda: len(rec["executed"]) == 1)
        assert rec["executed"][0][0].verb == "open_app"
        assert await _wait_until(lambda: len(server.dict_messages("response.create")) == 2)
        assert server.dict_messages("response.create")[1]["response"] == {"call_ids": ["call_open"]}

        # Real MOSS continues the same run with prose that promises to click 7 but calls no tool.
        await server.send(
            {
                "action": "output.transcript.updated",
                "data": {
                    "run_id": "run-calc-1",
                    "text": "好，我先打开计算器。\n\n计算器打开了，我点一下7。",
                },
            }
        )
        await server.send(
            {
                "action": "output.transcript.done",
                "data": {
                    "run_id": "run-calc-1",
                    "text": "好，我先打开计算器。\n\n计算器打开了，我点一下7。",
                },
            }
        )
        await server.send(
            {"action": "response.ended", "data": {"run_id": "run-calc-1", "status": "completed"}}
        )
        assert await _wait_until(lambda: len(server.dict_messages("response.create")) == 3)
        retry_rc = server.dict_messages("response.create")[2]
        assert set(retry_rc["response"].keys()) == {"instructions", "interrupt"}
        assert "Continue the task" in retry_rc["response"]["instructions"]
        assert "Do not reply with plain natural-language text." in retry_rc["response"]["instructions"]
        assert rec["closes"] == []
        retry_messages = [
            m
            for m in server.dict_messages("conversation.item.create")
            if m["item"].get("type") == "message"
            and "[Task continuation]" in json.dumps(m["item"], ensure_ascii=False)
        ]
        assert len(retry_messages) == 1
        retry_content = retry_messages[0]["item"]["content"]
        assert [p["type"] for p in retry_content] == ["input_image", "input_text"]
        assert retry_content[0]["image_url"] == frame2.data_url()
        assert "Original user request: 打开计算器，点击数字7" in retry_content[1]["text"]
        assert 'Executed so far: open_app "Calculator"' in retry_content[1]["text"]
        assert "Do not repeat already executed actions" in retry_content[1]["text"]

        # Forced continuation now emits the missing tool call for clicking 7.
        await server.send(
            {"action": "response.created", "data": {"kind": "speech", "run_id": "run-calc-2", "turn_id": "2"}}
        )
        await server.send(
            {
                "action": "response.function_call_arguments.done",
                "data": {
                    "name": "skydive_action",
                    "call_id": "call_click",
                    "response_id": "run-calc-2",
                    "arguments": json.dumps({"lines": "click 500 500 left"}, ensure_ascii=False),
                },
            }
        )
        assert await _wait_until(lambda: len(rec["executed"]) == 2)
        assert rec["executed"][1][0].verb == "click"
        assert rec["executed"][1][0].args["x"] == 400 and rec["executed"][1][0].args["y"] == 250
        assert await _wait_until(lambda: len(server.dict_messages("response.create")) == 4)
        assert server.dict_messages("response.create")[3]["response"] == {"call_ids": ["call_click"]}

        # Continuation finishes with an explicit `done` tool call.
        await server.send(
            {
                "action": "response.function_call_arguments.done",
                "data": {
                    "name": "skydive_action",
                    "call_id": "call_done",
                    "response_id": "run-calc-2",
                    "arguments": json.dumps({"lines": 'done "已点击数字7"'}, ensure_ascii=False),
                },
            }
        )
        assert await _wait_until(lambda: rec["closes"] == [("completed", "completed")])
        assert [c.verb for c, _ in rec["executed"]] == ["open_app", "click", "done"]
        assert len(server.dict_messages("response.create")) == 4  # no continuation after done
        assert server.errors == []

        await bridge.aclose()
        assert await _wait_until(lambda: len(server.dict_messages("session.close")) == 1)
    finally:
        await server.stop()
