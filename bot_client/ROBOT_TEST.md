# Robot timing test

The bot can play two models: `exp20`, the default, which is best when the robot moves on time, and `exp25`, which is best when the robot carries out its moves late or stalls now and then. Which one to play at the event depends on two numbers only the real robot can give:

- **Lag:** how late the robot carries out a move, in game ticks (1 tick is about 42 ms). The simulator models it as each move starting a random 0 to N ticks late.
- **Stall rate:** the share of moves on which the robot freezes for 1 to 5 seconds (24 to 120 ticks).

This session measures both, in the simulator's own units, so they read straight against the full-game scorings in the table below. You need the bot client set up with the search (`uv sync --extra search`, see the [README](README.md)).

## 1. Dry run on the Mac, without the robot

First check the Mac itself: that the search fits in a move's time, and that the logging works. Start the game server (`cd server && go run .`), then:

```sh
cd bot_client
uv run --extra search python pacbotClient.py --strategy rl --model exp25 --search-latency live --log-speed dryrun.csv --force_no_bot
```

Start the game with START in the game visualizer (`cd web_client && npm run dev`, see the [main README](../README.md)). Let it play a game or two, stop it with Ctrl-C, and summarize:

```sh
uv run python speedLogger.py summarize dryrun.csv
```

In simulation, Pacman moves exactly when the bot sends a move, every 8 ticks. So the summary should show a base speed of 7–8 and `Lag: each move 0-0 ticks late` (0–1 at most). The bot's own waits show up as moves "between the lag and a stall", and the longer ones as stalls, because simulation has no command log to leave them out: 10 minutes on an M2 Max read base 7, lag 0–1 and 1.7% "stalls", all of them waits. A larger lag means the search is taking longer than a move's time on this Mac, and the robot would be late for that reason alone. If you see that, run again with `--debug`, which prints each move's simulations and time, and tell whoever runs the training before the event. The log says "no command log" here, because no robot is connected. That is expected.

## 2. The robot session

Set up the game server, camera (CV) client, dashboard and robot as in the [main README](../README.md), then drive the robot with the bot client itself, logging its moves:

```sh
uv run --extra search python pacbotClient.py --strategy rl --model exp25 --search-latency live --log-speed robot-1.csv
```

- **Use the bot client's `--log-speed`, not `speedLogger.py record`.** With the robot connected, the bot's log has one more column: every direction it sends the robot (`n`, `s`, `e`, `w`, `x` to stop). That's how the summary tells a wait the bot chose apart from a stall. Without that column, a long wait counts as a stall, and the stall rate is only an upper bound.
- **Drive for at least 15–20 minutes** in all. Stalls are rare, so the stall rate needs many moves.
- **Several shorter sessions are fine.** Use a new file for each (`robot-1.csv`, `robot-2.csv`, ...) and summarize them together:

  ```sh
  uv run python speedLogger.py summarize robot-1.csv robot-2.csv robot-3.csv
  ```

  Every file needs the command column. If one doesn't, the summary can't leave out waits in any of them.
- Play as you would at the event: the same arena, battery, Wi-Fi and model. The lag comes from the robot, the camera and the network, so measure it the way it will be at the event.

## 3. Reading the summary

The end of the summary gives the numbers to use. For example, from a simulated robot 0–8 ticks late with 1% stalls:

```
In the simulator's units (curc-pacbot-rl scoring and --search-latency):
  255 of 2584 moves left out: the bot told the robot to stop during them
  Lag: each move 0-7 ticks late (pass --search-latency 7, PACBOT_LATENCY_MAX=7), at a base speed of 9 ticks per cell
  Stalls (24+ extra ticks): 21 of 2329 moves, 0.90% (PACBOT_STALL_PROB=0.0090; scored at 0.5%, 1%, 2.5% and 7.5%)
    extra ticks: median 78 (2.0 s), shortest 39, longest 117 (3.1 s); the simulator draws 24-120
  1 moves (0.0%) fall between the lag and a stall: slow moves the simulator's two kinds of delay don't have (or waits, without a command log)
Training speeds cover 4-14 ticks per move; the robot's base speed (its moves without the lag) is 9.
```

- **Lag** is the N in "0 to N ticks late". It's fit to whole ticks to within about 1 tick, so the 0–7 above, from a robot truly 0–8 ticks late, is as close as it gets.
- **Stalls** is the stall rate. The line also shows how long the stalls lasted, against the 1–5 s the simulator draws.
- **Moves "between the lag and a stall"**, if the summary lists any: moves slower than the lag allows but shorter than a stall, such as slow turns. The simulator has no such moves. A few percent is fine. Many means the robot is slow in a way the scorings don't model, so tell the training side.
- **Base speed** is the robot's speed without the lag. If it falls outside the trained 4–14 ticks per cell, the summary says so.

## 4. Which model

Full games, 48 seeds at each of 11 speeds (528 games per cell), search budget `mac-graph-b8`, with the search expecting the delay (as `--search-latency live` does). The best in each row is in bold, except at 0–2 ticks late, where the two are within noise:

| Robot | exp25 | exp22 | exp20 |
|---|---|---|---|
| On time | 30,367 | | **32,092** |
| 0–2 ticks late | 24,838 | | 25,249 |
| 0–4 ticks late | **21,745** | | 18,893 |
| 0–8 ticks late | **14,744** | 14,730 | 10,928 |
| 0–8 ticks late + 0.5% stalls | 12,143 | **12,182** | 8,936 |
| 0–8 ticks late + 1% stalls | 10,550 | **10,634** | 7,843 |
| 0–8 ticks late + 2.5% stalls | 7,385 | **7,649** | 5,439 |
| 0–8 ticks late + 7.5% stalls | 3,444 | 3,555 | 2,595 |

- **exp25 and exp22 are tied.** exp25 is exp20 fine-tuned with the robot 0–8 ticks late. exp22 was trained that way from the start. Their differences are within noise in every row, so the bot ships exp25.
- **exp21, trained with frequent stalls (7.5%), is best only at 7.5% stalls** (4,221). It loses to exp25 and exp22 at every gentler rate, so it only makes sense for a robot that stalls on about 1 move in 13.
- **Measured lag of 0 ticks:** play exp20 (`--model exp20`, the default), which leads exp25 by about 1,200–1,700.
- **1–2 ticks:** play either. Their scores are within noise.
- **About 3 ticks or more, at any stall rate up to 2.5%:** play exp25, which leads exp20 by about 2,900 at 0–4 ticks late and 1,900–3,800 at 0–8.
- **Unsure:** play exp25. It gives up little if the robot is on time and gains more if it isn't.
- **The server's fixed ghost rule barely changes this.** The 0–4 row is scored with it ([angry ghosts keep chasing from 20 pellets on](https://github.com/Pacbot-Competition/Pacbot-2/pull/22)), and the other rows without it. Rescored with it, on time and 0–8 ticks late without stalls, exp20 and exp25 moved by about 2% or less.

## 5. Using the numbers

- **Choose the model** with `--model exp20` or `--model exp25`.
- **Tell the search the lag:** `--search-latency live` measures it during the game, from the same move times. `--search-latency N` fixes it at the N the summary gave. Live adapts if the lag changes during the event, and in simulation it measured the delay within half a tick on average. A fixed N is steadier from the first move, since live expects no delay until it has measured 12 moves.
- **Send the summary to the training side**, especially the lag, the stall rate and the number of in-between moves. It lets the scorings be rerun at the robot's own settings, and shows whether any new training is worth it.

## Limitations

- **Stalls that end in a lost life aren't counted.** A ghost can catch the robot while it is frozen, and a move that ends in a death isn't a clean move. So the stall rate reads a little low: about 7.0% for a true 7.5% in simulation, and less at gentler rates.
- **15 minutes gives the stall rate only to about ±0.4% at 1%.** In simulation, 15-minute sessions with a true 1% read between 0.65% and 1.45%. The lag is much steadier: within 1 tick from 0–0 to 0–16. Longer driving narrows the stall rate.
- **Slow turns and other in-between moves count toward the lag fit.** The lag is fit to the 10th and 70th percentiles of the moves that aren't stalls, so a minority of slow turns barely changes it. But they show up in the in-between count, and the simulator doesn't model them.
- **Waits are only left out with the command log.** See section 2.
