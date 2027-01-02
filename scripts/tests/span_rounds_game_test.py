"""Tests of scripts/span_rounds_game.py against a fake stack (UC-103 BR-008, #2574).

Run by test-span-rounds.sh with a bare python3: grpc and the generated protos are stand-ins
(``setdefault``: with the real modules imported first, the requests are the real messages).
"""

import asyncio
import contextlib
import importlib.util
import io
import os
import signal
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest import mock


def module(name, **values):
    made = types.ModuleType(name)
    vars(made).update(values)
    return sys.modules.setdefault(name, made)


class Channel(contextlib.nullcontext):
    def __init__(self, _addr):
        super().__init__()


RPC_ERROR = type("RpcError", (Exception,), {})
module("grpc", RpcError=RPC_ERROR, aio=Obj(insecure_channel=Channel))
requests = {
    "controller_manager_mock": "AddControllers List RemoveController Death",
    "game_coordinator": "StreamEvents GetGameState ForceEndGame",
    "menu": "ProcessInput",
}
proto = module("proto")
for service, names in requests.items():
    for suffix in ("pb2", "pb2_grpc"):
        name = f"{service}_{suffix}"
        made = module(f"proto.{name}", **{f"{n}Request": Obj for n in names.split()})
        setattr(proto, name, made)
if not hasattr(proto.game_coordinator_pb2, "RUNNING"):
    vars(proto.game_coordinator_pb2).update(IDLE=0, STARTING=1, RUNNING=2)
    button = type("ButtonRequest", (Obj,), {"Button": Obj(MOVE=1, TRIGGER=0)})
    proto.controller_manager_mock_pb2.ButtonRequest = button

SCRIPT = Path(__file__).parents[1] / "span_rounds_game.py"
spec = importlib.util.spec_from_file_location("span_rounds_game", SCRIPT)
script = importlib.util.module_from_spec(spec)
spec.loader.exec_module(script)


class Call:
    """The event stream of the coordinator."""

    def __init__(self, events):
        self.events = events

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.events.get()

    def cancel(self):
        pass


class FakeStack:
    """Controller manager, menu and coordinator: a player dies at the ``hits``-th simulated death."""

    def __init__(self, hits=lambda index: 1, other_game=(), rejects=False):
        self.hits, self.rejects = hits, rejects
        self.mocks = {"foreign": ""}  # serial -> tag
        self.game_id, self.alive = ("other", dict.fromkeys(other_game, True))
        self.running = bool(other_game)
        self.deaths, self.forced = {}, []
        self.events = asyncio.Queue()
        self.on_start = lambda: None
        self.misses_start = False

    async def AddControllers(self, request, **_):
        serials = [f"mock{i}" for i in range(request.count)]
        self.mocks.update(dict.fromkeys(serials, getattr(request, "tag", "")))
        return Obj(success=True, error="", serials=serials)

    async def ListMockControllers(self, _request, **_):
        return Obj(controllers=[Obj(serial=s, tag=t) for s, t in self.mocks.items()])

    async def RemoveController(self, request, **_):
        return Obj(success=self.mocks.pop(request.serial, None) is not None, error="")

    async def SimulateButton(self, _request, **_):
        return Obj(success=True)

    async def SimulateDeath(self, request, **_):
        serial = request.serial
        self.deaths[serial] = self.deaths.get(serial, 0) + 1
        if self.deaths[serial] >= self.hits(int(serial.removeprefix("mock"))):
            self.alive[serial] = False
        if self.running and sum(self.alive.values()) == 1:
            self.end("game_ended")
        return Obj(success=True)

    async def ProcessInput(self, request, **_):
        if request.data["command"] == "start_game":
            if self.rejects:
                return Obj(success=False, error="game active")
            self.game_id, self.running = "ours", True
            self.alive = {s: True for s in self.mocks if s != "foreign"}
            if not self.misses_start:
                self.events.put_nowait(Obj(event_type="game_started", game_id="ours"))
            self.on_start()
        return Obj(success=True, error="")

    def StreamGameEvents(self, _request):
        return Call(self.events)

    async def GetGameState(self, request, **_):
        known = request.game_id in ("", self.game_id)
        players = [Obj(serial=s, alive=a) for s, a in self.alive.items()]
        state = 2 if self.running else 0
        return Obj(
            success=known,
            game_info=Obj(game_id=self.game_id, state=state, players=players),
        )

    async def ForceEndGame(self, request, **_):
        self.forced.append(request.game_id)
        self.end("game_force_ended")
        return Obj(success=True, error="")

    def end(self, event_type):
        self.running = False
        self.events.put_nowait(Obj(event_type=event_type, game_id=self.game_id))


class SpanRoundsGame(unittest.IsolatedAsyncioTestCase):
    async def play(self, stack, hold=0.01, end_timeout=0.3):
        fast = {
            n: 0.001
            for n in ("BUTTON_S", "KILL_EVERY_S", "SETTLE_S", "FIND_EVERY_S")
            if hasattr(script, n)
        }
        with (
            mock.patch.multiple(script, **fast),
            mock.patch.object(
                script.mock_grpc,
                "MockControllerServiceStub",
                lambda _: stack,
                create=True,
            ),
            mock.patch.object(
                script.game_grpc,
                "GameCoordinatorServiceStub",
                lambda _: stack,
                create=True,
            ),
            mock.patch.object(
                script.menu_pb2_grpc, "MenuServiceStub", lambda _: stack, create=True
            ),
            mock.patch.object(script.grpc.aio, "insecure_channel", Channel),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            return await asyncio.wait_for(script.play(8, hold, end_timeout), 5)

    def assert_clean(self, stack, forced):
        self.assertEqual(stack.forced, forced)
        self.assertEqual(list(stack.mocks), ["foreign"])

    async def test_kill_is_repeated_for_the_players_still_alive(self):
        stack = FakeStack(hits=lambda index: 1 if index < 3 else 3)
        result = await self.play(stack)
        self.assertEqual((result["outcome"], result["game_id"]), ("game_ended", "ours"))
        self.assertEqual(stack.deaths, {"mock1": 1, "mock2": 1} | {f"mock{i}": 3 for i in range(3, 8)})  # fmt: skip
        self.assert_clean(stack, [])

    async def test_a_game_that_does_not_end_is_bounded_and_ended(self):
        stack = FakeStack(hits=lambda _: 10**9)
        result = await self.play(stack)
        self.assertEqual(result["outcome"], "timeout")
        self.assert_clean(stack, ["ours"])

    async def test_a_game_whose_start_event_was_missed_is_found_and_ended(self):
        stack = FakeStack()
        stack.misses_start = True
        with mock.patch.object(script, "START_TIMEOUT_S", 0.05):
            result = await self.play(stack)
        self.assertEqual(result["outcome"], "timeout")
        self.assert_clean(stack, ["ours"])

    async def test_a_signal_ends_the_game_and_removes_the_controllers(self):
        for signum in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signum):
                stack = FakeStack()
                stack.on_start = lambda signum=signum: (
                    asyncio.get_running_loop().call_later(
                        0.05, os.kill, os.getpid(), signum
                    )
                )
                with self.assertRaises(script.RoundError):
                    await self.play(stack, hold=60)
                self.assert_clean(stack, ["ours"])

    async def test_somebody_elses_game_is_never_ended(self):
        for players in (["real1", "real2"], ["real1", "mock1"]):
            with self.subTest(players):
                stack = FakeStack(other_game=players, rejects=True)
                with self.assertRaises(script.RoundError):
                    await self.play(stack)
                self.assertTrue(stack.running)
                self.assert_clean(stack, [])


if __name__ == "__main__":
    unittest.main()
