'''
Playing with search (--search): the server's game state loads into the Rust game unchanged and
simulates the same future, the planner sizes its search to Pacman's speed, and DQN and
AlphaZero checkpoints play legal moves through it.

    uv run --extra search python -m unittest tests.test_search
'''

import contextlib
import importlib.util
import io
import random
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pacbotClient

HAVE_DQN = all(importlib.util.find_spec(m) for m in ('torch', 'pacbot_rl_models', 'safetensors'))
try:
	import pacbot_rs
	HAVE_SEARCH = hasattr(pacbot_rs, 'gumbel_search') and hasattr(pacbot_rs.PacmanGym, 'set_game_state_bytes')
except ImportError:
	HAVE_SEARCH = False


def random_game_states(games: int = 6, max_moves: int = 400, seed: int = 0):
	'''(env, ticks_per_step) at random points of random seeded games'''
	rng = random.Random(seed)
	for game in range(games):
		ticks = rng.randint(4, 14)
		config = pacbot_rs.PacmanGymConfiguration({
			'random_start': game % 2 == 1, 'random_ticks': True,
			'random_ticks_per_step_min': ticks, 'random_ticks_per_step_max': ticks})
		env = pacbot_rs.PacmanGym(config, seed=game)
		for _ in range(rng.randint(0, max_moves)):
			legal = [a for a, ok in enumerate(env.action_mask()) if ok]
			_, done = env.step(rng.choice(legal))
			if done:
				break
		if not env.is_done():
			yield env, ticks


class SearchArgumentTests(unittest.TestCase):

	def parse(self, *argv):
		return pacbotClient.parse_args(['--strategy', 'rl', '--checkpoint', 'x.pt', *argv])

	def test_defaults_and_off(self):
		self.assertEqual(pacbotClient.parse_args([]).search, 'off')
		self.assertEqual(self.parse().search, 'mac-graph-b8')
		self.assertEqual(self.parse('--search', 'off').search, 'off')
		self.assertEqual(self.parse().search_threads, 4)
		self.assertIsNone(self.parse().search_leaf_batch)
		self.assertEqual(self.parse().search_latency, 0)

	def test_auto_budgets_and_numbers(self):
		self.assertEqual(self.parse('--search', 'auto').search, 'auto')
		self.assertEqual(self.parse('--search', '128').search, 128)
		self.assertEqual(self.parse('--search', 'mac-graph-serial').search, 'mac-graph-serial')
		self.assertEqual(self.parse('--search-leaf-batch', '8', '--search-threads', '2').search_leaf_batch, 8)
		self.assertEqual(self.parse('--search-latency', '4').search_latency, 4)

	def test_rejects_bad_values(self):
		for argv in (['--search', '0'], ['--search', 'many'], ['--search-budget', '0'],
		             ['--search-budget', '1.5'], ['--search-max-sims', '0'], ['--search-temperature', '0'],
		             ['--search-leaf-batch', '0'], ['--search-threads', '0'], ['--search-latency', '-1'],
		             ['--search', 'off', '--search-latency', '4']):
			with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
				self.parse(*argv)

	def test_astar_cannot_search(self):
		with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
			pacbotClient.parse_args(['--search', 'auto'])


@unittest.skipUnless(HAVE_SEARCH, 'needs --extra search (pacbot_rs with gumbel_search)')
class ServerStateTests(unittest.TestCase):
	'''The search starts from the state the bot holds, as the Rust game would continue it'''

	def test_the_bot_state_serializes_back_to_the_server_bytes(self):
		from gameState import GameState
		for env, _ in random_game_states():
			state = GameState()
			state.update(env.game_state_bytes())
			self.assertEqual(state.serialize(), env.game_state_bytes())

	def test_loaded_state_plays_out_the_same(self):
		# A game loaded from its server bytes, with the same random seed, continues exactly as
		# the original: the bytes hold everything the game's future depends on
		rng = random.Random(1)
		for env, ticks in random_game_states():
			copy = pacbot_rs.PacmanGym(pacbot_rs.PacmanGymConfiguration({}))
			copy.set_game_state_bytes(env.game_state_bytes(), ticks)
			copy.seed = env.seed
			for move in range(60):
				legal = [a for a, ok in enumerate(env.action_mask()) if ok]
				action = rng.choice(legal)
				reward, done = env.step(action)
				copy_reward, copy_done = copy.step(action)
				self.assertEqual(done, copy_done, f'move {move}')
				if move > 0:
					# The first move's turn penalty (2 points) depends on the move before it,
					# which the server's state doesn't hold
					self.assertEqual(reward, copy_reward, f'move {move}')
				self.assertEqual(env.game_state_bytes(), copy.game_state_bytes(), f'move {move}')
				if env.is_done():
					break


@unittest.skipUnless(HAVE_SEARCH and HAVE_DQN, 'needs --extra search')
class PlannerTests(unittest.TestCase):

	@classmethod
	def setUpClass(cls):
		import torch
		import dqn_module
		import searchPlanner
		from pacbot_rl_models import models
		cls.torch, cls.dqn, cls.sp = torch, dqn_module, searchPlanner
		torch.manual_seed(0)
		cls.q_net = models.QNetV2(dqn_module.OBS_SHAPE, dqn_module.NUM_ACTIONS).eval()
		cls.pv_net = models.PVNetV2(dqn_module.OBS_SHAPE, dqn_module.NUM_ACTIONS).eval()
		cls.tmp = tempfile.TemporaryDirectory()
		cls.dqn_path = Path(cls.tmp.name) / 'dqn.ckpt.pt'
		torch.save({'state_dict': cls.q_net.state_dict(), 'iter_num': 1, 'env_version': 2, 'single_model': True,
		            'config': {'model': 'QNetV2', 'discount_factor': 0.99, 'reward_scale': 0.02}}, cls.dqn_path)
		cls.az_path = Path(cls.tmp.name) / 'az.ckpt.pt'
		torch.save({'state_dict': cls.pv_net.state_dict(), 'env_version': 2, 'single_model': True,
		            'config': {'model': 'PVNetV2', 'discount': 0.99, 'reward_scale': 0.02,
		                       'c_visit': 50.0, 'c_scale': 0.1}}, cls.az_path)

	@classmethod
	def tearDownClass(cls):
		cls.tmp.cleanup()

	def planner(self, **kwargs):
		evaluator = self.sp.QNetworkEvaluator(self.q_net, self.torch.device('cpu'), 0.3)
		return self.sp.SearchPlanner(evaluator, {'discount': 0.99, 'reward_scale': 0.02}, 2, **kwargs)

	def test_plays_legal_moves_with_the_simulations_asked_for(self):
		planner = self.planner(sims=8)
		for env, ticks in random_game_states():
			action = planner.plan(bytes(env.game_state_bytes()), ticks)
			self.assertTrue(env.action_mask()[action])
			self.assertEqual(planner.last_sims, 8)

	def test_searches_full_games_from_the_real_lives_and_level(self):
		# As the competition plays and the full-game evaluations search: lives and level as the
		# server sent them, and a lost life isn't the end unless it was the last
		planner = self.planner(sims=4)
		self.assertTrue(planner.env.full_game)
		env, ticks = next(random_game_states())
		state = bytearray(env.game_state_bytes())
		state[self.sp.LEVEL_BYTE], state[self.sp.LIVES_BYTE] = 2, 1
		self.assertTrue(env.action_mask()[planner.plan(bytes(state), ticks)])
		self.assertEqual((planner.env.level(), planner.env.lives()), (2, 1))
		state[self.sp.LIVES_BYTE] = 2
		planner.plan(bytes(state), ticks)
		self.assertEqual(planner.env.lives(), 2)
		self.assertFalse(planner.env.is_done())  # a single-life game would have ended

	def test_a_game_with_no_lives_left_stays_without_searching(self):
		# The server can broadcast the last life's loss before it pauses
		planner = self.planner(sims=4)
		env, ticks = next(random_game_states())
		state = bytearray(env.game_state_bytes())
		state[self.sp.LIVES_BYTE] = 0
		self.assertEqual(planner.plan(bytes(state), ticks), 0)
		self.assertEqual(planner.last_sims, 0)

	def test_alphazero_runs_search_as_they_trained(self):
		base = {'discount': 0.99, 'reward_scale': 0.02, 'c_visit': 50.0, 'c_scale': 0.1}
		self.assertEqual(self.sp.search_settings(base, True), base)  # Gumbel
		self.assertEqual(self.sp.search_settings({**base, 'search': 'gumbel'}, True), base)
		puct = self.sp.search_settings({**base, 'search': 'puct', 'c_puct': 2.0}, True)
		self.assertEqual(puct, {**base, 'puct': True, 'c_puct': 2.0, 'c_puct_base': 19652.0})
		evaluator = self.sp.PolicyValueEvaluator(self.pv_net, self.torch.device('cpu'))
		planner = self.sp.SearchPlanner(evaluator, puct, 2, sims=8)
		for env, ticks in random_game_states():
			self.assertTrue(env.action_mask()[planner.plan(bytes(env.game_state_bytes()), ticks)])

	def test_auto_scales_with_speed_within_bounds(self):
		planner = self.planner(min_sims=16, max_sims=512, budget=0.5)
		self.assertEqual(planner.sims_for(8), 16)  # nothing measured yet
		planner.seconds_per_sim = 0.001
		# Half of a move's time (4/24 s at speed 4) at 1 ms per simulation
		self.assertEqual(planner.sims_for(4), 83)
		self.assertEqual(planner.sims_for(8), 166)
		self.assertEqual(planner.sims_for(18), 375)
		planner.seconds_per_sim = 0.0001
		self.assertEqual(planner.sims_for(14), 512)
		planner.seconds_per_sim = 1.0
		self.assertEqual(planner.sims_for(4), 16)

	def test_warm_up_measures_a_simulation(self):
		planner = self.planner()
		self.assertGreater(planner.warm_up(sims=4), 0)
		self.assertGreater(planner.sims_for(14), planner.min_sims - 1)

	def test_q_evaluator_uses_legal_q_values(self):
		evaluator = self.sp.QNetworkEvaluator(self.q_net, self.torch.device('cpu'), 0.5)
		env, _ = next(random_game_states())
		obs = env.obs_numpy(pacbot_rs.PacmanGymConfiguration({}))[None]
		legal = self.torch.tensor([env.action_mask()]).numpy()
		value, logits = evaluator(obs, legal)
		with self.torch.no_grad():
			q = self.q_net(self.torch.from_numpy(obs))[0].numpy()
		legal_q = [q[a] for a in range(5) if legal[0, a]]
		self.assertAlmostEqual(float(value[0]), max(legal_q), places=5)
		for a in range(5):
			self.assertAlmostEqual(float(logits[0, a]), q[a] / 0.5 if legal[0, a] else 0.0, places=4)

	def bot_state(self):
		from gameState import GameState
		env, ticks = next(random_game_states())
		state = GameState()
		state.update(env.game_state_bytes())
		return state, env

	def test_dqn_and_alphazero_bots_play_through_the_search(self):
		for path in (self.dqn_path, self.az_path):
			with self.subTest(path=path.name), contextlib.redirect_stdout(io.StringIO()):
				state, env = self.bot_state()
				bot = self.dqn.DQNDecisionModule(state, str(path), speed=8, search=8)
				self.assertIsNotNone(bot.planner)
				# The decision loop gets the search's input, to run the search off the event loop
				self.assertEqual(bot._choose(), (state.serialize(), 8, None))  # (None: no live latency)
				direction = bot.get_direction()
				self.assertIn(direction, self.dqn._ACTION_TO_DIR)
				self.assertTrue(env.action_mask()[self.dqn._ACTION_TO_DIR.index(direction)])
				self.assertEqual(bot.planner.last_sims, 8)

	def test_checkpoints_with_the_lag_channel_are_told_the_delay(self):
		# Trained with curc-pacbot-rl --latency_obs: an 18-channel network, its 18th channel the
		# delay the bot expects (the fixed --search-latency or the live estimate)
		import pacbot_rl_models
		import numpy as np
		net = pacbot_rl_models.MazeGraphPVNet(self.torch.Size([18, 28, 31]), self.dqn.NUM_ACTIONS)
		path = Path(self.tmp.name) / 'graph-az-latency.ckpt.pt'
		self.torch.save({'state_dict': net.state_dict(), 'env_version': 2, 'single_model': True, 'latency_obs': True,
		                 'config': {'model': 'MazeGraphPVNet', 'discount': 0.99, 'reward_scale': 0.02,
		                            'c_visit': 50.0, 'c_scale': 0.1, 'latency_obs': True}}, path)
		seen = []
		with contextlib.redirect_stdout(io.StringIO()):
			state, env = self.bot_state()
			bot = self.dqn.DQNDecisionModule(state, str(path), speed=8, search=8, search_latency=6)
			self.assertTrue(bot.latency_obs)
			evaluate = bot.planner.evaluator
			bot.planner.evaluator = lambda obs, legal: (seen.append(obs[:, 17].copy()), evaluate(obs, legal))[1]
			direction = bot.get_direction()
			self.assertTrue(env.action_mask()[self.dqn._ACTION_TO_DIR.index(direction)])
			self.assertTrue(seen and all(o.shape[1:] == (28, 31) for o in seen))
			self.assertTrue(all(np.allclose(o, 6 / state.updatePeriod) for o in seen))  # every searched state
			# Without search the network is told it too
			alone = self.dqn.DQNDecisionModule(state, str(path), speed=8, search_latency=6)
			self.assertIn(alone.get_direction(), self.dqn._ACTION_TO_DIR)
			self.assertEqual(alone.latency(), 6)
			obs = self.dqn.build_obs(state, ignore_super_pellets=False, ticks_per_step=8, latency=alone.latency())
			self.assertEqual(obs.shape, (18, 28, 31))
		# Other checkpoints: the 17 channels, as before
		with contextlib.redirect_stdout(io.StringIO()):
			plain = self.dqn.DQNDecisionModule(state, str(self.az_path), speed=8, search=8, search_latency=6)
		self.assertFalse(plain.latency_obs)
		self.assertEqual(plain.planner.env.obs_numpy(plain.planner.obs_config).shape, (17, 28, 31))

	def test_graph_alphazero_checkpoints_play_through_the_search(self):
		import pacbot_rl_models
		net = pacbot_rl_models.MazeGraphPVNet(self.dqn.OBS_SHAPE, self.dqn.NUM_ACTIONS)
		path = Path(self.tmp.name) / 'graph-az.ckpt.pt'
		self.torch.save({'state_dict': net.state_dict(), 'env_version': 2, 'single_model': True,
		                 'config': {'model': 'MazeGraphPVNet', 'discount': 0.99, 'reward_scale': 0.02,
		                            'c_visit': 50.0, 'c_scale': 0.1}}, path)
		with contextlib.redirect_stdout(io.StringIO()):
			state, env = self.bot_state()
			bot = self.dqn.DQNDecisionModule(state, str(path), speed=8, search=4)
		self.assertTrue(bot.alphazero)
		self.assertIsInstance(bot.planner.evaluator, self.sp.PolicyValueEvaluator)
		direction = bot.get_direction()
		self.assertTrue(env.action_mask()[self.dqn._ACTION_TO_DIR.index(direction)])

	def test_alphazero_without_search_plays_its_policy(self):
		with contextlib.redirect_stdout(io.StringIO()):
			state, env = self.bot_state()
			bot = self.dqn.DQNDecisionModule(state, str(self.az_path), speed=8)
		self.assertTrue(bot.alphazero)
		obs = self.dqn.build_obs(state, ignore_super_pellets=False, ticks_per_step=8)
		with self.torch.no_grad():
			logits = self.pv_net(self.torch.from_numpy(obs)[None])[0][0]
		mask = self.dqn.action_mask(state)
		best = max((a for a in range(5) if mask[a]), key=lambda a: logits[a])
		self.assertEqual(bot.get_direction(), self.dqn._ACTION_TO_DIR[best])

	def test_search_runs_on_the_cpu_on_a_mac(self):
		# Apple's GPU slows down between moves, so the search is faster on the CPU
		from unittest import mock
		state, _ = self.bot_state()
		with mock.patch('torch.backends.mps.is_available', return_value=True), \
				mock.patch('torch.cuda.is_available', return_value=False), \
				contextlib.redirect_stdout(io.StringIO()):
			bot = self.dqn.DQNDecisionModule(state, str(self.az_path), speed=8, search=4)
		self.assertEqual(bot.device.type, 'cpu')

	def test_two_model_checkpoints_cannot_search(self):
		path = Path(self.tmp.name) / 'two-model.ckpt.pt'
		self.torch.save({'state_dict': self.q_net.state_dict(), 'env_version': 2, 'single_model': False,
		                 'config': {'model': 'QNetV2'}}, path)
		state, _ = self.bot_state()
		with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(ValueError):
			self.dqn.DQNDecisionModule(state, str(path), search=8)

	def test_leaf_batch_1_matches_default_and_batched_runs(self):
		env, ticks = next(random_game_states())
		raw = bytes(env.game_state_bytes())
		p_default = self.planner(sims=16)
		p_b1 = self.planner(sims=16, leaf_batch=1)
		self.assertEqual(p_default.plan(raw, ticks), p_b1.plan(raw, ticks))
		self.assertEqual(p_b1.last_leaf_batch, 1)

		p_b8 = self.planner(sims=24, leaf_batch=8)
		self.assertTrue(env.action_mask()[p_b8.plan(raw, ticks)])
		self.assertEqual(p_b8.last_leaf_batch, 8)

		p_w16 = self.planner(sims=64, leaf_batch='waves:16')
		self.assertTrue(env.action_mask()[p_w16.plan(raw, ticks)])
		self.assertEqual(p_w16.last_leaf_batch, 4)

	def test_latency_0_matches_default_and_latency_is_searched(self):
		states = [(bytes(env.game_state_bytes()), ticks) for env, ticks in random_game_states(games=8, seed=3)]
		default, zero = self.planner(sims=16), self.planner(sims=16, latency=0)
		self.assertEqual([default.plan(*s) for s in states], [zero.plan(*s) for s in states])
		self.assertEqual(zero.env.latency_max, 0)
		late = self.planner(sims=16, latency=8)
		moves = []
		for raw, ticks in states:
			moves.append(late.plan(raw, ticks))
			self.assertEqual(late.env.latency_max, 8)  # kept as each state loads
		self.assertNotEqual(moves, [default.plan(*s) for s in states])  # the search sees it
		# As a search of the same state with latency_max set by hand
		env = pacbot_rs.PacmanGym(pacbot_rs.PacmanGymConfiguration({}))
		env.env_version, env.full_game, env.latency_max = 2, True, 8
		env.set_game_state_bytes(states[0][0], states[0][1])
		config = pacbot_rs.GumbelConfig(num_simulations=16, gumbel_scale=0.0, leaf_batch=1, discount=0.99, reward_scale=0.02)
		fresh = self.planner(sims=16, latency=8)
		self.assertEqual(fresh.plan(*states[0]), int(pacbot_rs.gumbel_search([env], fresh.evaluator, config, fresh.obs_config, 1)[0][0]))
		with self.assertRaises(ValueError):
			self.planner(sims=16, latency=-1)

	def test_named_budget_and_graph_default_model(self):
		sims_by_speed, batch = self.sp.load_budget('mac-graph-b8')
		self.assertEqual(batch, 8)
		self.assertEqual(sims_by_speed[4], 94)
		self.assertEqual(sims_by_speed[8], 241)
		self.assertEqual(sims_by_speed[14], 462)
		planner = self.planner(sims_by_speed=sims_by_speed, leaf_batch=batch)
		self.assertEqual(planner.sims_for(4), 94)
		self.assertEqual(planner.sims_for(8.2), 241)
		self.assertEqual(planner.sims_for(2), 94)
		self.assertEqual(planner.sims_for(20), 512)

		prev_threads = self.torch.get_num_threads()
		try:
			state, env = self.bot_state()
			with contextlib.redirect_stdout(io.StringIO()):
				bot = self.dqn.DQNDecisionModule(state, speed=8, search='mac-graph-b8')
			self.assertTrue(bot.alphazero)
			self.assertEqual(bot.planner.leaf_batch, 8)
			self.assertEqual(bot.planner.sims_for(8), 241)
			if bot.device.type == 'cpu':
				self.assertEqual(self.torch.get_num_threads(), 4)
			direction = bot.get_direction()
			self.assertTrue(env.action_mask()[self.dqn._ACTION_TO_DIR.index(direction)])
			self.assertEqual(bot.planner.last_sims, 241)
			self.assertEqual(bot.planner.last_leaf_batch, 8)
		finally:
			self.torch.set_num_threads(prev_threads)


if __name__ == '__main__':
	unittest.main()
