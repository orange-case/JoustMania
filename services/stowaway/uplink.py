"""The cuttable uplink of the hostile Wi-Fi challenge (UC-106 BR-009): a CONNECT proxy and its client.

Standard library only, so the e2e test runs this same proxy on the runner.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable

logger = logging.getLogger(__name__)

PROXY_PORT = 3128
CONTROL_PORT = 3129
MAX_CUT_S = 900.0
MAX_TUNNELS = 64
HEADER_LIMIT = 8192
CONNECT_TIMEOUT_S = 10.0
HEADER_TIMEOUT_S = 10.0
PIPE_CHUNK = 65536


def gateway_target(value: str) -> tuple[str, int] | None:
    """``ORANGECASE_GATEWAY_HOST`` as (host, port): port 443 unless the value names one."""
    value = (value or "").strip()
    if not value or "/" in value:
        return None
    parsed = urllib.parse.urlsplit(f"//{value}")
    try:
        port = parsed.port or 443
    except ValueError:
        return None
    return (parsed.hostname, port) if parsed.hostname else None


def clamp_cut(seconds: object) -> float | None:
    try:
        value = float(seconds)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return min(value, MAX_CUT_S)


class UplinkProxy:
    """Tunnels to the one allowed target until cut; a cut always ends at its deadline."""

    def __init__(self, allowed: tuple[str, int] | None, clock: Callable[[], float] = time.monotonic) -> None:
        self._allowed = (allowed[0].lower(), allowed[1]) if allowed else None
        self._clock = clock
        self._cut_until: float | None = None
        self._tunnels: set[asyncio.StreamWriter] = set()

    def is_cut(self) -> bool:
        if self._cut_until is not None and self._clock() >= self._cut_until:
            self._cut_until = None
            logger.info("uplink: cut deadline reached, link restored")
        return self._cut_until is not None

    def cut(self, seconds: float) -> float:
        self._cut_until = self._clock() + seconds
        for writer in list(self._tunnels):
            writer.close()
        logger.info("uplink: cut for %.0f s, %d tunnel(s) closed", seconds, len(self._tunnels))
        return seconds

    def restore(self) -> None:
        self._cut_until = None
        logger.info("uplink: restored")

    def state(self) -> dict:
        cut = self.is_cut()
        remaining = max(0.0, self._cut_until - self._clock()) if cut and self._cut_until is not None else 0.0
        return {"cut": cut, "remaining_s": round(remaining, 3), "tunnels": len(self._tunnels) // 2}

    async def handle_proxy(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEADER_TIMEOUT_S)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError, ConnectionError):
            writer.close()
            return
        parts = head.split(b"\r\n", 1)[0].decode("latin-1").split()
        if len(parts) != 3 or parts[0] != "CONNECT":
            await _reply(writer, 405, "only CONNECT")
            return
        target = gateway_target(parts[1])
        if target is None or self._allowed is None or (target[0].lower(), target[1]) != self._allowed:
            await _reply(writer, 403, "target not allowed")
            return
        if self.is_cut() or len(self._tunnels) >= 2 * MAX_TUNNELS:
            await _reply(writer, 503, "uplink cut")
            return
        try:
            up_reader, up_writer = await asyncio.wait_for(asyncio.open_connection(*target), CONNECT_TIMEOUT_S)
        except (OSError, TimeoutError):
            await _reply(writer, 502, "upstream unreachable")
            return
        if self.is_cut():  # cut while dialling
            up_writer.close()
            await _reply(writer, 503, "uplink cut")
            return
        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        self._tunnels.update((writer, up_writer))
        try:
            await asyncio.gather(_pipe(reader, up_writer), _pipe(up_reader, writer))
        finally:
            self._tunnels.discard(writer)
            self._tunnels.discard(up_writer)
            writer.close()
            up_writer.close()

    async def handle_control(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEADER_TIMEOUT_S)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError, ConnectionError):
            writer.close()
            return
        parts = head.split(b"\r\n", 1)[0].decode("latin-1").split()
        if len(parts) != 3:
            await _reply(writer, 400, "bad request")
            return
        method, url = parts[0], urllib.parse.urlsplit(parts[1])
        if (method, url.path) == ("POST", "/cut"):
            seconds = clamp_cut(urllib.parse.parse_qs(url.query).get("seconds", [""])[0])
            if seconds is None:
                await _reply(writer, 400, "seconds must be a positive number")
                return
            self.cut(seconds)
            await _reply_json(writer, {**self.state(), "deadline_s": seconds})
        elif (method, url.path) == ("POST", "/restore"):
            self.restore()
            await _reply_json(writer, self.state())
        elif (method, url.path) == ("GET", "/state"):
            await _reply_json(writer, self.state())
        else:
            await _reply(writer, 404, "not found")

    async def serve(self, host: str = "0.0.0.0", proxy_port: int = PROXY_PORT, control_port: int = CONTROL_PORT):  # noqa: S104 - compose network only
        proxy = await asyncio.start_server(self.handle_proxy, host, proxy_port, limit=HEADER_LIMIT)
        control = await asyncio.start_server(self.handle_control, host, control_port, limit=HEADER_LIMIT)
        return proxy, control


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    with contextlib.suppress(ConnectionError, OSError):
        while data := await reader.read(PIPE_CHUNK):
            writer.write(data)
            await writer.drain()
    writer.close()


async def _reply(writer: asyncio.StreamWriter, status: int, text: str) -> None:
    await _send(writer, f"{status} {text}", "text/plain", text.encode())


async def _reply_json(writer: asyncio.StreamWriter, payload: dict) -> None:
    await _send(writer, "200 OK", "application/json", json.dumps(payload).encode())


async def _send(writer: asyncio.StreamWriter, status: str, content_type: str, body: bytes) -> None:
    head = (
        f"HTTP/1.1 {status}\r\nContent-Type: {content_type}\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n"
    )
    with contextlib.suppress(ConnectionError, OSError):
        writer.write(head.encode() + body)
        await writer.drain()
    writer.close()


async def run_proxy(gateway_host: str, stop: asyncio.Event) -> None:
    allowed = gateway_target(gateway_host)
    if allowed is None:
        logger.warning("uplink: ORANGECASE_GATEWAY_HOST is not set; every CONNECT is refused")
    proxy = UplinkProxy(allowed)
    servers = await proxy.serve()
    logger.info("uplink: proxy :%d, control :%d, target %s", PROXY_PORT, CONTROL_PORT, allowed)
    try:
        await stop.wait()
    finally:
        for server in servers:
            server.close()


class UplinkControl:
    """Client of the control API; every call answers instead of raising (the challenge must not crash)."""

    def __init__(self, base_url: str, timeout: float = 5.0) -> None:
        self._base = base_url.rstrip("/")
        self._timeout = timeout

    def _call(self, method: str, path: str) -> dict | None:
        request = urllib.request.Request(self._base + path, method=method, data=b"" if method == "POST" else None)
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:  # noqa: S310 - compose-internal URL
                return json.load(response) if response.status == 200 else None
        except (urllib.error.URLError, OSError, ValueError) as e:
            logger.warning("uplink control %s %s failed: %s", method, path, e)
            return None

    def cut(self, seconds: float) -> float | None:
        """The proxy's restore deadline in seconds, or None when it did not cut."""
        answer = self._call("POST", f"/cut?seconds={seconds:g}")
        if not answer or answer.get("cut") is not True:
            return None
        return float(answer.get("deadline_s", seconds))

    def restore(self) -> bool:
        answer = self._call("POST", "/restore")
        return bool(answer) and answer.get("cut") is False

    def state(self) -> dict | None:
        return self._call("GET", "/state")
