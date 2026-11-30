"""``stowaway record``: writes what the collector's ``otlp_http/record`` exporter sends as a dataset (UC-107 BR-007)."""

from __future__ import annotations

import datetime
import json
import logging
import os
import threading
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from services.stowaway.dataset import (
    FORMAT,
    FORMAT_VERSION,
    GAME_ID_ATTR,
    GAME_KIND_ATTR,
    GAME_NAME_ATTR,
    MANIFEST,
    MAX_LINE_CHARS,
    SCHEMA_ATTR,
    SIGNAL_FILES,
    SIGNALS,
    DatasetError,
    bounds,
    check_name,
    data_points,
    dataset_path,
    items,
    parse_request,
)

logger = logging.getLogger(__name__)

DEFAULT_PORT = 4318
# Raw and decompressed, so a stored line stays within what replay reads (UC-107 BR-001, BR-007).
MAX_BODY_BYTES = MAX_LINE_CHARS
PARTIAL_SUFFIX = ".partial"
_PATHS = {f"/v1/{signal}": signal for signal in SIGNALS}


def _string_attrs(attributes: list | None) -> dict[str, str]:
    out = {}
    for attribute in attributes or []:
        value = (attribute.get("value") or {}).get("stringValue")
        if isinstance(value, str):
            out[attribute.get("key")] = value
    return out


class Recorder:
    """Appends requests to ``<name>.partial/``; ``finish`` writes the manifest and renames it to ``<name>/``."""

    def __init__(
        self,
        directory: Path,
        name: str,
        flags: dict[str, str] | None = None,
        backend: str = "",
        model: str = "",
        note: str = "",
    ) -> None:
        self.name = check_name(name)
        self.target = dataset_path(directory, name)
        self.partial = dataset_path(directory, name, PARTIAL_SUFFIX)
        if self.target.exists():
            raise DatasetError(f"dataset {name!r} exists in {directory}")
        self._meta = {"flags": dict(flags or {}), "agent": {"backend": backend, "model": model}, "notes": note}
        self._lock = threading.Lock()
        self._start: int | None = None
        self._end: int | None = None
        self._schema = ""
        self._matches: dict[str, dict] = {}
        self._counts = {signal: {"requests": 0, "items": 0} for signal in SIGNALS}
        resumed = self.partial.is_dir()
        # dataset_path keeps the name a plain child of the dataset directory.
        self.partial.mkdir(parents=True, exist_ok=True)  # NOSONAR
        if resumed:
            self._resume()
        self._files = {s: (self.partial / f).open("a", encoding="utf-8", newline="\n") for s, f in SIGNAL_FILES.items()}

    def _resume(self) -> None:
        """After a restart: count what the partial recording holds and append to it."""
        for signal in SIGNALS:
            file = self.partial / SIGNAL_FILES[signal]
            if file.is_file():
                keep, requests = _good_prefix(file)
                for request in requests:
                    self._counts[signal]["requests"] += 1
                    self._counts[signal]["items"] += self._observe(signal, request)
                size = file.stat().st_size
                if keep < size:
                    logger.warning("record: %s ends in a torn line (%d bytes), cut off", file.name, size - keep)
                    os.truncate(file, keep)
        logger.info("record: continuing %s (%s)", self.partial, self._counts)

    def _match(self, game_id: str, trace_id: str, attrs: dict[str, str]) -> None:
        match = self._matches.setdefault(game_id, {"game_id": game_id, "trace_id": trace_id, "kind": ""})
        # Only the game root carries game.name (telemetry.md B.1): its trace is the match trace.
        if GAME_NAME_ATTR in attrs:
            match["trace_id"] = trace_id
        match["kind"] = match["kind"] or attrs.get(GAME_KIND_ATTR, "")

    def _observe(self, signal: str, request: dict) -> int:
        count = 0
        for resource, item in items(signal, request):
            self._schema = _string_attrs(resource.get("attributes")).get(SCHEMA_ATTR, self._schema)
            if signal == "traces":
                attrs = _string_attrs(item.get("attributes"))
                game_id = attrs.get(GAME_ID_ATTR)
                if game_id:
                    self._match(game_id, item.get("traceId", ""), attrs)
            count += sum(1 for _ in data_points(item)) if signal == "metrics" else 1
        span = bounds(signal, request)
        if span:
            self._start = span[0] if self._start is None else min(self._start, span[0])
            self._end = span[1] if self._end is None else max(self._end, span[1])
        return count

    def add(self, signal: str, request: dict) -> None:
        with self._lock:
            count = self._observe(signal, request)
            self._files[signal].write(json.dumps(request, separators=(",", ":"), ensure_ascii=False) + "\n")
            self._files[signal].flush()
            self._counts[signal]["requests"] += 1
            self._counts[signal]["items"] += count

    def manifest(self) -> dict:
        return {
            "format": FORMAT,
            "format_version": FORMAT_VERSION,
            "name": self.name,
            "recorded_at": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
            "start_unix_nano": self._start or 0,
            "end_unix_nano": self._end or 0,
            "schema_version": self._schema,
            "matches": list(self._matches.values()),
            **self._meta,
            "signals": {s: {"file": SIGNAL_FILES[s], **self._counts[s]} for s in SIGNALS},
        }

    def finish(self) -> Path:
        with self._lock:
            for file in self._files.values():
                file.close()
            manifest = self.manifest()
            (self.partial / MANIFEST).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
            self.partial.rename(self.target)
        logger.info(
            "recorded %s: %s, %d matches",
            self.target,
            ", ".join(f"{c['requests']} {s} requests" for s, c in self._counts.items()),
            len(self._matches),
        )
        return self.target


def _good_prefix(file: Path) -> tuple[int, list[dict]]:
    """The byte length of the whole lines before a torn last line, and their requests.

    A crash mid-write leaves the last line cut off; a broken line before the end is not a crash and raises.
    """
    keep = 0
    requests: list[dict] = []
    with file.open("rb") as handle:
        while raw := handle.readline():
            request = _whole_line(file, raw)
            if request is None:
                if handle.read(1):
                    raise DatasetError(f"{file.name}: a broken line before the end")
                break
            keep = handle.tell()
            if request:
                requests.append(request)
    return keep, requests


def _whole_line(file: Path, raw: bytes) -> dict | None:
    """The request of a complete line ({} for a blank one), or None for a torn one."""
    if not raw.endswith(b"\n"):
        return None
    if not raw.strip():
        return {}
    try:
        return parse_request(file, 0, raw.decode("utf-8"))
    except (DatasetError, UnicodeDecodeError):
        return None


class TooLargeError(ValueError):
    """A request above MAX_BODY_BYTES, raw or decompressed."""


def gunzip(data: bytes, limit: int | None = None) -> bytes:
    """Decompresses at most ``limit`` bytes; a larger output raises TooLargeError before it is held whole."""
    limit = MAX_BODY_BYTES if limit is None else limit
    decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = decompressor.decompress(data, limit + 1)
    if len(out) > limit:
        raise TooLargeError(f"more than {limit} bytes decompressed")
    if not decompressor.eof:
        raise ValueError("truncated gzip")
    return out


def _handler(recorder: Recorder) -> type[BaseHTTPRequestHandler]:
    # One request at a time: the recorder holds one body under its memory cap.
    one_at_a_time = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def _answer(self, status: int, body: bytes = b"{}") -> None:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802 (http.server's method name)
            signal = _PATHS.get(self.path.split("?", 1)[0])
            if signal is None:
                self._answer(404)
                return
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 < length <= MAX_BODY_BYTES:
                self._answer(413 if length else 400)
                return
            with one_at_a_time:
                self._answer(self._record(signal, length))

        def _record(self, signal: str, length: int) -> int:
            data = self.rfile.read(length)
            try:
                if self.headers.get("Content-Encoding", "").lower() == "gzip":
                    data = gunzip(data)
                request = json.loads(data)
            except TooLargeError:
                logger.warning("record: refused a %s request above %d bytes", signal, MAX_BODY_BYTES)
                return 413
            except (ValueError, zlib.error):
                return 400
            if not isinstance(request, dict):
                return 400
            recorder.add(signal, request)
            return 200

        def log_message(self, format: str, *args) -> None:  # noqa: A002 (http.server's signature)
            logger.debug(format, *args)

    return Handler


def serve(recorder: Recorder, host: str = "0.0.0.0", port: int = DEFAULT_PORT) -> ThreadingHTTPServer:  # noqa: S104
    """Starts the receiver in a thread of its own; the caller shuts it down before ``finish``."""
    server = ThreadingHTTPServer((host, port), _handler(recorder))
    threading.Thread(target=server.serve_forever, name="stowaway-record", daemon=True).start()
    logger.info("recording %s on %s:%d", recorder.name, host, server.server_address[1])
    return server
