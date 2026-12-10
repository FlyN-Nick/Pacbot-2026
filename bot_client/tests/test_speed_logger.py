import csv
import io
import random
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

import pacbotClient
from gameState import GameModes, GameState
import low_level
from speedLogger import (FIELDS, STALL_MAX, STALL_MIN, Command, Move, SpeedLogger, estimate_timing, moves,
                         read_commands, read_events, summarize, waits)

try:
    import pacbot_rs
    HAVE_STALLS = hasattr(pacbot_rs, "PacmanGym") and hasattr(pacbot_rs.PacmanGym, "stall_prob")
except ImportError:
    HAVE_STALLS = False


def timed_moves(base: int, latency: int, stall: float, n: int, seed: int = 0) -> list[int]:
    """Ticks per cell in the simulator's model: base plus 0 to latency, or a 24-120 tick stall"""
    rng = random.Random(seed)
    return [base + (rng.randint(STALL_MIN, STALL_MAX) if rng.random() < stall else rng.randint(0, latency))
            for _ in range(n)]


def message(tick: int, row: int, col: int, mode=GameModes.CHASE, lives=3, level=1) -> bytes:
    state = GameState()
    state.currTicks = tick
    state.gameMode = mode
    state.currLives = lives
    state.currLevel = level
    state.pacmanLoc.row, state.pacmanLoc.col = row, col
    return state.serialize()


class SpeedLoggerTests(unittest.TestCase):
    def record(self, frames) -> list:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run.csv"
            logger = SpeedLogger(path)
            for i, frame in enumerate(frames):
                logger.observe(message(*frame[:3], **frame[3] if len(frame) > 3 else {}),
                               wall_time=i / 24)
            logger.close()
            events = read_events(path)
        # The file keeps everything, with wall-clock times to the millisecond
        self.assertEqual([replace(e, wall_time=0) for e in events],
                         [replace(e, wall_time=0) for e in logger.events])
        for read, logged in zip(events, logger.events):
            self.assertAlmostEqual(read.wall_time, logged.wall_time, places=3)
        return moves(events)

    def walk(self, start_tick: int, cells, ticks_per_cell, **kw):
        '''One frame per tick while Pacman walks through cells'''
        frames, tick = [], start_tick
        for (row, col), n in zip(cells, ticks_per_cell):
            for _ in range(n):
                frames.append((tick % 65536, row, col, kw))
                tick += 1
        return frames, tick

    def test_counts_ticks_spent_in_each_cell(self):
        cells = [(23, 13), (23, 14), (23, 15), (23, 16), (22, 16), (21, 16)]
        frames, _ = self.walk(100, cells, [8, 9, 10, 12, 8, 8])
        result = self.record(frames)
        # The first cell's entry isn't seen and the last cell isn't left
        self.assertEqual([m.ticks for m in result], [9, 10, 12, 8])
        self.assertEqual([m.turn for m in result], [False, False, True, False])

    def test_pauses_deaths_and_jumps_break_the_count(self):
        frames, tick = self.walk(0, [(5, 1), (5, 2), (5, 3)], [8, 8, 8])
        frames.append((tick, 5, 3, {"mode": GameModes.PAUSED}))  # paused in (5, 3)
        more, tick = self.walk(tick + 50, [(5, 4), (5, 5), (5, 6)], [8, 8, 8])
        frames += more
        more, tick = self.walk(tick, [(23, 13), (23, 14), (23, 15)], [8, 8, 8], lives=2)
        frames += more  # died: respawned, lives changed
        more, tick = self.walk(tick, [(23, 17), (23, 18), (23, 19)], [8, 8, 8], lives=2)
        frames += more  # skipped a cell (missed frames)
        result = self.record(frames)
        self.assertEqual([m.ticks for m in result], [8, 8, 8, 8])

    def test_tick_counter_wraps(self):
        frames, _ = self.walk(65530, [(5, 1), (5, 2), (5, 3), (5, 4)], [8, 9, 10, 8])
        self.assertEqual([m.ticks for m in self.record(frames)], [9, 10])

    def test_summary_flags_speeds_outside_training(self):
        frames, _ = self.walk(0, [(5, c) for c in range(1, 12)], [18] * 11)
        out = io.StringIO()
        stats = summarize(self.record(frames), out=out)
        self.assertEqual(stats["p50"], 18)
        self.assertAlmostEqual(stats["ticks_per_second"], 24)
        self.assertIn("outside the trained range", out.getvalue())

    def test_client_option(self):
        self.assertEqual(pacbotClient.parse_args(["--log-speed", "x.csv"]).log_speed, "x.csv")
        self.assertIsNone(pacbotClient.parse_args([]).log_speed)


    def test_logs_without_commands_are_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run.csv"
            logger = SpeedLogger(path)
            logger.observe(message(5, 5, 1), wall_time=0.0)
            logger.command("n", wall_time=0.1)  # ignored: not a command log
            logger.close()
            with open(path, newline="") as f:
                rows = list(csv.reader(f))
            self.assertEqual(rows, [FIELDS, ["0.000", "5", str(int(GameModes.CHASE)), "5", "1", "3", "1"]])
            self.assertIsNone(read_commands(path))

    def test_command_rows_are_kept_apart_from_the_events(self):
        frames, _ = self.walk(0, [(5, c) for c in range(1, 6)], [8] * 5)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run.csv"
            logger = SpeedLogger(path, commands=True)
            for i, frame in enumerate(frames):
                logger.observe(message(*frame[:3]), wall_time=i / 24)
                if i == 10:
                    logger.command("e", wall_time=i / 24)
            logger.command("unstuck:x", wall_time=2.0)
            logger.close()
            self.assertEqual(read_events(path), [replace(e, wall_time=round(e.wall_time, 3)) for e in logger.events])
            self.assertEqual([(c.tick, c.direction, c.unstuck) for c in read_commands(path)],
                             [(10, "e", False), (len(frames) - 1, "unstuck:x", True)])
            self.assertEqual([m.ticks for m in moves(read_events(path))], [8, 8, 8])

    def test_moves_the_bot_chose_to_wait_in(self):
        found = [Move(8, 1.0, False, start) for start in (0.0, 1.0, 2.0, 3.0, 4.0)]
        commands = [Command(0.5, 0, "e"), Command(1.5, 0, "x"), Command(2.5, 0, "e"), Command(4.2, 0, "unstuck:x")]
        # x sent during the second move and in effect at the third's start; unstuck's don't count
        self.assertEqual(waits(found, commands), [False, True, True, False, False])

    def test_robot_commands_reach_the_log(self):
        sent = []

        class Socket:
            def sendall(self, data):
                sent.append(data)
        saved = low_level.s, low_level.connected, low_level.on_send
        try:
            low_level.s, low_level.connected = Socket(), True
            logged = []
            low_level.on_send = logged.append
            low_level.send_direction(low_level.Directions.UP)
            low_level.send_direction(low_level.Directions.NONE, unstuck=True)
            self.assertEqual(sent, [b"n\n", b"x\n"])
            self.assertEqual(logged, ["n", "unstuck:x"])
        finally:
            low_level.s, low_level.connected, low_level.on_send = saved


class TimingEstimateTests(unittest.TestCase):
    def test_recovers_the_simulators_lag_and_stalls(self):
        for latency in (0, 2, 4, 8, 12, 16):
            for stall in (0.0, 0.01, 0.075):
                with self.subTest(latency=latency, stall=stall):
                    est = estimate_timing(timed_moves(8, latency, stall, 2000, seed=latency))
                    self.assertLessEqual(abs(est.latency - latency), 1)
                    self.assertLessEqual(abs(est.base_ticks - 8), 1)
                    self.assertAlmostEqual(est.stall_rate, stall, delta=0.25 * stall + 0.003)
                    self.assertTrue(all(STALL_MIN - 1 <= e <= STALL_MAX + 1 for e in est.stalls))

    def test_range_warning_uses_the_speed_without_the_lag(self):
        def warned(base, latency):
            ticks = timed_moves(base, latency, 0.0, 300, seed=base)
            out = io.StringIO()
            stats = summarize([Move(t, t / 24, False, i) for i, t in enumerate(ticks)], out=out,
                              wait_flags=[False] * len(ticks))
            self.assertEqual(stats["base_ticks"], base)
            self.assertIn(f"base speed (its moves without the lag) is {base}", out.getvalue())
            return "outside the trained range" in out.getvalue()
        # Raw move times reach 18 here, past the trained 14, but the speed itself is 10
        self.assertFalse(warned(10, 8))
        self.assertTrue(warned(16, 0))
        self.assertTrue(warned(3, 2))

    def test_too_few_moves(self):
        self.assertIsNone(estimate_timing([8] * 11))

    def test_summary_reports_simulator_units(self):
        ticks = timed_moves(8, 8, 0.02, 500)
        out = io.StringIO()
        stats = summarize([Move(t, t / 24, False, i) for i, t in enumerate(ticks)], out=out,
                          wait_flags=[False] * len(ticks))
        text = out.getvalue()
        self.assertIn(f"Lag: each move 0-{stats['latency']} ticks late", text)
        self.assertIn("PACBOT_STALL_PROB=", text)
        self.assertNotIn("no command log", text)
        self.assertLessEqual(abs(stats["latency"] - 8), 1)
        self.assertAlmostEqual(stats["stall_rate"], 0.02, delta=0.01)
        out = io.StringIO()
        summarize([Move(t, t / 24, False) for t in ticks], out=out)
        self.assertIn("no command log", out.getvalue())


@unittest.skipUnless(HAVE_STALLS, "needs --extra search (pacbot_rs with stall_prob)")
class FromTheRustGameTests(unittest.TestCase):
    """The Rust game the scoring plays, late and stalling by known amounts, logged as the bot logs a robot"""

    def session(self, latency: int, stall: float, steps: int = 3000, seed: int = 0) -> list[int]:
        config = pacbot_rs.PacmanGymConfiguration({
            "random_start": False, "random_ticks": True,  # (as curc-pacbot-rl utils.speed_configuration)
            "random_ticks_per_step_min": 8, "random_ticks_per_step_max": 8})
        env = pacbot_rs.PacmanGym(config, seed=seed)
        env.full_game = True
        env.latency_max = latency
        env.stall_prob, env.stall_min, env.stall_max = stall, STALL_MIN, STALL_MAX
        rng = random.Random(seed)
        with tempfile.TemporaryDirectory() as tmp:
            logger = SpeedLogger(Path(tmp) / "run.csv", commands=True)
            last, t = None, 0
            for _ in range(steps):
                t += 1
                logger.observe(bytes(env.game_state_bytes()), wall_time=t)
                if env.is_done():
                    env.reset(config)
                    last = None
                    continue
                legal = [a for a, ok in enumerate(env.action_mask()) if ok and a != 0] or [0]
                action = 0 if rng.random() < 0.1 else rng.choice(legal)  # waits now and then
                direction = "x" if action == 0 else str(action)
                if direction != last:
                    logger.command(direction, wall_time=t + 0.5)
                    last = direction
                env.step(action)
            logger.close()
        found = moves(logger.events)
        return [m.ticks for m, w in zip(found, waits(found, logger.commands)) if not w]

    def test_measures_the_games_own_lag_and_stalls(self):
        for latency, stall in ((0, 0.0), (2, 0.01), (8, 0.0), (8, 0.025), (8, 0.075), (16, 0.01)):
            with self.subTest(latency=latency, stall=stall):
                est = estimate_timing(self.session(latency, stall))
                self.assertLessEqual(abs(est.latency - latency), 2)
                self.assertLessEqual(abs(est.base_ticks - 8), 1)
                # Stalls that end in a lost life aren't clean moves, so the rate reads a little low
                self.assertGreaterEqual(est.stall_rate, 0.6 * stall - 0.002)
                self.assertLessEqual(est.stall_rate, 1.3 * stall + 0.004)


if __name__ == "__main__":
    unittest.main()
