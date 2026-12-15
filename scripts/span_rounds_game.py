"""Play one mock game for a "How deep can you go?" round (UC-103 BR-008, #2574).

Runs INSIDE the stowaway container (``scripts/span-rounds.sh`` copies it in): adds mock
controllers, starts a JoustFFA game through the menu like the pad's start (stowaway follows only
the primary game, so a headless start would get no padding), holds it ``--hold`` seconds so the
padding can reach its target, then kills all but one player so the game ends normally (a
force-ended game takes no span count, UC-103 A1). Prints one JSON line.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os

import grpc

from proto import controller_manager_mock_pb2 as mock_pb2
from proto import controller_manager_mock_pb2_grpc as mock_grpc
from proto import game_coordinator_pb2 as game_pb2
from proto import game_coordinator_pb2_grpc as game_grpc
from proto import menu_pb2, menu_pb2_grpc

END_EVENTS = ("game_ended", "game_force_ended", "game_error", "game_start_error")


async def _press(mock, serial: str, button: int) -> None:
    for pressed in (True, False):
        await mock.SimulateButton(
            mock_pb2.ButtonRequest(serial=serial, button=button, pressed=pressed)
        )
        await asyncio.sleep(0.05)


async def play(players: int, hold: float, end_timeout: float) -> dict:
    def addr(env: str, default: str) -> str:
        return os.getenv(env, default)

    game_addr = f"{addr('GAME_COORDINATOR_HOST', 'game-coordinator')}:{addr('GAME_COORDINATOR_PORT', '50053')}"
    menu_addr = f"{addr('MENU_HOST', 'menu')}:{addr('MENU_PORT', '50054')}"
    async with (
        grpc.aio.insecure_channel(
            addr("MOCK_CONTROLLER_ADDR", "controller-manager:50062")
        ) as mock_ch,
        grpc.aio.insecure_channel(game_addr) as game_ch,
        grpc.aio.insecure_channel(menu_addr) as menu_ch,
    ):
        mock = mock_grpc.MockControllerServiceStub(mock_ch)
        game = game_grpc.GameCoordinatorServiceStub(game_ch)
        menu = menu_pb2_grpc.MenuServiceStub(menu_ch)

        added = await mock.AddControllers(mock_pb2.AddControllersRequest(count=players))
        if not added.success:
            raise SystemExit(f"AddControllers failed: {added.error}")
        serials = list(added.serials)

        events = game.StreamGameEvents(game_pb2.StreamEventsRequest())
        for serial in serials:
            await _press(mock, serial, mock_pb2.ButtonRequest.Button.MOVE)
        await menu.ProcessInput(
            menu_pb2.ProcessInputRequest(
                input_type="web_command",
                data={"command": "select_game", "game_name": "JoustFFA"},
            )
        )
        for serial in serials:
            await _press(mock, serial, mock_pb2.ButtonRequest.Button.TRIGGER)
        started = await menu.ProcessInput(
            menu_pb2.ProcessInputRequest(
                input_type="web_command", data={"command": "start_game"}
            )
        )
        if not started.success:
            raise SystemExit("start_game was rejected")

        result = {
            "game_id": "",
            "outcome": "timeout",
            "players": players,
            "held_s": round(hold),
        }
        killer: asyncio.Task | None = None

        async def kill_all_but_one() -> None:
            await asyncio.sleep(hold)
            for serial in serials[1:]:
                await mock.SimulateDeath(mock_pb2.DeathRequest(serial=serial))

        async def follow() -> None:
            nonlocal killer
            async for event in events:
                if event.event_type == "game_started" and killer is None:
                    result["game_id"] = event.game_id
                    killer = asyncio.create_task(kill_all_but_one())
                if event.event_type in END_EVENTS and killer is not None:
                    result["outcome"] = event.event_type
                    return

        try:
            await asyncio.wait_for(follow(), timeout=hold + end_timeout + 60)
        except TimeoutError:
            pass
        finally:
            if killer:
                killer.cancel()
            events.cancel()
        return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--players", type=int, default=8)
    parser.add_argument(
        "--hold",
        type=float,
        default=110.0,
        help="seconds the game runs before it is ended",
    )
    parser.add_argument("--end-timeout", type=float, default=60.0)
    args = parser.parse_args()
    print(json.dumps(asyncio.run(play(args.players, args.hold, args.end_timeout))))


if __name__ == "__main__":
    main()
