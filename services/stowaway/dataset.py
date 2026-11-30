"""Reference datasets: the format and the per-run rewrite of a recorded OTLP/JSON request (UC-107 BR-001 to BR-003).

Standard library only, so tests/contract can import it without the service's dependencies.
"""

from __future__ import annotations

import hashlib
import heapq
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

FORMAT = "stowaway.reference_dataset"
FORMAT_VERSION = 1
MANIFEST = "manifest.json"
SIGNALS = ("traces", "metrics", "logs")
SIGNAL_FILES = {signal: f"{signal}.jsonl" for signal in SIGNALS}
_LAYOUT = {
    "traces": ("resourceSpans", "scopeSpans", "spans"),
    "metrics": ("resourceMetrics", "scopeMetrics", "metrics"),
    "logs": ("resourceLogs", "scopeLogs", "logRecords"),
}
_METRIC_TYPES = ("gauge", "sum", "histogram", "exponentialHistogram", "summary")
NAME_RE = re.compile(r"[a-z0-9][a-z0-9._-]*")
# One request per line; replay holds one parsed line per signal under its 256 MiB cap (UC-107 BR-001, BR-004).
MAX_LINE_CHARS = 4 * 1024 * 1024

SYNTHETIC_ATTR = "orangecase.synthetic"
SCHEMA_ATTR = "orangecase.schema_version"
DATASET_ATTR = "stowaway.replay.dataset"
RUN_ATTR = "stowaway.replay.run"
INSTANCE_ATTR = "service.instance.id"
GAME_ID_ATTR = "game.id"
GAME_KIND_ATTR = "game.kind"
GAME_NAME_ATTR = "game.name"


class DatasetError(Exception):
    """The dataset cannot be replayed (UC-107 A3)."""


@dataclass(frozen=True)
class Manifest:
    name: str
    start_unix_nano: int
    end_unix_nano: int
    match_ids: tuple[str, ...]
    raw: dict


def check_name(name: str) -> str:
    if not NAME_RE.fullmatch(name or ""):
        raise DatasetError(f"not a dataset name: {name!r}")
    return name


def dataset_path(directory: Path, name: str, suffix: str = "") -> Path:
    """``<directory>/<name><suffix>`` for a plain name, never outside ``directory``."""
    base = Path(directory).resolve()
    path = (base / f"{check_name(name)}{suffix}").resolve()
    if path.parent != base:
        raise DatasetError(f"not a dataset name: {name!r}")
    return path


def resolve(directory: Path, name: str) -> Path:
    path = dataset_path(directory, name)
    if not path.is_dir():
        raise DatasetError(f"no dataset {name!r} in {directory}")
    return path


def _int(value: object, what: str) -> int:
    if isinstance(value, bool):
        raise DatasetError(f"{what} is not an integer")
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise DatasetError(f"{what} is not an integer") from None


def load_manifest(path: Path) -> Manifest:
    try:
        raw = json.loads((path / MANIFEST).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise DatasetError(f"{path.name}: no {MANIFEST}") from None
    except (OSError, ValueError) as e:
        raise DatasetError(f"{path.name}: {MANIFEST} unreadable ({e})") from None
    if not isinstance(raw, dict) or raw.get("format") != FORMAT:
        raise DatasetError(f"{path.name}: not a {FORMAT} manifest")
    version = _int(raw.get("format_version"), "format_version")
    if version != FORMAT_VERSION:
        raise DatasetError(f"{path.name}: format_version {version}, this stowaway reads {FORMAT_VERSION}")
    if raw.get("name") != path.name:
        raise DatasetError(f"{path.name}: manifest name {raw.get('name')!r} differs from the directory")
    start = _int(raw.get("start_unix_nano"), "start_unix_nano")
    end = _int(raw.get("end_unix_nano"), "end_unix_nano")
    if not 0 <= start <= end:
        raise DatasetError(f"{path.name}: start_unix_nano after end_unix_nano")
    matches = raw.get("matches", [])
    if not isinstance(matches, list) or not all(
        isinstance(m, dict) and isinstance(m.get("game_id"), str) for m in matches
    ):
        raise DatasetError(f"{path.name}: matches must be a list of objects with a game_id")
    for signal, file in SIGNAL_FILES.items():
        if not (path / file).is_file():
            raise DatasetError(f"{path.name}: no {file} ({signal})")
    return Manifest(path.name, start, end, tuple(m["game_id"] for m in matches if m["game_id"]), raw)


def items(signal: str, request: dict) -> Iterator[tuple[dict, dict]]:
    """(resource, item) per span, metric or log record of a request."""
    top, scope_key, item_key = _LAYOUT[signal]
    for resource_block in request.get(top) or []:
        resource = resource_block.setdefault("resource", {})
        for scope_block in resource_block.get(scope_key) or []:
            for item in scope_block.get(item_key) or []:
                yield resource, item


def data_points(metric: dict) -> Iterator[dict]:
    for kind in _METRIC_TYPES:
        body = metric.get(kind)
        if isinstance(body, dict):
            yield from body.get("dataPoints") or []


def _item_times(signal: str, item: dict) -> tuple[list[int], list[int]]:
    """(starts, ends) of one item; a zero time is no time."""
    if signal == "traces":
        start = _int(item.get("startTimeUnixNano", 0), "startTimeUnixNano")
        end = _int(item.get("endTimeUnixNano", 0), "endTimeUnixNano")
        return [start] if start else [], [end] if end else []
    if signal == "metrics":
        times = [t for p in data_points(item) if (t := _int(p.get("timeUnixNano", 0), "timeUnixNano"))]
        return times, times
    time = _int(item.get("timeUnixNano", 0), "timeUnixNano") or _int(
        item.get("observedTimeUnixNano", 0), "observedTimeUnixNano"
    )
    return ([time], [time]) if time else ([], [])


def bounds(signal: str, request: dict) -> tuple[int, int] | None:
    """The earliest and latest time of a request: span start and end, data point time, log time."""
    starts: list[int] = []
    ends: list[int] = []
    for _, item in items(signal, request):
        item_starts, item_ends = _item_times(signal, item)
        starts += item_starts
        ends += item_ends
    if not starts and not ends:
        return None
    return min(starts or ends), max(ends or starts)


def lines(file: Path) -> Iterator[tuple[int, str]]:
    """(number, line), refusing a line longer than MAX_LINE_CHARS before it is read whole (UC-107 BR-001)."""
    with file.open(encoding="utf-8") as handle:
        number = 0
        while line := handle.readline(MAX_LINE_CHARS + 1):
            number += 1
            if len(line) > MAX_LINE_CHARS:
                raise DatasetError(f"{file.name}:{number}: longer than {MAX_LINE_CHARS} characters")
            yield number, line


def parse_request(file: Path, number: int, line: str) -> dict:
    try:
        request = json.loads(line)
    except ValueError:
        raise DatasetError(f"{file.name}:{number}: not JSON") from None
    if not isinstance(request, dict):
        raise DatasetError(f"{file.name}:{number}: not an OTLP request")
    return request


def read_requests(path: Path, signal: str) -> Iterator[tuple[int, dict]]:
    """(due time, request) per line, read one line at a time (UC-107 BR-004, BR-005)."""
    file = path / SIGNAL_FILES[signal]
    for number, line in lines(file):
        if line.strip():
            request = parse_request(file, number, line)
            span = bounds(signal, request)
            yield (span[1] if span else 0), request


def merged(path: Path) -> Iterator[tuple[int, str, dict]]:
    """Every request of the dataset by due time; ties keep the signal order."""
    streams = [_tagged(path, order, signal) for order, signal in enumerate(SIGNALS)]
    for due, _, signal, request in heapq.merge(*streams, key=lambda entry: (entry[0], entry[1])):
        yield due, signal, request


def _tagged(path: Path, order: int, signal: str) -> Iterator[tuple[int, int, str, dict]]:
    for due, request in read_requests(path, signal):
        yield due, order, signal, request


def _set_attr(attributes: list, key: str, value: dict) -> None:
    attributes[:] = [a for a in attributes if a.get("key") != key]
    attributes.append({"key": key, "value": value})


class Rewriter:
    """One replay run: shifts time, rewrites ids and match ids, marks every resource (UC-107 BR-002, BR-003)."""

    def __init__(self, manifest: Manifest, run_id: str, offset_ns: int) -> None:
        if not re.fullmatch(r"[0-9a-f]{8}", run_id):
            raise ValueError("run id must be 8 hex digits")
        self.dataset = manifest.name
        self.run_id = run_id
        self.offset_ns = offset_ns
        self._key = bytes.fromhex(run_id)
        ids = sorted({m for m in manifest.match_ids if m}, key=len, reverse=True)
        self._matches = re.compile(r"(?<![\w-])(" + "|".join(map(re.escape, ids)) + r")(?![\w-])") if ids else None

    def id(self, value: str | None) -> str | None:
        if not value or not value.strip("0"):
            return value
        try:
            raw = bytes.fromhex(value)
        except ValueError:
            raise DatasetError(f"not a hex id: {value!r}") from None
        return hashlib.blake2b(raw, key=self._key, digest_size=len(raw)).hexdigest()

    def game_ids(self, value: str) -> str:
        """Every manifest match id that stands as a whole token in ``value`` gets the run suffix."""
        if self._matches is None:
            return value
        return self._matches.sub(lambda m: f"{m.group(1)}-{self.run_id}", value)

    def _time(self, holder: dict, key: str) -> None:
        if key in holder:
            value = _int(holder[key], key)
            holder[key] = str(value + self.offset_ns) if value else "0"

    def _ids(self, holder: dict, *keys: str) -> None:
        for key in keys:
            if key in holder:
                holder[key] = self.id(holder[key])

    def _any(self, value: dict) -> None:
        """An OTLP AnyValue, at any depth of arrays and key-value lists."""
        if isinstance(value.get("stringValue"), str):
            value["stringValue"] = self.game_ids(value["stringValue"])
        for inner in (value.get("arrayValue") or {}).get("values") or []:
            self._any(inner)
        self._attrs((value.get("kvlistValue") or {}).get("values"))

    def _attrs(self, attributes: list | None) -> None:
        for attribute in attributes or []:
            self._any(attribute.get("value") or {})

    def _resource(self, resource: dict) -> None:
        attributes = resource.setdefault("attributes", [])
        self._attrs(attributes)
        for attribute in attributes:
            value = attribute.get("value") or {}
            if attribute.get("key") == INSTANCE_ATTR and isinstance(value.get("stringValue"), str):
                value["stringValue"] = f"{value['stringValue']}-{self.run_id}"
        _set_attr(attributes, SYNTHETIC_ATTR, {"boolValue": True})
        _set_attr(attributes, DATASET_ATTR, {"stringValue": self.dataset})
        _set_attr(attributes, RUN_ATTR, {"stringValue": self.run_id})

    def _span(self, span: dict) -> None:
        self._ids(span, "traceId", "spanId", "parentSpanId")
        self._time(span, "startTimeUnixNano")
        self._time(span, "endTimeUnixNano")
        self._attrs(span.get("attributes"))
        for event in span.get("events") or []:
            self._time(event, "timeUnixNano")
            self._attrs(event.get("attributes"))
        for link in span.get("links") or []:
            self._ids(link, "traceId", "spanId")
            self._attrs(link.get("attributes"))

    def _metric(self, metric: dict) -> None:
        for point in data_points(metric):
            self._time(point, "startTimeUnixNano")
            self._time(point, "timeUnixNano")
            self._attrs(point.get("attributes"))
            for exemplar in point.get("exemplars") or []:
                self._time(exemplar, "timeUnixNano")
                self._ids(exemplar, "traceId", "spanId")
                self._attrs(exemplar.get("filteredAttributes"))

    def _log(self, record: dict) -> None:
        self._time(record, "timeUnixNano")
        self._time(record, "observedTimeUnixNano")
        self._ids(record, "traceId", "spanId")
        self._attrs(record.get("attributes"))
        if isinstance(record.get("body"), dict):
            self._any(record["body"])

    def rewrite(self, signal: str, request: dict) -> int:
        """Rewrites ``request`` in place; returns its span, data point or log record count."""
        handle = {"traces": self._span, "metrics": self._metric, "logs": self._log}[signal]
        count = 0
        for _, item in items(signal, request):
            handle(item)
            count += sum(1 for _ in data_points(item)) if signal == "metrics" else 1
        for block in request.get(_LAYOUT[signal][0]) or []:
            self._resource(block.setdefault("resource", {}))
        return count
