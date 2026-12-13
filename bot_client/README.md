# Sample bot client

This folder contains sample Python code for a high-level Pacbot client. Teams can adapt the navigation algorithm and robot communication to their needs.

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and use Python 3.11 or newer. Install a supported interpreter with `uv python install 3.11` (or another supported Python version). From the repository root, run the one-time setup if you haven't yet (see the main README): it checks out the RL model submodule and keeps it at the commit this repository records whenever you pull or switch branches.

```sh
sh scripts/setup.sh
cd bot_client
uv sync
```

`uv sync` and `uv run` rebuild the Rust search package (`--extra search`) by themselves when its source changes.

Run the default A* strategy in simulation mode with the game server running:

```sh
uv run python pacbotClient.py --force_no_bot
```

For RL play with batched Gumbel search (defaulting to `exp20-az-graph-fresh` and the `mac-graph-b8` per-speed budget, `leaf_batch=8`, 4 CPU threads), build the Rust search package and run:

```sh
uv sync --extra search
uv run --extra search python pacbotClient.py --strategy rl --force_no_bot
```

If the robot carries out its moves late or stalls now and then, play `exp25` instead, with the search expecting the delay it measures:

```sh
uv run --extra search python pacbotClient.py --strategy rl --model exp25 --search-latency live
```

`--model exp20` (the default) and `--model exp25` pick a checkpoint from `../curc-pacbot-rl/src/best_checkpoints` by name; `--checkpoint PATH` still plays any other. `exp25-az-graph-ft-lat8` is exp20 fine-tuned for 80M more moves with the robot 0–8 ticks late (240M moves in all). In full-game scoring (48 seeds at each of 11 speeds, `mac-graph-b8`):

| Robot | exp20 | exp25 |
|---|---|---|
| On time | **32,092** | 30,367 |
| 0–8 ticks late | 10,928 | **14,744** |
| 0–8 ticks late + 0.5% stalls (1–5 s each) | 8,936 | **12,143** |
| 0–8 ticks late + 1% stalls | 7,843 | **10,550** |

So keep exp20 for a robot that moves on time, and switch to exp25 once it lags. `python speedLogger.py summarize` gives a test session's lag and stall rate in these same units.

Or without search (`--search off`, using `--extra dqn` alone) or with a specific checkpoint:

```sh
uv sync --extra dqn
uv run --extra dqn python pacbotClient.py --strategy rl --search off --force_no_bot
```

The bot supports Python 3.11 and newer. The current compatibility checks cover Python 3.11–3.14. DQN availability depends on PyTorch wheels for the operating system and architecture; on Intel macOS, the configured PyTorch range supports Python 3.11–3.12.

Other useful files:

- `decisionModule.py`: A* decision module with an asynchronous loop and game state locking
- `dqn_module.py`: DQN decision module. It builds the same observations and action masks as the RL training environment, and plays the way the checkpoint was trained: a single-model checkpoint (trained with `--single-model`) plays every move; otherwise the checkpoint plays only in "purgatory" (no frightened ghosts, ghosts not close) under the environment version the checkpoint records, and `curc-pacbot-rl/src/checkpoints_known/superpelletmode.safetensors` plays the rest. `tests/test_obs_parity.py` checks this against the training environment, which it builds from Rust source (needs [Rust](https://www.rust-lang.org/tools/install)): `uv run --extra dqn --group parity python -m unittest tests.test_obs_parity`
- `searchPlanner.py`: plays every move with the Gumbel AlphaZero search the RL evaluations use, through curc-pacbot-rl's Rust game. The server's game state bytes load straight into the Rust game, so the search simulates the state the bot sees. It needs the Rust game, built from source (needs [Rust](https://www.rust-lang.org/tools/install)):

  ```sh
  uv sync --extra search
  uv run --extra search python pacbotClient.py --strategy rl --force_no_bot
  ```

  With `--strategy rl` (the old `--strategy dqn` still works) or `hybrid`, `--checkpoint` defaults to `../curc-pacbot-rl/src/best_checkpoints/exp20-az-graph-fresh/model-latest.ckpt.pt` and `--search` defaults to `mac-graph-b8` from `../curc-pacbot-rl/src/best_checkpoints/budgets.json` (94 simulations at speed 4 up to 462 at speed 14, `leaf_batch=8`, 4 CPU threads via `--search-threads 4`). `--search auto` instead scales simulations to `--search-budget 0.5` of a move's time up to `--search-max-sims 512`, `--search 128` fixes the count, and `--search off` plays the network directly; `--search-leaf-batch` overrides simulations per network call (1 when not set by a budget). `--search-latency TICKS` (default 0) makes the search plan for moves the robot carries out late: each simulated move waits a random 0 to TICKS game ticks (1 tick is about 42 ms) while the ghosts move on. In full-game scoring of exp20 with the robot late, a search expecting the delay scored about 2.9k higher at 0–2 ticks and 3.8k higher at 0–8 ticks than one that didn't, so set it to the robot's measured delay. 0 searches exactly as before. A wrong setting gains little: with the robot 0–2 ticks late, expecting 0–8 scored about the same as expecting none, and the reverse was nearly as bad. So `--search-latency live` measures the delay during the game instead, from the same server broadcasts as `--speed live` (`speedLogger.LiveTiming`): over the last 60 clean moves (leaving out those the bot chose to wait in), the fast end of Pacman's move times gives the speed without the delay (the network is told that one) and their spread gives the delay (the search expects that one), as the scoring's games have them. It expects no delay until 12 moves are measured. In simulation, it measured the delay within half a tick on average, also from the Rust game run late. With `--debug` it prints each change of the estimate. A checkpoint trained with curc-pacbot-rl `--latency_obs` (a network told the robot's delay as an 18th observation channel) is told that same delay, the fixed `--search-latency` or the live estimate, in every state the search evaluates and when it plays without search; other checkpoints get the 17 channels as before. It needs a `pacbot-rs` built from curc-pacbot-rl `d0af307` or later (`uv sync --extra search --reinstall-package pacbot-rs` once if yours is older). It needs a single-model checkpoint: a DQN (it drives the search through its Q values, over `--search-temperature 0.3`) or a policy and value checkpoint (AlphaZero or PPO: `PVNetV2`, `PVNetV2Wide`, `MazeGraphPVNet`, `MazeGraphPVNetWide`), which without `--search` plays its policy's most likely move. AlphaZero runs trained with PUCT search (`--search puct`) play with PUCT, the others with Gumbel search. The search plays full games, as the competition does and as the full-game evaluations search: from the lives and level the server sent, a lost life costs the death penalty and play goes on, and only losing the last life ends a simulated game. With `--debug` it prints each move's simulations and time. On a Mac the search runs on the CPU, not the GPU (MPS): Apple's GPU slows down while idle between moves. `tests/test_search.py` checks that a state loaded from the server's bytes plays out exactly like the original.
- `speedLogger.py`: measures how many game ticks Pacman takes to move one cell, to match the RL training speeds (4 to 14 ticks per move; the bot's simulation mode moves every 8) to the physical robot. Record a game, then summarize one or more recordings:

  ```sh
  uv run python speedLogger.py record --out robot-run.csv   # listens only; Ctrl-C to stop
  uv run python speedLogger.py summarize robot-run.csv
  ```

  `record` never sends anything to the server, so it can run next to any client, including at competition. The bot client can also record its own games with `--log-speed robot-run.csv` (rows are written as they happen, so the file is complete even if the client is killed; it prints the summary when it disconnects). The summary reports the spread of ticks per cell (median and percentiles, straight moves and moves after a turn separately), the game clock rate, and whether the robot's speed falls outside the trained range (its base speed with the lag taken out, once there are 12 moves). Waiting in place looks like a slow move, so the middle of the distribution is the robot's speed, and the long tail is mostly waiting.

  The summary ends with the robot's timing in the simulator's own units, the ones curc-pacbot-rl scores and trains with: how late it carries out its moves (`Lag: each move 0-N ticks late`, the N to pass as `--search-latency` and `PACBOT_LATENCY_MAX`) and how often a move stalls (`PACBOT_STALL_PROB`). The simulator's model is that each move takes the base speed plus a random 0 to N extra ticks, or, with the stall probability, a stall of 24 to 120 extra ticks (1 to 5 s) instead. So a move taking 24 or more ticks beyond the base speed counts as a stall, and the lag is fit to the other moves. The full-game scorings were run with the robot 0–8 ticks late and 0%, 0.5%, 1%, 2.5% and 7.5% stalls, so the stall rate reads straight against them. It also lists the stalls' lengths, and counts any moves slower than the lag but faster than a stall, which the simulator's two kinds of delay don't produce.

  **To measure the robot's lag and stall rate and choose the model to play, follow [ROBOT_TEST.md](ROBOT_TEST.md).** For a robot test, run the bot client itself with `--log-speed robot-run.csv` while it drives the robot. With the robot connected, its log has one more column: a row for each direction it sends the robot (`n`, `s`, `e`, `w`, `x` to stop; `unstuck:DIR` from the unstuck routine). The summary then leaves out the moves the bot told the robot to stop in, since a wait the bot chose otherwise looks exactly like a stall. Without that column (a log from `record`, or from the bot with no robot connected), a long wait counts as a stall, so the stall rate is only an upper bound. Logs without commands are written exactly as before. In simulation (the Rust game run late and stalling by known amounts, logged as the bot logs a robot, with 10% of moves waits), 3,000 steps (about 15 minutes of play at 8 ticks per cell) put the lag within 1 tick of the truth at every setting from 0–0 to 0–16, and the stall rate at 1% between 0.65% and 1.45% (10 sessions each). Stalls that end in a lost life aren't clean moves, so the rate reads a little low, about 7.0% at 7.5%. `tests/test_speed_logger.py` checks this.

  The DQN bot also measures the speed live: it tells the network (observation channel 15) the median of Pacman's last 10 clean moves, in game ticks per cell, clamped to the speeds the checkpoint was trained at (4 to its `max_speed`, 14 unless its config says otherwise), and assumes 8 until 3 moves have been measured. `--speed 8` (or any number) fixes the speed instead, as the bot did before. With `--debug` it prints the speed whenever it changes.
- `pacbotAgent.py`: upstream's minimal agent template (not used by this client)
- `gameState.py`: parsed game state and prediction helpers
- `walls.py`: binary maze walls, matching `initWalls` in the server
