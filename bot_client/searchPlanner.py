'''
Gumbel AlphaZero search for the bot: plays each move by searching ahead in curc-pacbot-rl's
Rust game (pacbot_rs.gumbel_search, the search the evaluation reports use), started from the
live game state the server sent.

The server's game state bytes load straight into the Rust game (PacmanGym.set_game_state_bytes),
so the search simulates exactly the state the bot sees, lives and level included. It searches
full games (PacmanGym.full_game), as the competition plays and as the full-game evaluations
search: a lost life costs the death penalty and play goes on from the respawn, a cleared board
earns the clear bonus and play goes on to the next level, and only losing the last life ends it.

The search is the one the checkpoint trained with: Gumbel, or PUCT for AlphaZero runs trained
with --search puct (curc-pacbot-rl alphazero.search_config, without training's exploration).

The number of simulations per move is fixed, or ("auto") scaled to the time Pacman takes to move
one cell: a share of that time (`budget`), divided by the measured time per simulation, within
[min_sims, max_sims]. Slower speeds leave time for more simulations, and the evaluations found
more simulations keep helping (128 -> 256 added ~400 points, mostly at the fast speeds).

Needs pacbot_rs (built from Rust source): uv sync --extra search
'''

from __future__ import annotations

import json
import math
from pathlib import Path
from time import perf_counter

import numpy as np
import torch

import pacbot_rs

DEFAULT_BUDGETS_PATH = (
    Path(__file__).resolve().parent.parent / 'curc-pacbot-rl' / 'src' / 'best_checkpoints' / 'budgets.json'
)

# Game ticks per second (the server's GameFPS)
GAME_TICKS_PER_SECOND = 24

# Byte offsets in the server's game state message (server/game/serialize.go)
LEVEL_BYTE = 10
LIVES_BYTE = 11

# PUCT's constants when a checkpoint doesn't record them (curc-pacbot-rl alphazero.SEARCH_DEFAULTS)
PUCT_DEFAULTS = {'c_puct': 1.25, 'c_puct_base': 19652.0}


class QNetworkEvaluator:
    '''
    A DQN as the search's evaluator (curc-pacbot-rl alphazero.QNetworkEvaluator): a state's value
    is its best legal Q value, and the policy's logits are the legal Q values over `temperature`.
    '''

    def __init__(self, q_net: torch.nn.Module, device: torch.device, temperature: float) -> None:
        self.q_net = q_net
        self.device = device
        self.temperature = temperature

    @torch.inference_mode()
    def __call__(self, obs: np.ndarray, legal: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        q = self.q_net(torch.from_numpy(obs).to(self.device)).float()
        q = q.masked_fill(~torch.from_numpy(legal).to(self.device), -torch.inf)
        value = q.amax(dim=1)
        logits = (q / self.temperature).masked_fill(q == -torch.inf, 0.0)
        return value.cpu().numpy(), logits.cpu().numpy()


class PolicyValueEvaluator:
    '''A policy and value network (AlphaZero's or PPO's: PVNetV2, PVNetV2Wide, MazeGraphPVNet) as the search's evaluator.'''

    def __init__(self, net: torch.nn.Module, device: torch.device) -> None:
        self.net = net
        self.device = device

    @torch.inference_mode()
    def __call__(self, obs: np.ndarray, legal: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        logits, value = self.net(torch.from_numpy(obs).to(self.device))
        return value.float().cpu().numpy(), logits.float().cpu().numpy()


def search_settings(config: dict, alphazero: bool) -> dict:
    '''The checkpoint's units (discount, reward scale) and search constants, as the evaluations use.'''
    if alphazero:
        settings = {'discount': config['discount'], 'reward_scale': config['reward_scale'],
                    'c_visit': config['c_visit'], 'c_scale': config['c_scale']}
        if config.get('search') == 'puct':
            settings['puct'] = True
            for key, default in PUCT_DEFAULTS.items():
                value = config.get(key)
                settings[key] = float(default if value is None else value)
        return settings
    # A DQN: its own discount and reward scale, AlphaZero's default search constants
    return {'discount': config.get('discount_factor', 0.99), 'reward_scale': config.get('reward_scale', 0.02)}


def leaf_batch_for(sims: int, rule: int | str | None, default: int = 1) -> int:
    '''
    Simulations per network call for a search of `sims` simulations: an integer (capped at
    `sims`), "waves:W" (`sims // W` clamped to [1, 16]), or None (`default`).
    '''
    if rule is None:
        rule = default
    if isinstance(rule, str) and rule.startswith('waves:'):
        waves = int(rule.split(':', 1)[1])
        if waves < 1:
            raise ValueError(f'leaf batch rule {rule!r}: waves must be at least 1')
        return max(1, min(16, sims // waves))
    batch = int(rule)
    if batch < 1:
        raise ValueError(f'leaf batch rule {rule!r}: must be at least 1')
    return min(batch, max(1, sims))


def load_budget(name: str, path: str | Path | None = None) -> tuple[dict[int, int], int | str]:
    '''Load a named per-speed simulation budget and leaf-batch rule from budgets.json.'''
    budgets_path = Path(path) if path is not None else DEFAULT_BUDGETS_PATH
    with open(budgets_path, encoding='utf-8') as f:
        budgets = json.load(f)
    if name not in budgets:
        raise ValueError(f'Unknown search budget {name!r} in {budgets_path}')
    entry = budgets[name]
    sims_by_speed = {int(s): int(n) for s, n in entry['sims'].items()}
    if not sims_by_speed:
        raise ValueError(f'Budget {name!r} in {budgets_path} has no speeds')
    return sims_by_speed, entry.get('leaf_batch', 1)


class SearchPlanner:
    '''
    Picks moves by searching from the server's game state bytes. `sims` fixes the simulations
    per move, `sims_by_speed` sets them per speed, and None scales them to Pacman's speed.

    `latency` (game ticks, 0 by default) is how late the robot is expected to carry out a move:
    the search's simulated moves each wait a random 0 to `latency` ticks while the ghosts move on
    (PacmanGym.latency_max), so it plans for moves that land late. 0 searches as before, exactly.
    `plan(..., latency=N)` changes it for that move and those after (a live estimate).
    In scoring, a search that expected the delay scored ~2.9k higher than one that didn't with
    the robot 0-2 ticks late, and ~3.8k higher at 0-8 ticks (exp20, mac-graph-b8, full games).
    '''

    def __init__(self, evaluator, settings: dict, env_version: int, ghost_next_obs: bool = False,
                 sims: int | None = None, min_sims: int = 16, max_sims: int = 512,
                 budget: float = 0.5, seed: int = 0,
                 sims_by_speed: dict[int, int] | None = None,
                 leaf_batch: int | str = 1, latency: int = 0, latency_obs: bool = False) -> None:
        if sims is not None and sims < 1:
            raise ValueError('sims must be at least 1')
        if not 1 <= min_sims <= max_sims:
            raise ValueError('need 1 <= min_sims <= max_sims')
        if not 0 < budget <= 1:
            raise ValueError('budget must be in (0, 1]')
        if sims_by_speed is not None:
            sims_by_speed = {int(s): int(n) for s, n in sims_by_speed.items()}
            if not sims_by_speed or any(n < 1 for n in sims_by_speed.values()):
                raise ValueError('sims_by_speed must map speeds to positive simulation counts')
        leaf_batch_for(1, leaf_batch)
        if latency < 0:
            raise ValueError('latency must be at least 0')
        self.evaluator = evaluator
        self.settings = settings
        self.sims = sims
        self.sims_by_speed = sims_by_speed
        self.leaf_batch = leaf_batch
        self.min_sims = min_sims
        self.max_sims = max_sims
        self.budget = budget
        self.seed = seed
        # Single model: the full observation; for a network trained with the lag channel, with
        # the 18th channel, the delay this game expects (latency)
        self.obs_config = pacbot_rs.PacmanGymConfiguration({'obs_latency': True} if latency_obs else {})
        self.env = pacbot_rs.PacmanGym(self.obs_config)
        if latency_obs and self.env.obs_numpy(self.obs_config).shape[0] != 18:
            # (an older build ignores the setting it doesn't know)
            raise RuntimeError('this pacbot_rs build predates obs_latency: rebuild it with '
                               'uv sync --extra search --reinstall-package pacbot-rs')
        self.env.env_version = env_version
        self.env.ghost_next_obs = ghost_next_obs
        self.env.full_game = True
        self.latency = latency
        if latency:  # (kept as the state loads each move; 0, the default, leaves the game untouched)
            self.env.latency_max = latency
        self._start = bytes(self.env.game_state_bytes())
        # Seconds per simulation, measured (an average over recent moves)
        self.seconds_per_sim: float | None = None
        self.last_sims = 0
        self.last_leaf_batch = 1
        self.last_seconds = 0.0

    def warm_up(self, ticks_per_step: int = 8, sims: int | None = None) -> float:
        '''Searches the start a few times (the first calls are slow) to measure a simulation's time.'''
        if sims is None:
            sims = self.sims_for(ticks_per_step) if (self.sims_by_speed is not None or self.sims is not None) else 32
        self._search(self._start, ticks_per_step, sims)
        self.seconds_per_sim = None  # the first call includes one-off setup
        for _ in range(2):
            self._search(self._start, ticks_per_step, sims)
        return self.seconds_per_sim

    def sims_for(self, ticks_per_step: float) -> int:
        '''Simulations for a move at this speed (game ticks per cell).'''
        if self.sims_by_speed is not None:
            nearest = min(self.sims_by_speed, key=lambda s: abs(s - ticks_per_step))
            return self.sims_by_speed[nearest]
        if self.sims is not None:
            return self.sims
        if self.seconds_per_sim is None:
            return self.min_sims
        seconds = self.budget * ticks_per_step / GAME_TICKS_PER_SECOND
        return max(self.min_sims, min(self.max_sims, math.floor(seconds / self.seconds_per_sim)))

    def plan(self, state_bytes: bytes, ticks_per_step: float, latency: int | None = None) -> int:
        '''The action (0 stay, 1 down, 2 up, 3 left, 4 right) to play in this server state.'''
        if latency is not None and latency != self.latency:
            if latency < 0:
                raise ValueError('latency must be at least 0')
            self.latency = latency
            self.env.latency_max = latency
        return self._search(state_bytes, ticks_per_step, self.sims_for(ticks_per_step))

    def _search(self, state_bytes: bytes, ticks_per_step: float, sims: int) -> int:
        self.env.set_game_state_bytes(bytes(state_bytes), max(1, round(ticks_per_step)))
        if self.env.is_done():  # no lives left: the server can send a state or two before it pauses
            self.last_sims, self.last_leaf_batch, self.last_seconds = 0, 1, 0.0
            return 0
        batch = leaf_batch_for(sims, self.leaf_batch)
        config = pacbot_rs.GumbelConfig(num_simulations=sims, gumbel_scale=0.0, leaf_batch=batch, **self.settings)
        self.seed += 1
        t = perf_counter()
        action = int(pacbot_rs.gumbel_search([self.env], self.evaluator, config, self.obs_config, self.seed)[0][0])
        seconds = perf_counter() - t
        per_sim = seconds / sims
        self.seconds_per_sim = per_sim if self.seconds_per_sim is None else 0.8 * self.seconds_per_sim + 0.2 * per_sim
        self.last_sims, self.last_leaf_batch, self.last_seconds = sims, batch, seconds
        return action
