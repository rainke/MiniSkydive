"""Append-only WebSocket traffic trace shared by realtime providers.

Mirrors the original MOSS Live trace layout under `runs/<session>/`:
  - `<prefix>.jsonl` records every JSON frame in both directions plus binary frame metadata
  - `<prefix>_uplink.pcm` stores raw binary frames sent client -> server
  - `<prefix>_downlink.pcm` stores raw binary frames received server -> client

Each JSONL binary record carries the sidecar file name and byte offset so raw audio can be
reassembled alongside the textual event stream.
"""
from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any, BinaryIO, TextIO

from ..types import format_ts


class WsTraceLogger:
    """Append-only trace of realtime WebSocket traffic under `runs/<session>/`."""

    def __init__(
        self,
        log_dir: str | Path | None,
        *,
        prefix: str = "ws",
        label: str = "realtime",
    ) -> None:
        self._dir: Path | None = None
        self._text: TextIO | None = None
        self._bin_files: dict[str, BinaryIO] = {}
        self._bin_offsets: dict[str, int] = {}
        self._conn: int = 0
        self._trace_id = uuid.uuid4().hex[:8]
        self._prefix = prefix
        self._label = label
        if log_dir is None:
            return
        try:
            root = Path(log_dir).expanduser()
            root.mkdir(parents=True, exist_ok=True)
            self._text = (root / f"{prefix}.jsonl").open("a", encoding="utf-8")
            self._dir = root
        except OSError as exc:
            print(f"[REALTIME:{label}] ws trace disabled: {exc}", flush=True)
            self._dir = None
            self._text = None

    @staticmethod
    def _event_name(obj: dict[str, Any]) -> str:
        # MOSS events use `action`; OpenAI/Qwen realtime events use `type`.
        for key in ("action", "type"):
            value = obj.get(key)
            if value:
                return str(value)
        return ""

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
            print(f"[REALTIME:{self._label}] ws trace write failed: {exc}", flush=True)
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
            action=self._event_name(obj),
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
                action=self._event_name(ev),
                bytes=len(str(text).encode("utf-8")),
                payload=ev,
            )
        else:
            self._write("in", "text", raw=str(text))

    def log_binary(self, direction: str, data: bytes) -> None:
        root = self._dir
        if self._text is None or root is None:
            return
        side = "uplink" if direction == "out" else "downlink"
        stream = f"{self._prefix}_{side}.pcm"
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
