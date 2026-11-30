"""The command line and the container entry (UC-106 BR-007, BR-008, BR-010).

``stowaway run [--challenge NAME] ...`` generates the load; ``stowaway uplink-proxy`` runs the uplink proxy.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import math
import os
import signal
import sys

from services.stowaway.config import CHALLENGES, MODES, Overrides, Settings, SettingsSource
from services.stowaway.uplink import MAX_CUT_S

logger = logging.getLogger("stowaway")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="stowaway", description="Synthetic load of the Orange Case (UC-106).")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="generate the load; flags decide what a missing option does")
    run.add_argument("--challenge", choices=CHALLENGES, help="overrides stowaway.challenge")
    run.add_argument("--mode", choices=MODES, help="overrides stowaway.mode")
    run.add_argument("--intensity", type=float, help="overrides stowaway.intensity (clamped to the ceiling)")
    run.add_argument("--span-target", type=int, help="overrides stowaway.span_target")
    run.add_argument(
        "--outage-s",
        type=_outage_seconds,
        default=None,
        help=f"length of a hostile-wifi uplink cut in seconds (1 to {MAX_CUT_S:g}, default 300)",
    )
    run.add_argument(
        "--skew-offset-s", type=_finite, help="clock-skew: clock offset in seconds (0 to 86400, default 2)"
    )
    run.add_argument("--skew-rate", type=_finite, help="clock-skew: clock drift in s per s (0 to 1, default 0.01)")
    run.add_argument("--endpoint", help="OTLP gRPC endpoint for development (default: the case's collector)")
    run.add_argument(
        "--no-flagd",
        action="store_true",
        help="development only, needs --endpoint: ignore flagd, the options apply and Ctrl-C is the kill switch",
    )
    sub.add_parser("uplink-proxy", help="the cuttable uplink of the hostile-wifi challenge (compose service uplink)")
    add_dataset_commands(sub)
    return parser


def add_dataset_commands(sub) -> None:
    """``replay`` and ``record`` (UC-107 BR-006, BR-007)."""
    from services.stowaway.replay import PACE_REALTIME, PACES

    replay = sub.add_parser("replay", help="re-send a reference dataset to the case's collector, shifted to now")
    replay.add_argument("--dataset", required=True, help="dataset name (a directory in the dataset directory)")
    replay.add_argument("--pace", choices=PACES, default=PACE_REALTIME, help="realtime (default) or burst")
    replay.add_argument("--dataset-dir", help="default: STOWAWAY_DATASET_DIR, else the image's datasets")
    replay.add_argument("--endpoint", help="OTLP/HTTP endpoint for development (default: the case's collector)")
    replay.add_argument(
        "--no-flagd",
        action="store_true",
        help="development only, needs --endpoint: no kill switch flag and no match check; Ctrl-C stops",
    )
    record = sub.add_parser("record", help="write what the collector's record exporter sends as a dataset")
    record.add_argument("--dataset", required=True, help="name of the new dataset")
    record.add_argument("--dataset-dir", help="default: STOWAWAY_DATASET_DIR, else the image's datasets")
    record.add_argument("--port", type=int, default=4318)
    record.add_argument("--flag", action="append", default=[], metavar="KEY=VALUE", help="a flag in effect (repeat)")
    record.add_argument("--backend", default=os.getenv("STOWAWAY_RECORD_BACKEND", ""), help="the agent's backend")
    record.add_argument("--model", default=os.getenv("STOWAWAY_RECORD_MODEL", ""), help="the agent's model")
    record.add_argument("--note", default=os.getenv("STOWAWAY_RECORD_NOTE", ""), help="free text for the manifest")


def _outage_seconds(value: str) -> float:
    seconds = float(value)
    if not 1 <= seconds <= MAX_CUT_S:
        raise argparse.ArgumentTypeError(f"must be between 1 and {MAX_CUT_S:g}")
    return seconds


def _finite(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise argparse.ArgumentTypeError("must be a finite number")
    return number


def parse(argv: list[str] | None = None) -> argparse.Namespace:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command in ("run", "replay") and args.no_flagd and not args.endpoint:
        parser.error("--no-flagd is only allowed with --endpoint (the case's kill switch is a flag)")
    if args.command == "record":
        flags = [*filter(None, os.getenv("STOWAWAY_RECORD_FLAGS", "").split(",")), *args.flag]
        if any("=" not in flag for flag in flags):
            parser.error("--flag and STOWAWAY_RECORD_FLAGS take KEY=VALUE")
        args.flags = {key: value for key, _, value in (flag.strip().partition("=") for flag in flags)}
    return args


def settings_source(args: argparse.Namespace) -> SettingsSource:
    overrides = Overrides(args.challenge, args.mode, args.intensity, args.span_target)
    if args.no_flagd:
        return SettingsSource(read=lambda: Settings(enabled=True), overrides=overrides)
    return SettingsSource(overrides=overrides)


async def run(args: argparse.Namespace) -> None:
    from lib.grpc_utils import create_channel
    from lib.otel_metrics import init_metrics
    from proto import controller_manager_mock_pb2_grpc, game_coordinator_pb2_grpc
    from services.stowaway.challenges import OUTAGE_S, build_generators
    from services.stowaway.runner import Stowaway
    from services.stowaway.synthetic import init_providers, otlp_metric_exporter

    tracer_provider, meter_provider = init_providers(args.endpoint)
    # The delivered count is unmarked, so it reaches VictoriaMetrics (telemetry.md §3.5).
    init_metrics(set_global=False)
    coordinator_addr = (
        f"{os.getenv('GAME_COORDINATOR_HOST', 'game-coordinator')}:{os.getenv('GAME_COORDINATOR_PORT', '50053')}"
    )
    mock_addr = os.getenv("MOCK_CONTROLLER_ADDR", "controller-manager:50062")
    coordinator_channel = create_channel(coordinator_addr, enable_tracing=False, enable_metrics=False)
    mock_channel = create_channel(mock_addr, enable_tracing=False, enable_metrics=False)
    stowaway = Stowaway(
        settings_source(args),
        game_coordinator_pb2_grpc.GameCoordinatorServiceStub(coordinator_channel),
        build_generators(
            bomb_exporter=lambda: otlp_metric_exporter(args.endpoint),
            uplink=uplink_control(),
            outage_s=args.outage_s or OUTAGE_S,
            skew_offset_s=args.skew_offset_s,
            skew_rate=args.skew_rate,
        ),
        mock=controller_manager_mock_pb2_grpc.MockControllerServiceStub(mock_channel),
    )
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    logger.info("stowaway started (coordinator %s, mock %s)", coordinator_addr, mock_addr)
    try:
        await stowaway.run(stop)
    finally:
        await coordinator_channel.close()
        await mock_channel.close()
        tracer_provider.shutdown()
        meter_provider.shutdown()
        logger.info("stowaway stopped")


def uplink_control():
    """The control API of the uplink proxy, set by docker-compose.hostile-wifi.yml (UC-106 BR-009)."""
    from services.stowaway.uplink import UplinkControl

    url = os.getenv("STOWAWAY_UPLINK_CONTROL", "").strip()
    return UplinkControl(url) if url else None


async def uplink_proxy() -> None:
    from services.stowaway.uplink import run_proxy

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    await run_proxy(os.getenv("ORANGECASE_GATEWAY_HOST", ""), stop)


async def replay(args: argparse.Namespace) -> int:
    from services.stowaway.dataset import DatasetError, resolve
    from services.stowaway.replay import (
        EXIT_CODES,
        INVALID,
        Replay,
        dataset_dir,
        log_report,
        post_otlp,
        replay_endpoint,
    )

    try:
        path = resolve(dataset_dir(args.dataset_dir), args.dataset)
    except DatasetError as e:
        path, error = None, str(e)
    if path is None:
        logger.error("replay: %s", error)
        return EXIT_CODES[INVALID]
    endpoint = replay_endpoint(args.endpoint)
    channel = None
    real_match = None
    if not args.no_flagd:
        from lib.grpc_utils import create_channel
        from proto import game_coordinator_pb2_grpc
        from services.stowaway.players import real_match_running

        addr = f"{os.getenv('GAME_COORDINATOR_HOST', 'game-coordinator')}:{os.getenv('GAME_COORDINATOR_PORT', '50053')}"
        channel = create_channel(addr, enable_tracing=False, enable_metrics=False)
        coordinator = game_coordinator_pb2_grpc.GameCoordinatorServiceStub(channel)

        async def real_match() -> bool:
            return await real_match_running(coordinator)

    # --no-flagd: the kill switch reads on; Ctrl-C stops.
    settings = SettingsSource(read=lambda: Settings(enabled=True)) if args.no_flagd else SettingsSource()
    try:
        report = await Replay(
            path,
            settings,
            lambda signal_name, body: post_otlp(endpoint, signal_name, body),
            real_match,
            pace=args.pace,
        ).run()
    finally:
        if channel is not None:
            await channel.close()
    log_report(report)
    return report.exit_code


def record(args: argparse.Namespace) -> int:
    import threading

    from services.stowaway.dataset import DatasetError
    from services.stowaway.record import Recorder, serve
    from services.stowaway.replay import EXIT_CODES, INVALID, dataset_dir

    try:
        recorder = Recorder(
            dataset_dir(args.dataset_dir), args.dataset, args.flags, args.backend, args.model, args.note
        )
    except DatasetError as e:
        recorder, error = None, str(e)
    if recorder is None:
        logger.error("record: %s", error)
        return EXIT_CODES[INVALID]
    server = serve(recorder, port=args.port)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    stop.wait()
    server.shutdown()
    server.server_close()
    recorder.finish()
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    os.environ.setdefault("OTEL_SERVICE_NAME", "stowaway")
    args = parse(argv)
    if args.command == "replay":
        return asyncio.run(replay(args))
    if args.command == "record":
        return record(args)
    asyncio.run(uplink_proxy() if args.command == "uplink-proxy" else run(args))
    return 0


if __name__ == "__main__":
    sys.exit(main())
