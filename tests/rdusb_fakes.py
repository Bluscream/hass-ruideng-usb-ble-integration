"""A stand-in for socketio.AsyncClient and payload builders in rd-usb's own format."""

from __future__ import annotations

import inspect
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

FIXTURES = Path(__file__).parent / "fixtures"
INDEX_HTML = (FIXTURES / "rdusb_index.html").read_text(encoding="utf-8")
# Recorded read-only from a live rd-usb reading a UM34C under a 1 A load; its page marks no
# meter type as selected.
LIVE_INDEX = (FIXTURES / "rdusb_index_live_connected.html").read_text(encoding="utf-8")
LIVE_UPDATES: list[str] = json.loads(
    (FIXTURES / "rdusb_live_updates.json").read_text(encoding="utf-8")
)


def index_html(version: str = "UM34C", status: str = "Disconnected", prefix: str = "/") -> str:
    """Return the captured start page (UM34C, Disconnected, prefix /) with other values."""
    html = INDEX_HTML.replace('<option value="UM34C" selected>', '<option value="UM34C">')
    html = html.replace(f'<option value="{version}">', f'<option value="{version}" selected>', 1)
    html = html.replace('id="status">Disconnected<', f'id="status">{status}<')
    return html.replace("ntdrt.appPrefix = '/';", f"ntdrt.appPrefix = '{prefix}';")


def update_payload(
    *,
    voltage: float = 5.12,
    current: float = 1.234,
    data_line: str = "+0.60 / -0.59 V",
    mode: str = "QC2.0",
) -> str:
    """Build an ``update`` payload exactly as rd-usb's Daemon.update does."""
    return json.dumps(
        {
            "table": [
                "2026-12-13 12:00:00",
                f"{voltage:.2f} V",
                f"{current:.3f} A",
                "6.318 W",
                "31 °C",
                data_line,
                mode,
                "150 mAh / 760 mWh / 3600 seconds",
                "4.1 Ω",
            ],
            "graph": {
                "timestamp": 1797170400000,
                "voltage": voltage,
                "current": current,
                "power": 6.318,
                "temperature": 31,
                "resistance": 4.1,
                "accumulated_current": 150,
                "accumulated_power": 760,
                "current-m": round(current * 1000),
            },
        }
    )


@dataclass
class FakeSocket:
    """Records handlers, connections and emitted events."""

    connected: bool = False
    handlers: dict[str, Callable[..., object]] = field(default_factory=dict)
    connects: list[tuple[str, str]] = field(default_factory=list)
    emitted: list[tuple[str, object]] = field(default_factory=list)
    fail_connect: bool = False
    shutdowns: int = 0
    # Server events fired in order after an emitted event, like rd-usb's status pushes.
    replies: dict[str, list[str]] = field(default_factory=dict)

    def on(self, event: str, handler: Callable[..., object]) -> None:
        self.handlers[event] = handler

    async def connect(
        self, url: str, *, socketio_path: str, wait_timeout: float, retry: bool
    ) -> None:
        assert wait_timeout > 0
        # Setup must fail fast and leave retrying to Home Assistant.
        assert retry is False
        if self.fail_connect:
            import socketio  # noqa: PLC0415 - only this failure path needs the real exception type.

            msg = "connection refused"
            raise socketio.exceptions.ConnectionError(msg)
        self.connects.append((url, socketio_path))
        self.connected = True
        await self.fire("connect")

    async def emit(self, event: str, data: object = None) -> None:
        self.emitted.append((event, data))
        for reply in self.replies.get(event, []):
            await self.fire(reply)

    async def shutdown(self) -> None:
        self.shutdowns += 1
        await self.disconnect()

    async def disconnect(self) -> None:
        self.connected = False
        await self.fire("disconnect", "client disconnect")

    async def fire(self, event: str, *args: object) -> None:
        """Deliver a server event the way python-socketio calls handlers."""
        result = self.handlers[event](*args)
        if inspect.isawaitable(result):
            await result


@dataclass
class SocketFactory:
    """Replaces socketio.AsyncClient; keeps every socket it hands out."""

    sockets: list[FakeSocket] = field(default_factory=list)
    fail_connect: bool = False
    # Replies every new socket starts with, e.g. `{"open": ["connected"]}`.
    replies: dict[str, list[str]] = field(default_factory=dict)

    def __call__(self, **kwargs: object) -> FakeSocket:
        assert kwargs["handle_sigint"] is False
        socket = FakeSocket(fail_connect=self.fail_connect, replies=dict(self.replies))
        self.sockets.append(socket)
        return socket

    @property
    def last(self) -> FakeSocket:
        return self.sockets[-1]
