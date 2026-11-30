"""``stowaway replay``: a reference dataset through the case's collector again, as if played now (UC-107)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import time
import urllib.error
import urllib.request
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

from services.stowaway.config import SettingsSource
from services.stowaway.dataset import DatasetError, Rewriter, load_manifest, merged

logger = logging.getLogger(__name__)

PACE_REALTIME = "realtime"
PACE_BURST = "burst"
PACES = (PACE_REALTIME, PACE_BURST)

DEFAULT_ENDPOINT = "http://otel-collector:4318"
DATASET_DIR = Path(__file__).resolve().parent / "datasets"
SEND_TIMEOUT_S = 10.0
WAIT_STEP_S = 0.5
MATCH_CHECK_S = 1.0

DONE = "done"
INVALID = "invalid_dataset"
KILL_SWITCH = "kill_switch"
REAL_MATCH = "real_match"
COLLECTOR = "collector_refused"
EXIT_CODES = {DONE: 0, INVALID: 2, KILL_SWITCH: 3, REAL_MATCH: 4, COLLECTOR: 5}

_REJECTED = {"traces": "rejectedSpans", "metrics": "rejectedDataPoints", "logs": "rejectedLogRecords"}


class CollectorError(Exception):
    """The collector did not take a request (UC-107 A4)."""


def dataset_dir(override: str | None = None) -> Path:
    return Path(override or os.getenv("STOWAWAY_DATASET_DIR") or DATASET_DIR)


def replay_endpoint(override: str | None = None) -> str:
    return override or os.getenv("STOWAWAY_REPLAY_ENDPOINT") or DEFAULT_ENDPOINT


def post_otlp(endpoint: str, signal: str, body: dict, timeout: float = SEND_TIMEOUT_S) -> int:
    """POSTs one OTLP/JSON request; returns the rejected count of a partial success."""
    if not endpoint.startswith(("http://", "https://")):
        raise CollectorError(f"not an http(s) endpoint: {endpoint}")
    request = urllib.request.Request(
        f"{endpoint.rstrip('/')}/v1/{signal}",
        data=json.dumps(body, separators=(",", ":")).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = response.read()
    except urllib.error.HTTPError as e:
        raise CollectorError(f"HTTP {e.code} on /v1/{signal}") from e
    except OSError as e:
        raise CollectorError(f"/v1/{signal}: {e}") from e
    try:
        partial = (json.loads(payload) if payload else {}).get("partialSuccess") or {}
        return int(partial.get(_REJECTED[signal], 0))
    except (ValueError, AttributeError, TypeError):
        return 0


@dataclass
class Report:
    dataset: str
    run_id: str
    outcome: str = DONE
    detail: str = ""
    requests: int = 0
    items: Counter = field(default_factory=Counter)
    rejected: int = 0

    @property
    def exit_code(self) -> int:
        return EXIT_CODES[self.outcome]


class Replay:
    """One run of one dataset. ``send(signal, body)`` returns the rejected count or raises CollectorError."""

    def __init__(
        self,
        path: Path,
        settings: SettingsSource,
        send: Callable[[str, dict], int],
        real_match: Callable[[], Awaitable[bool]] | None,
        pace: str = PACE_REALTIME,
        run_id: str | None = None,
        clock_ns: Callable[[], int] = time.time_ns,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if pace not in PACES:
            raise ValueError(f"pace must be one of {PACES}")
        self._path = Path(path)
        self._settings = settings
        self._send = send
        self._real_match = real_match
        self._pace = pace
        self._clock_ns = clock_ns
        self._monotonic = monotonic
        self._sleep = sleep
        self._match_checked: float | None = None
        self.report = Report(self._path.name, run_id or secrets.token_hex(4))

    async def _stop_reason(self, force_match_check: bool = False) -> str | None:
        if not self._settings.get().enabled:
            return KILL_SWITCH
        if self._real_match is None:
            return None
        now = self._monotonic()
        if force_match_check or self._match_checked is None or now - self._match_checked >= MATCH_CHECK_S:
            self._match_checked = now
            if await self._real_match():
                return REAL_MATCH
        return None

    async def _wait_until(self, deadline: float) -> str | None:
        while (left := deadline - self._monotonic()) > 0:
            await self._sleep(min(left, WAIT_STEP_S))
            if reason := await self._stop_reason():
                return reason
        return None

    def _finish(self, outcome: str, detail: str = "") -> Report:
        self.report.outcome = outcome
        self.report.detail = detail
        return self.report

    async def _send_one(self, rewriter: Rewriter, signal: str, body: dict) -> None:
        count = rewriter.rewrite(signal, body)
        rejected = await asyncio.to_thread(self._send, signal, body)
        self.report.requests += 1
        self.report.items[signal] += count
        if rejected:
            self.report.rejected += rejected
            logger.warning("replay: the collector rejected %d of %d %s items", rejected, count, signal)

    async def run(self) -> Report:
        try:
            manifest = load_manifest(self._path)
        except DatasetError as e:
            return self._finish(INVALID, str(e))
        if reason := await self._stop_reason(force_match_check=True):
            return self._finish(reason, "before the first request")
        start_ns = self._clock_ns()
        start = self._monotonic()
        anchor = manifest.start_unix_nano if self._pace == PACE_REALTIME else manifest.end_unix_nano
        rewriter = Rewriter(manifest, self.report.run_id, start_ns - anchor)
        logger.info("replay %s run %s (%s) started", manifest.name, self.report.run_id, self._pace)
        try:
            for due, signal, body in merged(self._path):
                if self._pace == PACE_REALTIME and due:
                    reason = await self._wait_until(start + (due - manifest.start_unix_nano) / 1e9)
                    if reason:
                        return self._finish(reason, "while waiting")
                if reason := await self._stop_reason():
                    return self._finish(reason, "between requests")
                await self._send_one(rewriter, signal, body)
        except DatasetError as e:
            return self._finish(INVALID, str(e))
        except CollectorError as e:
            return self._finish(COLLECTOR, str(e))
        return self._finish(DONE)


def log_report(report: Report) -> None:
    items = ", ".join(f"{report.items[s]} {s}" for s in ("traces", "metrics", "logs"))
    level = logging.INFO if report.outcome == DONE else logging.WARNING
    logger.log(
        level,
        "replay %s run %s: %s%s; sent %d requests (%s items), %d rejected",
        report.dataset,
        report.run_id,
        report.outcome,
        f" ({report.detail})" if report.detail else "",
        report.requests,
        items,
        report.rejected,
    )
