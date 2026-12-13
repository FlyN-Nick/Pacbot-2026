import asyncio
from pathlib import Path

import numpy as np
import torch

from gameState import GameState, GameModes, Directions
from debugServer import DebugServer
from time import time
import low_level
from low_level import send_direction, unstuck

import pacbot_rl_models as _rl_models
from pacbot_rl_models import models as _dqn_models

# Observation / action constants (from pacbot_rs_2/variables.rs and game_modes.rs)
OBS_SHAPE = torch.Size([17, 28, 31])
NUM_ACTIONS = 5
GHOST_FRIGHT_STEPS = 40
COMBO_MULTIPLIER = 200
PELLET_POINTS = 10
SUPER_PELLET_POINTS = 50
FRUIT_POINTS = 100
CHASE_DURATION = 180  # GameMode::CHASE.duration()
LAST_REWARD = 3_000   # env.rs: bonus for clearing the board, shown on the last pellet

# Game ticks per Pacman action. env.rs's NORMAL_TICKS_PER_STEP = 8 is the simulation
# cadence below (one move per 1/3 s at 24 fps) and the speed assumed until the live estimate
# (speedLogger.LiveSpeed) has measured a few moves. Training covers 4 to the checkpoint's
# max_speed (14 unless its config says otherwise).
TICKS_PER_STEP = 8
DEFAULT_MAX_SPEED = 14

# env.rs are_ghosts_close(): summed Manhattan distance to the ghosts below this
GHOSTS_CLOSE_TOTAL_DISTANCE = 30

# Environment rule versions this module can reproduce (LATEST_ENV_VERSION in
# env.rs). Checkpoints record theirs as "env_version"; older ones are version 1.
SUPPORTED_ENV_VERSIONS = (1, 2)

SUPER_PELLET_ROWS = frozenset({3, 23})
SUPER_PELLET_COLS = frozenset({1, 26})

# Outside purgatory, training hands control to this fixed model
# (curc-pacbot-rl src/utils.py step_env_once).
SUPER_PELLET_MODEL_PATH = (Path(__file__).resolve().parent.parent / 'curc-pacbot-rl'
                           / 'src' / 'checkpoints_known' / 'superpelletmode.safetensors')
DEFAULT_CHECKPOINT_PATH = (Path(__file__).resolve().parent.parent / 'curc-pacbot-rl'
                           / 'src' / 'best_checkpoints' / 'exp20-az-graph-fresh' / 'model-latest.ckpt.pt')
DEFAULT_SEARCH = 'mac-graph-b8'
DEFAULT_SEARCH_THREADS = 4


def _is_super_pellet(row: int, col: int) -> bool:
    return row in SUPER_PELLET_ROWS and col in SUPER_PELLET_COLS


def build_obs(g: GameState, ignore_super_pellets: bool,
              ticks_per_step: float = TICKS_PER_STEP, latency: float | None = None) -> np.ndarray:
    '''
    Observation matching PacmanGym::obs in curc-pacbot-rl/pacbot_rs/src/env.rs,
    shape (17, 28, 31) indexed (channel, col, 30 - row).
    `ignore_super_pellets` mirrors PacmanGymConfiguration.obs_ignore_super_pellets.
    `ticks_per_step` is Pacman's speed, in game ticks per move (channel 15).
    `latency`, for a checkpoint trained with the lag channel (PacmanGymConfiguration
    obs_latency), adds an 18th channel: how late the robot carries out moves, in game ticks.
    '''
    obs = np.zeros((17 if latency is None else 18, 28, 31), dtype=np.float32)
    last_pellet = g.numPellets() == 1

    # Channels 0 (walls) and 1 (rewards)
    for row in range(31):
        obs_row = 30 - row
        for col in range(28):
            obs[0, col, obs_row] = float(g.wallAt(row, col))
            if g.pelletAt(row, col):
                if _is_super_pellet(row, col):
                    pts = 0 if ignore_super_pellets else SUPER_PELLET_POINTS
                else:
                    pts = PELLET_POINTS
                if last_pellet:
                    pts += LAST_REWARD
            elif g.fruitSteps > 0 and g.fruitLoc.row == row and g.fruitLoc.col == col:
                pts = FRUIT_POINTS
            else:
                pts = 0
            obs[1, col, obs_row] = pts / COMBO_MULTIPLIER

    # Channels 2-3: Pacman. Training puts the current position in both (the
    # last-position channel is disabled in env.rs).
    pr, pc = g.pacmanLoc.row, g.pacmanLoc.col
    if 0 <= pr < 31 and 0 <= pc < 28:
        obs[2, pc, 30 - pr] = 1.0
        obs[3, pc, 30 - pr] = 1.0

    # Channels 4-7: ghosts; 8-11: "last" ghost positions, which env.rs also
    # fills with the current positions; 12-14: mode state at each ghost
    for i, ghost in enumerate(g.ghosts):
        gr, gc = ghost.location.row, ghost.location.col
        if not (0 <= gr < 31 and 0 <= gc < 28):
            continue
        gobs = 30 - gr
        obs[4 + i, gc, gobs] = 1.0
        obs[8 + i, gc, gobs] = 1.0
        if ghost.isFrightened():
            obs[14, gc, gobs] = ghost.frightSteps / GHOST_FRIGHT_STEPS
            # env.rs adds the combo value here without dividing by COMBO_MULTIPLIER
            obs[1, gc, gobs] += 2 ** g.ghostCombo
        else:
            ch = 13 if g.gameMode == GameModes.CHASE else 12
            obs[ch, gc, gobs] = g.modeSteps / CHASE_DURATION

    # Channel 15: Pacman speed relative to ghost updates
    obs[15, :, :] = ticks_per_step / g.updatePeriod

    # Channel 16: super pellet locations
    if not ignore_super_pellets:
        for row in SUPER_PELLET_ROWS:
            for col in SUPER_PELLET_COLS:
                if g.pelletAt(row, col):
                    obs[16, col, 30 - row] = 1.0

    # Channel 17 (obs_latency): the robot's delay relative to ghost updates, as channel 15
    if latency is not None:
        obs[17, :, :] = latency / g.updatePeriod

    return obs


# Order matches the Action enum: Stay, Down, Up, Left, Right
_ACTION_DELTAS = [(0, 0), (1, 0), (-1, 0), (0, -1), (0, 1)]


def action_mask(g: GameState) -> list[bool]:
    '''PacmanGym::action_mask: True for moves that don't hit a wall.'''
    row, col = g.pacmanLoc.row, g.pacmanLoc.col
    return [True] + [not g.wallAt(row + dr, col + dc) for dr, dc in _ACTION_DELTAS[1:]]


def purgatory_action_mask(g: GameState) -> list[bool]:
    '''PacmanGym::purgatory_action_mask: also forbids stepping onto super pellet tiles.'''
    row, col = g.pacmanLoc.row, g.pacmanLoc.col
    return [True] + [not g.wallAt(row + dr, col + dc) and not _is_super_pellet(row + dr, col + dc)
                     for dr, dc in _ACTION_DELTAS[1:]]


def ghosts_close(g: GameState, env_version: int) -> bool:
    '''PacmanGym::are_ghosts_close under the given environment version.'''
    pr, pc = g.pacmanLoc.row, g.pacmanLoc.col
    distances = [(abs(pr - gh.location.row) + abs(pc - gh.location.col), gh) for gh in g.ghosts]
    if env_version == 1:
        # Version 1 summed in an i8 that wrapped at 128, so totals of 128 or
        # more (e.g. unspawned ghosts at (32, 32)) counted as close.
        total = sum(d for d, _ in distances)
        return (total + 128) % 256 - 128 < GHOSTS_CLOSE_TOTAL_DISTANCE
    if env_version == 2:
        # Only ghosts on the board count; with none on the board, nothing is close.
        on_board = [d for d, gh in distances if gh.location.row != 32 and gh.location.col != 32]
        return bool(on_board) and sum(on_board) < GHOSTS_CLOSE_TOTAL_DISTANCE
    raise ValueError(f'Unsupported environment version {env_version}')


def is_purgatory(g: GameState, env_version: int) -> bool:
    '''
    True when the trained purgatory model acts, as in utils.step_env_once:
    no ghost is frightened and the ghosts are not close.
    '''
    return not ghosts_close(g, env_version) and not any(gh.isFrightened() for gh in g.ghosts)

# DQN action index → Pacbot Directions enum
# Rust Action enum: Stay=0, Down=1, Up=2, Left=3, Right=4
_ACTION_TO_DIR = [
    Directions.NONE,   # 0: Stay
    Directions.DOWN,   # 1: Down
    Directions.UP,     # 2: Up
    Directions.LEFT,   # 3: Left
    Directions.RIGHT,  # 4: Right
]


HYBRID_GHOST_RADIUS = 3


def _model_class(name: str) -> type:
    '''A network class by the name a checkpoint records (the package's exports, then models.py)'''
    model_class = getattr(_rl_models, name, None) or getattr(_dqn_models, name, None)
    if model_class is None:
        raise ValueError(f'Unknown model {name!r}: update the curc-pacbot-rl submodule')
    return model_class


class DQNDecisionModule:
    '''
    Decision module that uses a pretrained DQN to select Pacbot actions.
    Drop-in replacement for DecisionModule — exposes the same decisionLoop().
    '''

    def __init__(self, state: GameState, checkpoint_path: str | None = None, log: bool = False,
                 hybrid_mode: bool = False, force_no_bot: bool = False,
                 speed: float | None = None, search: int | str | None = None,
                 search_max_sims: int = 512, search_budget: float = 0.5,
                 search_temperature: float = 0.3,
                 search_leaf_batch: int | str | None = None,
                 search_threads: int | None = DEFAULT_SEARCH_THREADS,
                 search_budgets: str | None = None,
                 search_latency: int | str = 0) -> None:
        '''
        `speed` fixes Pacman's speed (game ticks per move) that the network is told; by default
        it is measured during the game (live_speed, which the client feeds every server
        broadcast), clamped to the speeds the checkpoint was trained at.

        `search` plays every move with the Gumbel search (searchPlanner) instead of the
        network's best move: a number of simulations per move, a named budget from
        `search_budgets` (e.g. "mac-graph-b8"), or "auto" to scale them to the time a move
        takes at Pacman's speed (`search_budget` of it, at most `search_max_sims`).
        A DQN drives the search through its Q values over `search_temperature`.
        `search_latency` (game ticks, default 0) is how late the search expects the robot to
        carry out each move (searchPlanner.SearchPlanner's `latency`). "live" measures it during
        the game instead (speedLogger.LiveTiming, from the same broadcasts as the speed): the
        search then expects the measured delay, and the network is told the speed without it,
        as the scoring's games and searches have them.
        '''
        if checkpoint_path is None:
            checkpoint_path = str(DEFAULT_CHECKPOINT_PATH)
        self.state = state
        self.log = log
        self.hybrid_mode = hybrid_mode
        self.force_no_bot = force_no_bot
        self.device = torch.device(
            # The search runs on the CPU on a Mac: Apple's GPU slows down while idle between
            # moves, so in a game a simulation took ~3 ms on an M2 Max's GPU against ~1.2 ms
            # on its CPU (back to back the two are close)
            'mps' if torch.backends.mps.is_available() and search is None
            else 'cuda' if torch.cuda.is_available()
            else 'cpu'
        )
        if search is not None and self.device.type == 'cpu' and search_threads is not None:
            if search_threads < 1:
                raise ValueError('search_threads must be at least 1')
            torch.set_num_threads(search_threads)
        self._using_astar: bool = False
        self._load_model(checkpoint_path)
        self.fixed_speed = speed
        self.live_speed = None
        self.live_latency = search_latency == 'live'
        self.fixed_latency = 0 if self.live_latency else search_latency
        if self.live_latency and (speed is not None or search is None):
            raise ValueError('search_latency "live" needs the search and the live speed (speed=None)')
        if not self.live_latency and not (isinstance(search_latency, int) and search_latency >= 0):
            raise ValueError(f'search_latency must be a number of ticks (at least 0) or "live", not {search_latency!r}')
        if self.live_latency:
            from speedLogger import LiveTiming
            self.live_speed = LiveTiming(default=TICKS_PER_STEP, low=4, high=self.max_speed)
        elif speed is None:
            from speedLogger import LiveSpeed
            self.live_speed = LiveSpeed(default=TICKS_PER_STEP, low=4, high=self.max_speed)
        self._reported_speed: float | None = None
        self._reported_latency: int | None = None
        self.super_q_net = None
        if not self.single_model:
            self._load_super_pellet_model(SUPER_PELLET_MODEL_PATH)

        self.planner = None
        if search is not None:
            self._make_planner(search, search_max_sims, search_budget, search_temperature,
                               leaf_batch=search_leaf_batch, budgets_path=search_budgets,
                               latency=0 if self.live_latency else search_latency)

        if hybrid_mode:
            from decisionModule import DecisionModule
            self._astar = DecisionModule(state, log, hybrid_mode=True)
            print('[DQN] Hybrid mode enabled: falls back to A* when ghost within '
                  f'{HYBRID_GHOST_RADIUS} tiles')

    # ------------------------------------------------------------------
    # Model loading
    # ------------------------------------------------------------------

    def _load_model(self, checkpoint_path: str) -> None:
        loaded = torch.load(checkpoint_path, map_location='cpu', weights_only=False)
        self.env_version = int(loaded.get('env_version', 1))
        # Recorded by curc-pacbot-rl train_dqn.py (utils.checkpoint_single_model)
        self.single_model = bool(loaded.get('single_model', False))
        if self.env_version not in SUPPORTED_ENV_VERSIONS:
            raise ValueError(
                f'{checkpoint_path} was trained with environment version {self.env_version}, but '
                f'this bot only supports versions {SUPPORTED_ENV_VERSIONS}. Update dqn_module.py '
                f'to match curc-pacbot-rl/pacbot_rs/src/env.rs.')
        self.config: dict = loaded.get('config', {})
        model_name: str = self.config.get('model', 'QNetV2')
        # The slowest speed it was trained at (most game ticks per move)
        self.max_speed = int(self.config.get('max_speed', DEFAULT_MAX_SPEED))
        self.ghost_next_obs = bool(loaded.get('ghost_next_obs', False))
        # Trained with the lag channel (curc-pacbot-rl --latency_obs, utils.checkpoint_latency_obs):
        # the network is also told how late the robot carries out moves (latency())
        self.latency_obs = bool(loaded.get('latency_obs', self.config.get('latency_obs', False)))
        model_class = _model_class(model_name)
        # AlphaZero and PPO checkpoints (curc-pacbot-rl train_alphazero.py, train_ppo.py): a
        # policy and a value instead of Q values (models.is_policy_value); without search the bot
        # plays the policy's most likely move
        self.alphazero = _rl_models.is_policy_value(model_class)
        obs_shape = torch.Size([18, *OBS_SHAPE[1:]]) if self.latency_obs else OBS_SHAPE
        self.q_net = model_class(obs_shape, NUM_ACTIONS).to(self.device)
        self.q_net.load_state_dict(loaded['state_dict'])
        self.q_net = self.q_net.to(memory_format=torch.channels_last).eval()
        if self.alphazero and not self.single_model:
            raise ValueError(f'{checkpoint_path}: AlphaZero checkpoints are single-model')
        print(f'[DQN] Loaded {model_name} (iter={loaded.get("iter_num", loaded.get("moves", "?"))}, '
              f'env version {self.env_version}, '
              f'{"single model" if self.single_model else "with the super pellet model"}) '
              f'on {self.device}')

    def _load_super_pellet_model(self, path: Path) -> None:
        from safetensors.torch import load_file
        self.super_q_net = _dqn_models.QNetV2(OBS_SHAPE, NUM_ACTIONS).to(self.device)
        self.super_q_net.load_state_dict(load_file(str(path)))
        self.super_q_net.eval()
        print(f'[DQN] Loaded super pellet model {path.name} on {self.device}')

    def _make_planner(self, search: int | str, max_sims: int, budget: float,
                      temperature: float, leaf_batch: int | str | None = None,
                      budgets_path: str | None = None, latency: int = 0) -> None:
        if not self.single_model:
            raise ValueError('Search needs a single-model checkpoint (trained with --single-model)')
        if self.ghost_next_obs:
            raise ValueError('This checkpoint was trained with ghost-next observations, '
                             'which the bot does not build yet')
        import searchPlanner
        if self.alphazero:
            evaluator = searchPlanner.PolicyValueEvaluator(self.q_net, self.device)
        else:
            evaluator = searchPlanner.QNetworkEvaluator(self.q_net, self.device, temperature)
        sims = None
        sims_by_speed = None
        budget_leaf_batch: int | str = 1
        if search == 'auto':
            pass
        elif isinstance(search, int) or (isinstance(search, str) and search.isdigit()):
            sims = int(search)
        else:
            sims_by_speed, budget_leaf_batch = searchPlanner.load_budget(search, budgets_path)
        effective_batch = budget_leaf_batch if leaf_batch is None else leaf_batch
        self.planner = searchPlanner.SearchPlanner(
            evaluator, searchPlanner.search_settings(self.config, self.alphazero), self.env_version,
            sims=sims, max_sims=max_sims, budget=budget,
            sims_by_speed=sims_by_speed, leaf_batch=effective_batch, latency=latency,
            latency_obs=self.latency_obs)
        per_sim = self.planner.warm_up()
        threads = torch.get_num_threads() if self.device.type == 'cpu' else None
        thread_note = f', {threads} threads' if threads is not None else ''
        batch_note = f', leaf batch {effective_batch}' if effective_batch != 1 else ''
        if latency:
            batch_note += f', expecting moves up to {latency} ticks late'
        if sims_by_speed is not None:
            print(f'[DQN] Search: budget {search} ({self.planner.sims_for(4)} simulations per move at speed 4, '
                  f'{self.planner.sims_for(8)} at 8 and {self.planner.sims_for(14)} at 14'
                  f'{batch_note}{thread_note}; ~{per_sim * self.planner.sims_for(8) * 1000:.0f} ms at speed 8)')
        elif sims is None:
            print(f'[DQN] Search: {per_sim * 1000:.2f} ms per simulation, so '
                  f'{self.planner.sims_for(4)} simulations per move at speed 4, '
                  f'{self.planner.sims_for(8)} at 8 and {self.planner.sims_for(14)} at 14 '
                  f'({budget:.0%} of each move\'s time, at most {max_sims}{batch_note}{thread_note})')
        else:
            print(f'[DQN] Search: {sims} simulations per move ({per_sim * sims * 1000:.0f} ms'
                  f'{batch_note}{thread_note})')

    def _q_action(self, net: torch.nn.Module, obs: np.ndarray, mask: list[bool]) -> int:
        obs_t = torch.from_numpy(obs).unsqueeze(0).to(self.device)
        mask_t = torch.tensor(mask, dtype=torch.bool, device=self.device).unsqueeze(0)
        with torch.no_grad():
            q_vals = net(obs_t)        # (1, 5)
            if isinstance(q_vals, tuple):
                q_vals = q_vals[0]     # an AlphaZero network: the policy's logits
            q_vals[~mask_t] = -float('inf')
            return int(q_vals.argmax(dim=1).item())

    # ------------------------------------------------------------------
    # Hybrid-mode helper
    # ------------------------------------------------------------------

    SUPER_PELLET_CHASE_RADIUS = 20

    def _ghost_within_radius(self) -> bool:
        pr, pc = self.state.pacmanLoc.row, self.state.pacmanLoc.col
        for ghost in self.state.ghosts:
            if ghost.isFrightened():
                continue
            gr, gc = ghost.location.row, ghost.location.col
            if abs(pr - gr) + abs(pc - gc) <= HYBRID_GHOST_RADIUS:
                return True
        return False

    def _astar_targeting_nearby_super_pellet(self) -> bool:
        """Return True if A*'s current destination is a super pellet within 20 tiles."""
        dest = getattr(self._astar, 'destination', None)
        if dest is None:
            return False
        dr, dc = dest
        if dr not in SUPER_PELLET_ROWS or dc not in SUPER_PELLET_COLS:
            return False
        if not self.state.pelletAt(dr, dc):
            return False
        pr, pc = self.state.pacmanLoc.row, self.state.pacmanLoc.col
        return abs(pr - dr) + abs(pc - dc) <= self.SUPER_PELLET_CHASE_RADIUS

    def _any_ghost_frightened(self) -> bool:
        return any(ghost.isFrightened() for ghost in self.state.ghosts)

    # ------------------------------------------------------------------
    # Inference
    # ------------------------------------------------------------------

    def ticks_per_step(self) -> float:
        '''Pacman's speed to tell the network: fixed, or the live estimate'''
        if self.fixed_speed is not None:
            return self.fixed_speed
        if self.live_latency and self.live_speed.timing_measured:
            speed = self.live_speed.base_ticks  # the delay is the search's (search_latency)
        else:
            speed = self.live_speed.ticks_per_move
        if self.log and speed != self._reported_speed:
            source = 'measured' if self.live_speed.measured else 'assumed until a few moves are measured'
            if self.live_latency and self.live_speed.timing_measured:
                source = 'measured, without the delay'
            print(f'[DQN] Speed: {speed:g} game ticks per cell ({source})')
        self._reported_speed = speed
        return speed

    def search_latency(self) -> int | None:
        '''With live latency, the delay the search expects now (0 until enough moves are measured)'''
        if not self.live_latency:
            return None
        latency = self.live_speed.latency
        if self.log and latency != self._reported_latency:
            moves = len(self.live_speed.history)
            note = (f'measured over the last {moves} moves' if self.live_speed.timing_measured
                    else f'0 until {self.live_speed.timing_min_moves} moves are measured')
            print(f'[DQN] Robot delay: moves up to {latency} game ticks late ({note})')
        self._reported_latency = latency
        return latency

    def latency(self) -> int:
        '''How late the robot carries out moves, in game ticks: the live estimate or the fixed setting'''
        return self.live_speed.latency if self.live_latency else self.fixed_latency

    def get_direction(self) -> Directions:
        choice = self._choose()
        return self._search(*choice) if isinstance(choice, tuple) else choice

    def _search(self, state_bytes: bytes, speed: float, latency: int | None = None) -> Directions:
        '''Plays the move the search picks from these server bytes'''
        action = self.planner.plan(state_bytes, speed, latency=latency)
        if self.log:
            batch = f' (batch {self.planner.last_leaf_batch})' if self.planner.last_leaf_batch > 1 else ''
            print(f'[DQN] Search: {self.planner.last_sims} simulations{batch} in '
                  f'{self.planner.last_seconds * 1000:.0f} ms')
        return _ACTION_TO_DIR[action]

    def _choose(self) -> Directions | tuple[bytes, float, int | None]:
        '''
        The move to play, or, when the move is the search's, the (server bytes, speed, live
        latency or None) to search from: the decision loop runs the search in a worker thread.
        '''
        any_frightened = self._any_ghost_frightened()
        stay_in_astar = self._using_astar and self._astar_targeting_nearby_super_pellet()
        if self.hybrid_mode and (self._ghost_within_radius() or any_frightened or stay_in_astar):
            if not self._using_astar:
                self._using_astar = True
                if any_frightened:
                    print('[DQN] Hybrid: switching to A* (super pellet eaten, ghosts frightened)')
                else:
                    print('[DQN] Hybrid: switching to A* (ghost nearby)')
            self._astar.avoidance_map.updateMap(self.state)
            self._astar.avoidance_map.show_map()
            return self._astar.get_direction()

        if self.hybrid_mode and self._using_astar:
            self._using_astar = False
            print('[DQN] Hybrid: switching to RL (no frightened ghosts, ghost far)')
            DebugServer.instance.reset_cell_colors()
            DebugServer.instance.clear_path()

        speed = self.ticks_per_step()
        if self.planner is not None:
            # The state as the server sent it (it stays locked while the search runs)
            return self.state.serialize(), speed, self.search_latency()
        # Same split as training (utils.step_env_once): a single-model checkpoint
        # plays every state with the full observation; otherwise the trained
        # model only plays purgatory, with super pellets hidden and off limits,
        # and the fixed super pellet model plays the rest.
        if self.single_model:
            latency = self.latency() if self.latency_obs else None
            action = self._q_action(self.q_net, build_obs(self.state, ignore_super_pellets=False, ticks_per_step=speed,
                                                          latency=latency),
                                    action_mask(self.state))
        elif is_purgatory(self.state, self.env_version):
            action = self._q_action(self.q_net, build_obs(self.state, ignore_super_pellets=True, ticks_per_step=speed),
                                    purgatory_action_mask(self.state))
        else:
            action = self._q_action(self.super_q_net, build_obs(self.state, ignore_super_pellets=False, ticks_per_step=speed),
                                    action_mask(self.state))

        return _ACTION_TO_DIR[action]

    # ------------------------------------------------------------------
    # Main async loop (same interface as DecisionModule.decisionLoop)
    #
    # Two modes depending on low_level.connected:
    #   connected     — act once per server state update (gate on currTicks)
    #   not connected — one move per TICKS_PER_STEP (8) ticks = 1/3 s at
    #                   24 fps; ghosts move every 12 ticks (0.5 s)
    #
    # Calls send_direction only when the output direction changes.
    # ------------------------------------------------------------------

    async def decisionLoop(self) -> None:
        last_ticks = -1
        last_direction = Directions.NONE
        stuck_pos = None
        stuck_start = None
        unstuck_triggered = False
        last_move = 0.0

        while self.state.isConnected():
            if low_level.connected:
                # Physical robot: act once per server state update
                await asyncio.sleep(0)
                if self.state.currTicks == last_ticks:
                    continue
                last_ticks = self.state.currTicks
            else:
                # Simulation: one move per TICKS_PER_STEP ticks at 24 fps (1/3 s),
                # the speed the observation's channel 15 reports, counting the time the
                # last move's search took
                await asyncio.sleep(max(0.0, TICKS_PER_STEP / 24 - (time() - last_move)))
                last_move = time()
                last_ticks = self.state.currTicks

            if self.state.gameMode == GameModes.PAUSED or self.state.isGameOver():
                continue

            if len(self.state.writeServerBuf):
                continue

            self.state.lock()

            direction = self._choose()
            if isinstance(direction, tuple):
                # The search runs in a worker thread, so the client keeps receiving messages
                direction = await asyncio.to_thread(self._search, *direction)
            pacman_pos = (self.state.pacmanLoc.row, self.state.pacmanLoc.col)

            if self.log:
                print(f'[DQN] pos=({self.state.pacmanLoc.row},{self.state.pacmanLoc.col}) '
                      f'dir={direction.name}')

            if direction != Directions.NONE:
                self.state.queueAction(1, direction)

            self.state.unlock()

            if self.live_latency:
                # A wait the bot chose isn't the robot being late
                self.live_speed.set_waiting(direction == Directions.NONE)

            if direction != Directions.NONE:
                if pacman_pos != stuck_pos:
                    unstuck_triggered = False
                    stuck_pos = pacman_pos
                    stuck_start = time()
                elif not unstuck_triggered and (time() - stuck_start) >= 2.0:
                    unstuck_triggered = True
                    if not self.force_no_bot:
                        await unstuck(self.state, stuck_pos)
                        # unstuck() last sent the robot its own direction (x after the whole
                        # wiggle, or the one it moved away on), so send the next choice again
                        last_direction = None
            else:
                stuck_pos = None
                stuck_start = None
                unstuck_triggered = False

            if direction != last_direction:
                if not self.force_no_bot:
                    send_direction(direction)
                last_direction = direction
