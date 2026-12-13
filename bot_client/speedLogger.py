'''
Measures how many game ticks Pacman takes to move one cell, from the server's state
broadcasts, so the RL training and evaluation speeds (game ticks per Pacman move, 4 to 14
in training, 8 in the bot's simulation mode) can be matched to the physical robot.

Record while a game is played, then summarize:

	uv run python speedLogger.py record --out robot-run.csv     # Ctrl-C to stop
	uv run python speedLogger.py summarize robot-run.csv [more.csv ...]

`record` only listens (it never sends anything to the server), so it can run alongside any
client. The bot client can also record its own games with `--log-speed robot-run.csv`.

Each row of the CSV is one change of Pacman's cell, the game mode, lives or level. A move
is counted only between two adjacent cells with no pause, death or level change in between.
The robot may also choose to wait in place, which looks like a slow move, so the summary
reports the spread (percentiles), not just an average, and splits straight moves from turns.
When the bot client drives a physical robot, its log also has a `command` column, with a row
for each direction it sends the robot (n, s, e, w, or x to stop; unstuck:DIR for the unstuck
routine's), so the summary can leave out the moves the bot chose to wait in.

The summary ends with the robot's timing in the simulator's own units (estimate_timing): how
late it carries out its moves (the N of PACBOT_LATENCY_MAX and --search-latency, each move
0 to N ticks late) and how often a move stalls (PACBOT_STALL_PROB, each stall 24 to 120 extra
ticks), so a test session's numbers can be read against the scorings at those settings.
'''

import argparse
import bisect
import csv
import json
import statistics
import sys
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from struct import unpack_from
from typing import Iterable, Sequence

from gameState import GameModes, GameState

FIELDS = ['wall_time', 'tick', 'mode', 'row', 'col', 'lives', 'level']
COMMAND_FIELD = 'command'  # (only in logs made with commands=True)
STALL_MIN, STALL_MAX = 24, 120  # a stall's extra ticks in curc-pacbot-rl's scoring (PACBOT_STALL_MIN/MAX)
TIMING_MIN_MOVES = 12  # fewer clean moves than this give no timing estimate (as LiveTiming)
TICK_MODULUS = 1 << 16  # currTicks is a 2-byte counter
TRAINING_SPEEDS = range(4, 15)  # curc-pacbot-rl utils.TRAINING_SPEEDS
_FORMAT = GameState().format  # the server's state layout, as the bot client parses it


@dataclass(frozen=True)
class Event:
	wall_time: float
	tick: int
	mode: int
	row: int
	col: int
	lives: int
	level: int

	def key(self) -> tuple[int, int, int, int, int]:
		return (self.mode, self.row, self.col, self.lives, self.level)


def parse_state(message: bytes, wall_time: float) -> Event:
	'''The fields this tool needs from one server state broadcast'''
	unpacked = unpack_from(_FORMAT, message, 0)
	loc = unpacked[22]
	return Event(wall_time, unpacked[0], unpacked[2], (loc >> 8) & 0x3f, loc & 0x3f,
	             unpacked[8], unpacked[7])


@dataclass(frozen=True)
class Command:
	'''A direction the bot sent the robot (n, s, e, w, x to stop; unstuck:DIR from the unstuck routine)'''
	wall_time: float
	tick: int  # the game clock's latest broadcast when it was sent
	direction: str

	@property
	def unstuck(self) -> bool:
		return self.direction.startswith('unstuck:')


class SpeedLogger:
	'''
	Writes an event whenever Pacman's cell, the game mode, lives or level changes. With
	commands=True, the file has one more column, and command() adds a row for each direction
	sent to the robot (the state columns repeat the latest broadcast's)
	'''

	def __init__(self, path: str | Path, commands: bool = False) -> None:
		self._file = open(path, 'w', newline='', encoding='utf-8')
		self._writer = csv.writer(self._file)
		self._commands = commands
		self._writer.writerow(FIELDS + [COMMAND_FIELD] if commands else FIELDS)
		self._last: Event | None = None
		self._latest: Event | None = None  # the latest broadcast, changed or not
		self.events: list[Event] = []
		self.commands: list[Command] = []

	def observe(self, message: bytes, wall_time: float | None = None) -> None:
		event = parse_state(message, time.time() if wall_time is None else wall_time)
		self._latest = event
		if self._last is not None and event.key() == self._last.key():
			return
		self._last = event
		self.events.append(event)
		self._write(event, '')

	@property
	def commands_logged(self) -> bool:
		return self._commands

	def command(self, direction: str, wall_time: float | None = None) -> None:
		'''A direction sent to the robot now (only in a log made with commands=True)'''
		if not self._commands:
			return
		latest = self._latest or Event(0.0, 0, 0, 0, 0, 0, 0)
		wall = time.time() if wall_time is None else wall_time
		self.commands.append(Command(wall, latest.tick, direction))
		self._write(Event(wall, *(getattr(latest, k) for k in FIELDS[1:])), direction)

	def _write(self, event: Event, command: str) -> None:
		row = [f'{event.wall_time:.3f}', event.tick, event.mode, event.row, event.col, event.lives, event.level]
		self._writer.writerow(row + [command] if self._commands else row)
		self._file.flush()

	def close(self) -> None:
		self._file.close()


def read_events(path: str | Path) -> list[Event]:
	with open(path, newline='', encoding='utf-8') as f:
		return [Event(float(r['wall_time']), *(int(r[k]) for k in FIELDS[1:]))
		        for r in csv.DictReader(f) if not r.get(COMMAND_FIELD)]


def read_commands(path: str | Path) -> list[Command] | None:
	'''The directions sent to the robot, or None for a log made without them'''
	with open(path, newline='', encoding='utf-8') as f:
		reader = csv.DictReader(f)
		if COMMAND_FIELD not in (reader.fieldnames or []):
			return None
		return [Command(float(r['wall_time']), int(r['tick']), r[COMMAND_FIELD])
		        for r in reader if r[COMMAND_FIELD]]


@dataclass(frozen=True)
class Move:
	ticks: int
	seconds: float
	turn: bool  # direction differs from the previous counted move
	start: float = 0.0  # wall time Pacman entered the cell the move leaves


class MoveTracker:
	'''
	Ticks between consecutive cell entries, keeping only clean single-cell moves, from events
	given one at a time (each a change of cell, mode, lives or level, as SpeedLogger records them)
	'''

	def __init__(self) -> None:
		self._prev: Event | None = None
		self._entry: Event | None = None  # when Pacman entered its current cell, if usable
		self._last_dir: tuple[int, int] | None = None

	def add(self, curr: Event) -> Move | None:
		'''The move this event completes, if it completes a clean one'''
		prev, self._prev = self._prev, curr
		if prev is None:
			return None
		paused = curr.mode == GameModes.PAUSED or prev.mode == GameModes.PAUSED
		reset = (curr.lives, curr.level) != (prev.lives, prev.level)
		if paused or reset:
			self._entry, self._last_dir = None, None
			return None
		if (curr.row, curr.col) == (prev.row, prev.col):
			return None  # mode change between scatter and chase only
		step = (curr.row - prev.row, curr.col - prev.col)
		ticks = (curr.tick - prev.tick) % TICK_MODULUS
		if abs(step[0]) + abs(step[1]) != 1 or ticks > TICK_MODULUS // 2:
			self._entry, self._last_dir = None, None  # jump (missed frames, respawn) or counter reset
			return None
		move = None
		entry = self._entry
		if entry is not None and (prev.row, prev.col) == (entry.row, entry.col):
			span = (curr.tick - entry.tick) % TICK_MODULUS
			move = Move(span, curr.wall_time - entry.wall_time,
			            self._last_dir is not None and step != self._last_dir, entry.wall_time)
		self._entry, self._last_dir = curr, step
		return move


def moves(events: Sequence[Event]) -> list[Move]:
	'''Ticks between consecutive cell entries, keeping only clean single-cell moves'''
	tracker = MoveTracker()
	return [move for move in map(tracker.add, events) if move is not None]


class LiveSpeed:
	'''
	Pacman's speed during a game, in game ticks per cell, from the server's state broadcasts:
	the median of the last `window` clean moves (as moves() counts them), clamped to the speeds
	the network was trained at (`low`..`high`), since its speed input means nothing outside them.
	Until `min_moves` moves have been measured, it is `default` (the old fixed speed, 8).

	The median keeps the estimate steady through the odd slow move, like a wait the policy chose
	or a stall of the robot, and lets it follow a lasting change within a few moves.
	'''

	def __init__(self, default: float = 8, low: float = min(TRAINING_SPEEDS), high: float = max(TRAINING_SPEEDS),
	             window: int = 10, min_moves: int = 3) -> None:
		self.default, self.low, self.high = default, low, high
		self.min_moves = min_moves
		self.recent: deque[int] = deque(maxlen=window)
		self._tracker = MoveTracker()
		self._last: Event | None = None

	def observe(self, message: bytes, wall_time: float | None = None) -> None:
		'''One server state broadcast'''
		self.observe_event(parse_state(message, time.time() if wall_time is None else wall_time))

	def observe_event(self, event: Event) -> None:
		if self._last is not None and event.key() == self._last.key():
			return  # nothing moved: only changes count, as SpeedLogger records them
		self._last = event
		move = self._tracker.add(event)
		if move is not None:
			self._add(move.ticks)

	def _add(self, ticks: int) -> None:
		self.recent.append(ticks)

	@property
	def measured(self) -> bool:
		return len(self.recent) >= self.min_moves

	@property
	def ticks_per_move(self) -> float:
		if not self.measured:
			return self.default
		return min(self.high, max(self.low, statistics.median(self.recent)))


class LiveTiming(LiveSpeed):
	'''
	LiveSpeed, plus how late the robot carries out its moves, from a longer window of the same
	clean moves. It fits the model curc-pacbot-rl scores and searches with (PacmanGym.latency_max):
	each move takes the base speed plus a random 0 to `latency` extra ticks, spread evenly. So the
	fast end of the moves gives the base speed and their spread gives the latency: from the 10th
	and 70th percentiles (between them lies 60% of the spread, over the latency + 1 whole-tick
	values a delay can take), which a minority of long moves, like a stall, barely moves. In
	simulation, 60 moves put the latency within half a tick of the truth on average, and within
	2 ticks 90% of the time.

	A move the bot told Pacman to wait during says nothing about the robot, and enough of them
	read as delay, so they are left out (as waits() leaves them out of summarize): the bot reports
	each choice with set_waiting().

	Until `timing_min_moves` moves have been measured, the latency is 0 and the speed is
	LiveSpeed's (the median move).
	'''

	LOW_Q, HIGH_Q = 0.1, 0.7

	def __init__(self, *args, timing_window: int = 60, timing_min_moves: int = 12, max_latency: int = 16,
	             **kwargs) -> None:
		super().__init__(*args, **kwargs)
		self.history: deque[int] = deque(maxlen=timing_window)
		self.timing_min_moves = timing_min_moves
		self.max_latency = max_latency
		self._waiting = False  # the bot's last choice was to wait
		self._waited = False  # ... or one was, since Pacman entered its current cell

	def set_waiting(self, waiting: bool) -> None:
		'''The bot's choice, each time it makes one: to wait in place, or to move'''
		self._waiting = waiting
		self._waited |= waiting

	def observe_event(self, event: Event) -> None:
		prev = self._last
		super().observe_event(event)
		if prev is None or (event.row, event.col) != (prev.row, prev.col):
			self._waited = self._waiting

	def _add(self, ticks: int) -> None:
		super()._add(ticks)
		if not self._waited:
			self.history.append(ticks)

	@property
	def timing_measured(self) -> bool:
		return len(self.history) >= self.timing_min_moves

	def _quantiles(self) -> tuple[float, float]:
		ticks = sorted(self.history)
		return _percentile(ticks, self.LOW_Q), _percentile(ticks, self.HIGH_Q)

	@property
	def latency(self) -> int:
		'''The most extra ticks a move takes (each takes a random 0 to this many)'''
		if not self.timing_measured:
			return 0
		lo, hi = self._quantiles()
		return min(self.max_latency, max(0, round((hi - lo) / (self.HIGH_Q - self.LOW_Q) - 1)))

	@property
	def base_ticks(self) -> float:
		'''Ticks per cell without the delay, clamped to the trained speeds'''
		if not self.timing_measured:
			return self.ticks_per_move
		lo, _ = self._quantiles()
		return min(self.high, max(self.low, round(lo - self.LOW_Q * (self.latency + 1) + 0.5)))


def _uniform_quantiles(latency: int) -> tuple[float, float]:
	'''The 10th and 70th percentiles of a delay drawn evenly from the whole ticks 0 to latency'''
	ticks = [t for t in range(latency + 1) for _ in range(100)]
	return _percentile(ticks, LiveTiming.LOW_Q), _percentile(ticks, LiveTiming.HIGH_Q)


MAX_FIT_LATENCY = STALL_MIN - 1  # a longer delay would be a stall

@dataclass(frozen=True)
class TimingEstimate:
	'''
	The robot's timing in curc-pacbot-rl's model (PacmanGym latency_max, stall_prob): each move
	takes the base speed plus a random 0 to `latency` extra ticks, or, with probability
	stall_rate, a stall of STALL_MIN to STALL_MAX extra ticks instead
	'''
	moves: int  # clean moves measured (waits the bot chose left out)
	base_ticks: int
	latency: int
	stalls: tuple[int, ...]  # each stalled move's extra ticks
	between: int  # moves slower than the latency allows (by over 2 ticks) yet faster than a stall

	@property
	def stall_rate(self) -> float:
		return len(self.stalls) / self.moves


def estimate_timing(ticks: Sequence[int], stall_min: int = STALL_MIN) -> TimingEstimate | None:
	'''
	The timing model fit to the ticks per cell of clean moves, or None for fewer than
	TIMING_MIN_MOVES. A move taking stall_min or more ticks beyond the base speed is a stall;
	the latency and base speed are fit to the other moves' 10th and 70th percentiles, as
	LiveTiming fits them, which a minority of slow moves barely moves.
	'''
	if len(ticks) < TIMING_MIN_MOVES:
		return None
	ordered = sorted(ticks)
	# Stalls are rare, so the fast end of all moves is near the base speed to start with
	threshold = int(_percentile(ordered, LiveTiming.LOW_Q)) + stall_min
	normal = [t for t in ordered if t < threshold] or ordered
	lo, hi = _percentile(normal, LiveTiming.LOW_Q), _percentile(normal, LiveTiming.HIGH_Q)
	# The latency whose whole-tick delays spread the 10th and 70th percentiles as far apart as
	# the moves' (LiveTiming's formula, for a continuous delay, reads about 1 tick high at 0-8)
	expected = {n: _uniform_quantiles(n) for n in range(MAX_FIT_LATENCY + 1)}
	latency = min(expected, key=lambda n: (abs(expected[n][1] - expected[n][0] - (hi - lo)), n))
	base = round(lo - expected[latency][0])
	extra = [t - base for t in ordered]
	return TimingEstimate(len(ordered), base, latency, tuple(e for e in extra if e >= stall_min),
	                      sum(latency + 2 < e < stall_min for e in extra))


def waits(all_moves: Sequence[Move], commands: Sequence[Command]) -> list[bool]:
	'''
	Whether each move includes a wait the bot chose: the robot told to stop (x) at the move's
	start or during it. The unstuck routine's commands don't count (a stuck robot is stalled).
	'''
	sent = sorted((c for c in commands if not c.unstuck), key=lambda c: c.wall_time)
	times = [c.wall_time for c in sent]
	out = []
	for move in all_moves:
		end = move.start + move.seconds
		i = bisect.bisect_right(times, move.start)
		before = sent[i - 1].direction if i else None
		during = (c.direction for c in sent[i:bisect.bisect_left(times, end)])
		out.append(before == 'x' or 'x' in during)
	return out


def _percentile(sorted_values: Sequence[float], q: float) -> float:
	if len(sorted_values) == 1:
		return sorted_values[0]
	pos = q * (len(sorted_values) - 1)
	lo = int(pos)
	hi = min(lo + 1, len(sorted_values) - 1)
	return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (pos - lo)


def summarize(all_moves: Sequence[Move], out=sys.stdout, wait_flags: Sequence[bool] | None = None) -> dict:
	'''
	Prints the robot's ticks per cell, then its timing in the simulator's units. wait_flags (from
	waits(), when the log has the bot's commands) marks the moves to leave out of the timing.
	'''
	if not all_moves:
		print('No clean moves found (was Pacman moving, and the game unpaused?)', file=out)
		return {}
	ticks = sorted(m.ticks for m in all_moves)
	pct = {q: _percentile(ticks, q / 100) for q in (10, 25, 50, 75, 90)}
	stats = {'moves': len(ticks), **{f'p{q}': v for q, v in pct.items()}}
	print(f'{len(ticks)} moves. Game ticks per cell: median {pct[50]:g}, middle half '
	      f'{pct[25]:g}-{pct[75]:g}, middle 80% {pct[10]:g}-{pct[90]:g}', file=out)
	for label, group in (('straight', [m.ticks for m in all_moves if not m.turn]),
	                     ('after a turn', [m.ticks for m in all_moves if m.turn])):
		if group:
			stats[f'median_{label.split()[0]}'] = statistics.median(group)
			print(f'  {label}: {len(group)} moves, median {statistics.median(group):g}', file=out)
	timed = [m for m in all_moves if m.seconds > 0]
	if timed:
		fps = sum(m.ticks for m in timed) / sum(m.seconds for m in timed)
		stats['ticks_per_second'] = fps
		print(f'  game clock: {fps:.1f} ticks/s (server config GameFPS is normally 24)', file=out)

	print('Histogram (ticks per cell):', file=out)
	counts: dict[int, int] = {}
	for t in ticks:
		counts[t] = counts.get(t, 0) + 1
	cap = int(pct[90] * 2) + 1  # long waits are listed together
	shown = {t: c for t, c in counts.items() if t <= cap}
	longer = sum(c for t, c in counts.items() if t > cap)
	width = max(shown.values(), default=1)
	for t in sorted(shown):
		print(f'  {t:4d} {"#" * max(1, round(40 * shown[t] / width))} {shown[t]}', file=out)
	if longer:
		print(f'  >{cap:3d} {longer} (waiting in place, or very slow moves)', file=out)

	stats.update(_summarize_timing(all_moves, out, wait_flags, stats.get('ticks_per_second')))

	low, high = TRAINING_SPEEDS.start, TRAINING_SPEEDS.stop - 1
	if 'base_ticks' in stats:
		# The speed the network is told is the one without the lag (as --search-latency live
		# tells it), so that is the one to compare: a lagging robot's slow moves aren't a speed
		base = stats['base_ticks']
		print(f'Training speeds cover {low}-{high} ticks per move; the robot\'s base speed (its moves '
		      f'without the lag) is {base}.', file=out)
		outside = not low <= base <= high
	else:
		lo, hi = round(pct[10]), round(pct[90])
		print(f'Training speeds cover {low}-{high} ticks per move; the robot\'s middle 80% is {lo}-{hi}.', file=out)
		outside = hi > high or lo < low
	if outside:
		print('  The robot is outside the trained range: consider widening random_ticks_per_step in training.',
		      file=out)
	return stats


def _summarize_timing(all_moves: Sequence[Move], out, wait_flags: Sequence[bool] | None,
                      fps: float | None) -> dict:
	print('In the simulator\'s units (curc-pacbot-rl scoring and --search-latency):', file=out)
	if wait_flags is None:
		measured = [m.ticks for m in all_moves]
		print('  (no command log: a wait the bot chose looks like a slow move, and a long one like '
		      'a stall, so the stall rate is an upper bound; record with the bot client\'s '
		      '--log-speed while it drives the robot to log its commands)', file=out)
	else:
		measured = [m.ticks for m, w in zip(all_moves, wait_flags) if not w]
		print(f'  {len(all_moves) - len(measured)} of {len(all_moves)} moves left out: the bot '
		      'told the robot to stop during them', file=out)
	est = estimate_timing(measured)
	if est is None:
		print(f'  Too few moves for a timing estimate (need {TIMING_MIN_MOVES}).', file=out)
		return {}
	per_s = fps or 24
	print(f'  Lag: each move 0-{est.latency} ticks late (pass --search-latency {est.latency}, '
	      f'PACBOT_LATENCY_MAX={est.latency}), at a base speed of {est.base_ticks} ticks per cell', file=out)
	n = len(est.stalls)
	print(f'  Stalls ({STALL_MIN}+ extra ticks): {n} of {est.moves} moves, {est.stall_rate:.2%} '
	      f'(PACBOT_STALL_PROB={est.stall_rate:.4f}; scored at 0.5%, 1%, 2.5% and 7.5%)', file=out)
	if n:
		ordered = sorted(est.stalls)
		mid = statistics.median(ordered)
		print(f'    extra ticks: median {mid:g} ({mid / per_s:.1f} s), shortest {ordered[0]}, longest '
		      f'{ordered[-1]} ({ordered[-1] / per_s:.1f} s); the simulator draws {STALL_MIN}-{STALL_MAX}', file=out)
		longer = sum(e > STALL_MAX for e in ordered)
		if longer:
			print(f'    {longer} longer than the simulator\'s {STALL_MAX} ticks', file=out)
	if est.between:
		print(f'  {est.between} moves ({est.between / est.moves:.1%}) fall between the lag and a stall: '
		      'slow moves the simulator\'s two kinds of delay don\'t have (or waits, without a command log)', file=out)
	if est.moves < 200:
		print(f'  Only {est.moves} moves: the stall rate is rough (a few hundred moves give it to within a '
		      'factor of about 1.5 at 1%).', file=out)
	return {'base_ticks': est.base_ticks, 'latency': est.latency, 'stall_rate': est.stall_rate,
	        'stalls': n, 'timed_moves': est.moves, 'between': est.between}


def record(url: str, out: str) -> None:
	from websockets.sync.client import connect  # type: ignore

	logger = SpeedLogger(out)
	print(f'Recording {url} to {out}; Ctrl-C to stop')
	try:
		with connect(url) as connection:
			while True:
				message = connection.recv()
				if isinstance(message, str):
					message = message.encode('ascii')
				logger.observe(message)
	except KeyboardInterrupt:
		pass
	finally:
		logger.close()
		print()
		summarize(moves(logger.events))


def _connect_url() -> str:
	config = json.loads((Path(__file__).resolve().parents[1] / 'config.json').read_text())
	return f'ws://{config["ServerIP"]}:{config["WebSocketPort"]}'


def main(argv: Sequence[str] | None = None) -> None:
	parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0].strip())
	sub = parser.add_subparsers(dest='command', required=True)
	rec = sub.add_parser('record', help='listen to the game server and log Pacman\'s moves')
	rec.add_argument('--out', required=True, help='CSV file to write')
	rec.add_argument('--url', default=None, help='websocket URL (default: from ../config.json)')
	summ = sub.add_parser('summarize', help='ticks per cell from one or more recordings')
	summ.add_argument('files', nargs='+')
	args = parser.parse_args(argv)

	if args.command == 'record':
		record(args.url or _connect_url(), args.out)
	else:
		all_moves: list[Move] = []
		flags: list[bool] | None = []
		for path in args.files:
			file_moves = moves(read_events(path))
			commands = read_commands(path)
			all_moves += file_moves
			if commands is None:
				flags = None  # one log without commands: no file's waits can be told apart
			elif flags is not None:
				flags += waits(file_moves, commands)
		summarize(all_moves, wait_flags=flags)


if __name__ == '__main__':
	main()
