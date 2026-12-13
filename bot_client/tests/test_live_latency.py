'''
The live delay estimate (speedLogger.LiveTiming) and --search-latency live: the bot measures how
late the robot carries out its moves from the spread of Pacman's move times, and its search
expects that delay.

    uv run --extra search --extra dqn python -m unittest tests.test_live_latency
'''

import asyncio
import contextlib
import importlib.util
import io
import random
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pacbotClient  # noqa: E402
from gameState import Directions, GameModes, GameState  # noqa: E402
from speedLogger import LiveTiming  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_live_speed import Walker  # noqa: E402

HAVE_DQN = all(importlib.util.find_spec(m) for m in ('torch', 'pacbot_rl_models', 'safetensors'))
try:
	import pacbot_rs
	HAVE_SEARCH = hasattr(pacbot_rs, 'gumbel_search') and hasattr(pacbot_rs.PacmanGym, 'latency_max')
except ImportError:
	HAVE_SEARCH = False


def late_moves(base: int, latency: int, n: int, seed: int = 0, waits: float = 0.0) -> list[int]:
	'''Ticks per cell: base plus a random 0 to latency, and now and then a wait (a second move's time)'''
	rng = random.Random(seed)
	out = []
	for _ in range(n):
		ticks = base + rng.randint(0, latency)
		if rng.random() < waits:
			ticks += base + rng.randint(0, latency)
		out.append(ticks)
	return out


class LiveTimingTests(unittest.TestCase):
	def test_no_delay_until_enough_moves_are_measured(self):
		timing = LiveTiming(default=8, timing_min_moves=12)
		walker = Walker(timing)
		walker.walk(late_moves(10, 6, 8))
		self.assertFalse(timing.timing_measured)
		self.assertEqual(timing.latency, 0)
		self.assertEqual(timing.base_ticks, timing.ticks_per_move)  # LiveSpeed's median meanwhile
		walker.walk(late_moves(10, 6, 10, seed=1))
		self.assertTrue(timing.timing_measured)

	def test_steady_moves_have_no_delay(self):
		timing = LiveTiming()
		Walker(timing).walk([9] * 30)
		self.assertEqual((timing.latency, timing.base_ticks), (0, 9))

	def test_recovers_the_base_speed_and_the_delay(self):
		errors = []
		for base in (6, 8, 12):
			for latency in (0, 1, 2, 4, 8, 12):
				for seed in range(10):
					timing = LiveTiming(low=4, high=18)
					Walker(timing).walk(late_moves(base, latency, 70, seed=seed))
					errors.append((abs(timing.latency - latency), abs(timing.base_ticks - base)))
		latency_errors = sorted(e for e, _ in errors)
		self.assertLess(sum(latency_errors) / len(errors), 1.0)
		self.assertLessEqual(latency_errors[int(0.9 * len(errors))], 2)  # 90% within 2 ticks
		self.assertLessEqual(max(latency_errors), 4)
		self.assertLess(sum(b for _, b in errors) / len(errors), 0.6)

	def test_the_odd_wait_barely_moves_it(self):
		timing = LiveTiming(low=4, high=18)
		Walker(timing).walk(late_moves(8, 4, 70, seed=5, waits=0.1))
		self.assertLessEqual(abs(timing.latency - 4), 3)

	def test_leaves_out_moves_the_bot_waited_in(self):
		timing = LiveTiming(low=4, high=18)
		walker = Walker(timing)
		walker.walk([8] * 10)
		measured = list(timing.history)
		self.assertEqual(set(measured), {8})
		# A wait of one choice, then on: only the move it was in is left out
		walker.walk([1])  # enters the cell
		timing.set_waiting(True)
		timing.set_waiting(False)
		walker.col -= 1
		walker.walk([23])
		walker.walk([8, 8])
		self.assertEqual(set(timing.history), {8})
		self.assertGreater(len(timing.history), len(measured))
		# Still told to wait on entering the next cells: they're left out too
		measured = list(timing.history)
		timing.set_waiting(True)
		walker.walk([30, 30])
		self.assertEqual(list(timing.history), measured)
		self.assertIn(30, timing.recent)  # (the median speed still counts them)

	def test_follows_a_change_and_is_capped(self):
		timing = LiveTiming(low=4, high=18, max_latency=16)
		walker = Walker(timing)
		walker.walk(late_moves(8, 2, 70))
		self.assertLessEqual(timing.latency, 4)
		walker.walk(late_moves(8, 10, 70, seed=1))  # the robot gets less reliable
		self.assertGreaterEqual(timing.latency, 7)
		walker.walk(late_moves(4, 40, 70, seed=2))
		self.assertEqual(timing.latency, 16)


@unittest.skipUnless(HAVE_SEARCH, 'needs --extra search (pacbot_rs with latency_max)')
class FromTheRustGameTests(unittest.TestCase):
	'''The Rust game the scoring plays, late by a known delay, broadcast state by state as the server would'''

	def test_measures_the_games_own_delay(self):
		for base, latency in ((8, 0), (8, 6), (6, 2), (10, 8)):
			with self.subTest(base=base, latency=latency):
				config = pacbot_rs.PacmanGymConfiguration({
					'random_start': False, 'random_ticks': True,  # (as curc-pacbot-rl utils.speed_configuration)
					'random_ticks_per_step_min': base, 'random_ticks_per_step_max': base})
				env = pacbot_rs.PacmanGym(config, seed=3)
				env.full_game = True
				env.latency_max = latency
				timing = LiveTiming(low=4, high=18)
				rng = random.Random(4)
				for _ in range(300):
					timing.observe(bytes(env.game_state_bytes()), wall_time=0.0)
					if env.is_done():
						break
					legal = [a for a, ok in enumerate(env.action_mask()) if ok and a != 0] or [0]
					env.step(rng.choice(legal))
				self.assertTrue(timing.timing_measured)
				self.assertLessEqual(abs(timing.latency - latency), 2, list(timing.history))
				self.assertLessEqual(abs(timing.base_ticks - base), 1.5)


@unittest.skipUnless(HAVE_SEARCH, 'needs --extra search (pacbot_rs with latency_max)')
class WaitsInTheRustGameTests(unittest.TestCase):
	def test_many_waits_dont_read_as_delay(self):
		'''Waits in about 1 move in 5: the estimate is as good as without them, once it knows of them'''
		for latency in (0, 2, 4, 8):
			told, untold = [], []
			for seed in range(6):
				for know, errors in ((True, told), (False, untold)):
					config = pacbot_rs.PacmanGymConfiguration({
						'random_start': False, 'random_ticks': True,
						'random_ticks_per_step_min': 8, 'random_ticks_per_step_max': 8})
					env = pacbot_rs.PacmanGym(config, seed=seed)
					env.full_game = True
					env.latency_max = latency
					timing = LiveTiming(low=4, high=18)
					rng = random.Random(seed)
					for _ in range(400):
						timing.observe(bytes(env.game_state_bytes()), wall_time=0.0)
						if env.is_done():
							break
						legal = [a for a, ok in enumerate(env.action_mask()) if ok and a != 0] or [0]
						action = 0 if rng.random() < 0.2 else rng.choice(legal)
						if know:
							timing.set_waiting(action == 0)
						env.step(action)
						if timing.timing_measured:
							errors.append(timing.latency - latency)
			with self.subTest(latency=latency):
				self.assertLess(abs(sum(told) / len(told)), 0.75)
				self.assertLess(abs(sum(told)) / len(told), abs(sum(untold)) / len(untold) + 0.1)
				if latency >= 4:
					self.assertGreater(sum(untold) / len(untold), 1)  # what it fixes


class LatencyArgumentTests(unittest.TestCase):
	def parse(self, *argv):
		return pacbotClient.parse_args(['--strategy', 'rl', '--checkpoint', 'x.pt', *argv])

	def test_numbers_or_live(self):
		self.assertEqual(self.parse().search_latency, 0)
		self.assertEqual(self.parse('--search-latency', '6').search_latency, 6)
		self.assertEqual(self.parse('--search-latency', 'live').search_latency, 'live')

	def test_rejects_bad_values(self):
		for argv in (['--search-latency', 'soon'], ['--search-latency', 'live', '--speed', '8'],
		             ['--search', 'off', '--search-latency', 'live']):
			with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
				self.parse(*argv)


@unittest.skipUnless(HAVE_SEARCH and HAVE_DQN, 'needs --extra search --extra dqn')
class LiveLatencyBotTests(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		import torch
		import dqn_module
		from pacbot_rl_models import models
		cls.dqn = dqn_module
		cls.tmp = tempfile.TemporaryDirectory()
		torch.manual_seed(0)
		net = models.QNetV2(dqn_module.OBS_SHAPE, dqn_module.NUM_ACTIONS)
		cls.path = str(Path(cls.tmp.name) / 'dqn.ckpt.pt')
		torch.save({'state_dict': net.state_dict(), 'iter_num': 1, 'env_version': 2, 'single_model': True,
		            'config': {'model': 'QNetV2', 'discount_factor': 0.99, 'reward_scale': 0.02}}, cls.path)

	@classmethod
	def tearDownClass(cls):
		cls.tmp.cleanup()

	def module(self, **kw):
		return self.dqn.DQNDecisionModule(GameState(), self.path, search=8, **kw)

	def test_the_search_expects_the_measured_delay_and_the_network_the_speed_without_it(self):
		module = self.module(search_latency='live')
		self.assertEqual(module.planner.latency, 0)
		state_bytes, speed, latency = module._choose()
		self.assertEqual(latency, 0)  # nothing measured yet
		Walker(module.live_speed).walk(late_moves(8, 6, 70))
		state_bytes, speed, latency = module._choose()
		self.assertEqual(latency, module.live_speed.latency)
		self.assertGreaterEqual(latency, 4)
		self.assertEqual(speed, module.live_speed.base_ticks)
		self.assertLess(speed, module.live_speed.ticks_per_move)  # the median includes the delay
		module._search(state_bytes, speed, latency)
		self.assertEqual(module.planner.env.latency_max, latency)

	def test_the_loop_reports_each_choice(self):
		module = self.module(search_latency='live')
		choices = [Directions.RIGHT, Directions.NONE, Directions.NONE, Directions.LEFT]
		told, left = [], iter(choices)

		async def no_wait(_seconds):
			return None

		class State(GameState):
			def isConnected(self):
				self.writeServerBuf.clear()
				return len(told) < len(choices)

		module.state = State()
		module.state.gameMode = GameModes.CHASE
		module._choose = lambda: next(left)
		module.live_speed.set_waiting = told.append
		with patch.object(self.dqn.asyncio, 'sleep', no_wait), patch.object(self.dqn, 'send_direction'):
			asyncio.run(module.decisionLoop())
		self.assertEqual(told, [False, True, True, False])

	def test_a_fixed_latency_is_unchanged(self):
		module = self.module(search_latency=3)
		Walker(module.live_speed).walk(late_moves(8, 6, 60))
		state_bytes, speed, latency = module._choose()
		self.assertIsNone(latency)
		self.assertEqual(speed, module.live_speed.ticks_per_move)
		module._search(state_bytes, speed, latency)
		self.assertEqual(module.planner.env.latency_max, 3)

	def test_live_needs_the_search_and_the_live_speed(self):
		with self.assertRaises(ValueError):
			self.module(search_latency='live', speed=8)
		with self.assertRaises(ValueError):
			self.dqn.DQNDecisionModule(GameState(), self.path, search_latency='live')
		with self.assertRaises(ValueError):
			self.module(search_latency='soon')


if __name__ == '__main__':
	unittest.main()
