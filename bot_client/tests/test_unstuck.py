'''
The decision loops after the unstuck routine: a robot that hasn't moved for 2 s while the bot
keeps choosing one direction gets a wiggle (n, s, e, w, then x), and the bot then sends its
choice again, since the robot was last told something else (x, or the wiggle direction it got
free on).

    uv run python -m unittest tests.test_unstuck
'''

import asyncio
import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import low_level  # noqa: E402
from gameState import Directions, GameModes, GameState  # noqa: E402

HAVE_DQN = all(importlib.util.find_spec(m) for m in ('torch', 'pacbot_rl_models'))


class Robot:
	'''A connected robot socket: records the characters sent, and can get free on one of them'''

	def __init__(self, state: GameState, free_on: str | None = None) -> None:
		self.state, self.free_on, self.sent = state, free_on, []

	def sendall(self, data: bytes) -> None:
		char = data.decode().strip()
		self.sent.append(char)
		if char == self.free_on and len(self.sent) > 1:  # (a wiggle, not the first move)
			self.state.pacmanLoc.col += 1
			self.free_on = None  # (and stuck again in its new cell, too soon for another wiggle)


class StuckState(GameState):
	'''Connected for `rounds` decisions, a server tick apart, with the queued moves sent on'''

	def __init__(self, rounds: int) -> None:
		super().__init__()
		self.rounds = rounds
		self.gameMode = GameModes.CHASE
		self.pacmanLoc.row, self.pacmanLoc.col = 5, 1

	def isConnected(self) -> bool:
		self.writeServerBuf.clear()  # (the client sends these to the server)
		self.currTicks += 1
		self.rounds -= 1
		return self.rounds >= 0


class Clock:
	'''Each decision 0.5 s after the last'''

	def __init__(self) -> None:
		self.now = 0.0

	def __call__(self) -> float:
		self.now += 0.5
		return self.now


async def no_wait(_seconds: float) -> None:
	return None


class UnstuckLoopTests:
	'''Shared by the A* and RL loops: make_module(state) builds the module choosing RIGHT always'''

	def run_loop(self, free_on: str | None, rounds: int = 8) -> list[str]:
		state = StuckState(rounds)
		module = self.make_module(state)
		robot = Robot(state, free_on)
		with patch.object(low_level, 's', robot), patch.object(low_level, 'connected', True), \
		     patch.object(low_level, 'on_send', None), patch.object(low_level.asyncio, 'sleep', no_wait), \
		     patch.object(self.module_under_test, 'time', Clock()):
			asyncio.run(module.decisionLoop())
		return robot.sent

	def test_the_choice_is_sent_again_after_the_whole_wiggle(self):
		# The robot never moves: one wiggle (unstuck_triggered stays set at that cell), then the choice
		self.assertEqual(self.run_loop(free_on=None), ['e', 'n', 's', 'e', 'w', 'x', 'e'])

	def test_the_choice_is_sent_again_after_getting_free(self):
		# Free on the wiggle's first move (n): the robot would keep driving north without it
		self.assertEqual(self.run_loop(free_on='n'), ['e', 'n', 'e'])


class AStarLoopTests(UnstuckLoopTests, unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		import decisionModule
		cls.module_under_test = decisionModule

	def make_module(self, state):
		module = self.module_under_test.DecisionModule.__new__(self.module_under_test.DecisionModule)
		module.state, module.force_no_bot, module.log, module.targetPos = state, False, False, None
		module.get_direction = lambda: Directions.RIGHT
		return module


@unittest.skipUnless(HAVE_DQN, 'needs --extra dqn')
class RLLoopTests(UnstuckLoopTests, unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		import dqn_module
		cls.module_under_test = dqn_module

	def make_module(self, state):
		module = self.module_under_test.DQNDecisionModule.__new__(self.module_under_test.DQNDecisionModule)
		module.state, module.force_no_bot, module.log, module.live_latency = state, False, False, False
		module._choose = lambda: Directions.RIGHT
		return module


if __name__ == '__main__':
	unittest.main()
