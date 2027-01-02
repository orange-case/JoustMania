"""Play one mock game for a "How deep can you go?" round (UC-103 BR-008, #2574).

Runs INSIDE a one-off stowaway container (``scripts/span-rounds.sh`` mounts it): adds mock
controllers, starts a JoustFFA game through the menu like the pad's start (stowaway follows only
the primary game, so a headless start would get no padding), holds it ``--hold`` seconds so the
padding can reach its target, then kills all but one player so the game ends normally (a
force-ended game takes no span count, UC-103 A1). One simulated death is only a warning for some
players at a high sensitivity and a fast music tempo, so the kill is repeated for the players still
alive until the game has ended, for at most ``--end-timeout`` seconds.

However it ends (also on a timeout, SIGINT or SIGTERM), it ends its own game if that still runs and
removes the mock controllers it added. Prints one JSON line.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import sys
import uuid

import grpc

from proto import controller_manager_mock_pb2 as mock_pb2
from proto import controller_manager_mock_pb2_grpc as mock_grpc
from proto import game_coordinator_pb2 as game_pb2
from proto import game_coordinator_pb2_grpc as game_grpc
from proto import menu_pb2, menu_pb2_grpc

END_EVENTS = ("game_ended", "game_force_ended", "game_error", "game_start_error")
START_TIMEOUT_S = 60.0  # from the accepted start to game_started
BUTTON_S = 0.05  # between a press and its release
KILL_EVERY_S = 3.0
SETTLE_S = 3.0  # the menu restores its lobby before the controllers go
FIND_TRIES = 10  # a start that was just asked for may not have a game yet
FIND_EVERY_S = 0.5
RPC_TIMEOUT_S = 5.0
FORCE_END_TIMEOUT_S = 15.0


class RoundError(Exception):
    """The round could not be played."""


def note(text: str) -> None:
    print(f"span_rounds_game.py: {text}", file=sys.stderr)


class Round:
    def __init__(self, mock, game, menu) -> None:
        self.mock, self.game, self.menu = mock, game, menu
        self.tag = (
            f"span-rounds-{uuid.uuid4().hex[:8]}"  # finds our mock controllers again
        )
        self.serials: list[str] = []
        self.game_id = ""
        self.start_asked = self.start_accepted = self.ended = False

    async def _press(self, serial: str, button: int) -> None:
        for pressed in (True, False):
            await self.mock.SimulateButton(
                mock_pb2.ButtonRequest(serial=serial, button=button, pressed=pressed)
            )
            await asyncio.sleep(BUTTON_S)

    async def _command(self, **data: str):
        return await self.menu.ProcessInput(
            menu_pb2.ProcessInputRequest(input_type="web_command", data=data)
        )

    async def play(self, players: int, hold: float, end_timeout: float) -> dict:
        added = await self.mock.AddControllers(
            mock_pb2.AddControllersRequest(count=players, tag=self.tag)
        )
        if not added.success:
            raise RoundError(f"AddControllers failed: {added.error}")
        self.serials = list(added.serials)

        events = self.game.StreamGameEvents(game_pb2.StreamEventsRequest())
        killer: asyncio.Task | None = None
        outcome = "timeout"
        try:
            for serial in self.serials:
                await self._press(serial, mock_pb2.ButtonRequest.Button.MOVE)
            await self._command(command="select_game", game_name="JoustFFA")
            self.start_asked = (
                True  # from the first trigger on: ready players can start a game
            )
            for serial in self.serials:
                await self._press(serial, mock_pb2.ButtonRequest.Button.TRIGGER)
            started = await self._command(command="start_game")
            if not started.success:
                raise RoundError(f"start_game was rejected: {started.error}")
            self.start_accepted = True

            async with asyncio.timeout(START_TIMEOUT_S) as bound:
                async for event in events:
                    if event.event_type == "game_started" and killer is None:
                        self.game_id = event.game_id
                        bound.reschedule(
                            asyncio.get_running_loop().time() + hold + end_timeout
                        )
                        killer = asyncio.create_task(self._kill_until_cancelled(hold))
                    if event.event_type in END_EVENTS and killer is not None:
                        outcome = event.event_type
                        self.ended = True
                        break
        except TimeoutError:
            pass
        finally:
            if killer:
                killer.cancel()
            events.cancel()
        return {
            "game_id": self.game_id,
            "outcome": outcome,
            "players": players,
            "held_s": round(hold),
        }

    async def _kill_until_cancelled(self, hold: float) -> None:
        """Kill every player still alive but one, again and again."""
        await asyncio.sleep(hold)
        while True:
            try:
                state = await self._state(self.game_id)
                alive = {p.serial for p in state.game_info.players if p.alive}
                for serial in [s for s in self.serials if s in alive][1:]:
                    await self.mock.SimulateDeath(
                        mock_pb2.DeathRequest(serial=serial), timeout=RPC_TIMEOUT_S
                    )
            except grpc.RpcError as e:
                note(f"kill failed, trying again: {e!r}")
            await asyncio.sleep(KILL_EVERY_S)

    async def _state(self, game_id: str):
        return await self.game.GetGameState(
            game_pb2.GetGameStateRequest(game_id=game_id), timeout=RPC_TIMEOUT_S
        )

    async def _own_live_game(self) -> str:
        """The id of our game while it runs, else "". Without a known id it looks at the primary game."""
        state = await self._state(self.game_id)
        info = state.game_info
        if not state.success or info.state not in (game_pb2.STARTING, game_pb2.RUNNING):
            return ""
        playing = {p.serial for p in info.players}
        ours = playing & set(self.serials)
        # Without an accepted start only a game of nobody but our controllers is ours.
        return info.game_id if ours and (self.start_accepted or ours == playing) else ""

    async def _end_own_game(self) -> None:
        for _ in range(FIND_TRIES):
            if game_id := await self._own_live_game():
                reply = await self.game.ForceEndGame(
                    game_pb2.ForceEndGameRequest(
                        reason="span-rounds cleanup", game_id=game_id
                    ),
                    timeout=FORCE_END_TIMEOUT_S,
                )
                note(
                    f"game {game_id} still ran: "
                    + ("force-ended" if reply.success else f"not ended: {reply.error}")
                )
                return
            if self.game_id:
                return
            await asyncio.sleep(FIND_EVERY_S)

    async def cleanup(self) -> None:
        if self.start_asked and not self.ended:
            try:
                await self._end_own_game()
            except grpc.RpcError as e:
                note(f"could not end the game {self.game_id}: {e!r}")
        await asyncio.sleep(SETTLE_S)
        try:
            listed = await self.mock.ListMockControllers(
                mock_pb2.ListRequest(), timeout=RPC_TIMEOUT_S
            )
            for serial in [c.serial for c in listed.controllers if c.tag == self.tag]:
                reply = await self.mock.RemoveController(
                    mock_pb2.RemoveControllerRequest(serial=serial),
                    timeout=RPC_TIMEOUT_S,
                )
                if not reply.success:
                    note(f"mock controller {serial} not removed: {reply.error}")
        except grpc.RpcError as e:
            note(f"could not remove the mock controllers tagged {self.tag}: {e!r}")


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
        this = Round(
            mock_grpc.MockControllerServiceStub(mock_ch),
            game_grpc.GameCoordinatorServiceStub(game_ch),
            menu_pb2_grpc.MenuServiceStub(menu_ch),
        )
        # A signal cancels the game only: once it is over, the cleanup runs to its end.
        playing = asyncio.create_task(this.play(players, hold, end_timeout))
        for signum in (signal.SIGINT, signal.SIGTERM):
            asyncio.get_running_loop().add_signal_handler(signum, playing.cancel)
        try:
            await asyncio.wait({playing})
            if playing.cancelled():
                raise RoundError("interrupted")
            return playing.result()
        finally:
            await this.cleanup()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--players", type=int, default=8)
    parser.add_argument(
        "--hold",
        type=float,
        default=110.0,
        help="seconds the game runs before it is ended",
    )
    parser.add_argument(
        "--end-timeout",
        type=float,
        default=60.0,
        help="seconds the kill is repeated before the game counts as timed out",
    )
    args = parser.parse_args()
    try:
        print(json.dumps(asyncio.run(play(args.players, args.hold, args.end_timeout))))
    except RoundError as e:
        sys.exit(f"span_rounds_game.py: {e}")


if __name__ == "__main__":
    main()
