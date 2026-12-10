# JSON (for reading config.json)
import json

# Asyncio (for concurrency)
import asyncio

# Websockets (for communication with the server)
from websockets.sync.client import connect, ClientConnection # type: ignore
from websockets.exceptions import ConnectionClosed # type: ignore
from websockets.typing import Data # type: ignore

# Game state
from gameState import GameState

# Decision modules
from decisionModule import DecisionModule

# Server messages
from serverMessage import *

# Terminal colors for formatting output text
from terminalColors import *

# Debug server
from debugServer import DebugServer

from pathfinding import find_path

#from RPi.GPIO import GPIO

# Argument parser for command-line arguments
import argparse
from pathlib import Path
from typing import Sequence

import sys

import numpy as np

from time import time

_RL_BEST_CHECKPOINTS = Path(__file__).resolve().parents[1] / 'curc-pacbot-rl' / 'src' / 'best_checkpoints'
# --model: the checkpoints in curc-pacbot-rl's best_checkpoints the bot can play by name
MODELS = {
	'exp20': str(_RL_BEST_CHECKPOINTS / 'exp20-az-graph-fresh' / 'model-latest.ckpt.pt'),
	'exp25': str(_RL_BEST_CHECKPOINTS / 'exp25-az-graph-ft-lat8' / 'model-latest.ckpt.pt'),
}
DEFAULT_CHECKPOINT = MODELS['exp20']
DEFAULT_BUDGETS = str(_RL_BEST_CHECKPOINTS / 'budgets.json')
DEFAULT_DQN_SEARCH = 'mac-graph-b8'
DEFAULT_SEARCH_THREADS = 4

# Get the connect URL from the config.json file
def getConnectURL() -> str:

	# Read the configuration file
	with open('../config.json', 'r', encoding='UTF-8') as configFile:
		config = json.load(configFile)

	# Return the websocket connect address
	return f'ws://{config["ServerIP"]}:{config["WebSocketPort"]}'


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
	parser = argparse.ArgumentParser(description='Pacbot client that is the brains of the operation')
	parser.add_argument('--debug', action='store_true', help='Enable debug mode, where the pathfinding is displayed')
	parser.add_argument('--games', type=int, default=-1, help='Number of games to run, -1 for infinite')
	parser.add_argument('--delay', type=int, default=0, help='Delay between games in milliseconds')
	parser.add_argument('--output', type=str, default='', help='Output file for scores')
	parser.add_argument('--strategy', choices=['astar', 'rl', 'hybrid', 'dqn'], default='astar',
	                    metavar='{astar,rl,hybrid}',
	                    help='Decision strategy (default: astar): astar; rl, a trained checkpoint of any kind '
	                    '(AlphaZero, PPO or DQN) with its search; or hybrid, the checkpoint with A* taking over near '
	                    'ghosts or while they are frightened. "dqn" is the old name for rl')
	parser.add_argument('--checkpoint', type=str, default=None,
	                    help='Path to checkpoint .pt file (default for rl/hybrid: exp20-az-graph-fresh)')
	parser.add_argument('--model', choices=sorted(MODELS), default=None,
	                    help='With rl/hybrid, instead of --checkpoint: exp20 (the default; best when the robot '
	                    'moves on time) or exp25 (exp20 fine-tuned with the robot 0-8 ticks late; best when it '
	                    'lags or stalls, with --search-latency live)')
	parser.add_argument('--competition_mode', action=argparse.BooleanOptionalAction, default=True,
	                    help='Suppress sending location updates to the game server (for physical competition use)')
	parser.add_argument('--force_no_bot', action='store_true',
	                    help='Skip robot socket connection (simulate without physical bot)')
	parser.add_argument('--speed', default='live',
	                    help='Pacman speed the DQN is told, in game ticks per cell: "live" (default) '
	                    'measures it during the game from the server broadcasts, or a fixed number '
	                    '(8 is the old fixed value)')
	parser.add_argument('--log-speed', metavar='CSV', default=None,
	                    help='Record the game ticks Pacman takes per cell to this file '
	                    '(summarize with: python speedLogger.py summarize CSV)')
	parser.add_argument('--search', default=None,
	                    help='DQN/AlphaZero: play every move with the Gumbel search through the Rust game '
	                    '(needs --extra search): "off" (default for astar), a named budget in '
	                    '--search-budgets (default "mac-graph-b8" for rl/hybrid), a number of '
	                    'simulations per move, or "auto" to scale them to Pacman\'s speed')
	parser.add_argument('--search-max-sims', type=int, default=512,
	                    help='With --search auto: the most simulations per move (default 512)')
	parser.add_argument('--search-budget', type=float, default=0.5,
	                    help='With --search auto: the share of a move\'s time to search for (default 0.5)')
	parser.add_argument('--search-temperature', type=float, default=0.3,
	                    help='With --search and a DQN: the move priors are its Q values over this (default 0.3)')
	parser.add_argument('--search-leaf-batch', type=int, default=None,
	                    help='With --search: simulations per network call (default: budget\'s rule, or 1)')
	parser.add_argument('--search-threads', type=int, default=DEFAULT_SEARCH_THREADS,
	                    help=f'With --search on CPU: PyTorch threads (default {DEFAULT_SEARCH_THREADS})')
	parser.add_argument('--search-latency', default='0', metavar='TICKS',
	                    help='With --search: how late the robot carries out a move, in game ticks (1 tick is '
	                    'about 42 ms); the search plans for moves landing a random 0 to TICKS late (default 0: on time). '
	                    '"live" measures it during the game, from the spread of Pacman\'s move times (needs --speed live)')
	parser.add_argument('--search-budgets', type=str, default=DEFAULT_BUDGETS,
	                    help='JSON file of named per-speed simulation budgets')
	args = parser.parse_args(argv)
	if args.strategy == 'dqn':  # its old name, from when the checkpoints were DQNs
		args.strategy = 'rl'
	if args.model is not None:
		if args.checkpoint is not None:
			parser.error('--model and --checkpoint both name the checkpoint: give one')
		if args.strategy not in ('rl', 'hybrid'):
			parser.error('--model needs --strategy rl or hybrid')
		args.checkpoint = MODELS[args.model]
	if args.strategy in ('rl', 'hybrid'):
		if args.checkpoint is None:
			args.checkpoint = DEFAULT_CHECKPOINT
		if args.search is None:
			args.search = DEFAULT_DQN_SEARCH
	elif args.search is None:
		args.search = 'off'
	if args.speed != 'live':
		try:
			args.speed = float(args.speed)
		except ValueError:
			parser.error(f'--speed must be "live" or a number of game ticks per cell, not {args.speed!r}')
		if args.speed <= 0:
			parser.error('--speed must be positive')
	if args.search not in ('off', 'auto'):
		try:
			args.search = int(args.search)
		except ValueError:
			try:
				with open(args.search_budgets, encoding='utf-8') as f:
					budgets = json.load(f)
			except OSError as exc:
				parser.error(f'--search budget {args.search!r}: could not read {args.search_budgets}: {exc}')
			if args.search not in budgets:
				valid = ', '.join(sorted(budgets))
				parser.error(f'--search must be "off", "auto", a number of simulations, or a budget ({valid}), not {args.search!r}')
		else:
			if args.search < 1:
				parser.error('--search needs at least 1 simulation')
	if args.search != 'off' and args.strategy == 'astar':
		parser.error('--search needs --strategy rl or hybrid')
	if args.search_max_sims < 1:
		parser.error('--search-max-sims must be at least 1')
	if not 0 < args.search_budget <= 1:
		parser.error('--search-budget must be in (0, 1]')
	if args.search_temperature <= 0:
		parser.error('--search-temperature must be positive')
	if args.search_leaf_batch is not None and args.search_leaf_batch < 1:
		parser.error('--search-leaf-batch must be at least 1')
	if args.search_threads < 1:
		parser.error('--search-threads must be at least 1')
	if args.search_latency != 'live':
		try:
			args.search_latency = int(args.search_latency)
		except ValueError:
			parser.error(f'--search-latency must be a number of game ticks or "live", not {args.search_latency!r}')
		if args.search_latency < 0:
			parser.error('--search-latency must be at least 0')
	elif args.speed != 'live':
		parser.error('--search-latency live needs --speed live (it measures the speed without the delay)')
	if args.search_latency and args.search == 'off':
		parser.error('--search-latency needs --search')
	if args.force_no_bot:
		args.competition_mode = False
	return args


def make_decision_module(args: argparse.Namespace, state: GameState) -> object:
	if args.strategy in ('rl', 'dqn', 'hybrid'):
		from dqn_module import DQNDecisionModule
		return DQNDecisionModule(state, getattr(args, 'checkpoint', None), args.debug,
		                        hybrid_mode=(args.strategy == 'hybrid'),
		                        force_no_bot=args.force_no_bot,
		                        speed=None if getattr(args, 'speed', 'live') == 'live' else args.speed,
		                        search=None if getattr(args, 'search', 'off') == 'off' else args.search,
		                        search_max_sims=getattr(args, 'search_max_sims', 512),
		                        search_budget=getattr(args, 'search_budget', 0.5),
		                        search_temperature=getattr(args, 'search_temperature', 0.3),
		                        search_leaf_batch=getattr(args, 'search_leaf_batch', None),
		                        search_threads=getattr(args, 'search_threads', DEFAULT_SEARCH_THREADS),
		                        search_budgets=getattr(args, 'search_budgets', None),
		                        search_latency=getattr(args, 'search_latency', 0))
	return DecisionModule(state, args.debug, force_no_bot=args.force_no_bot)

class PacbotClient:
	'''
	Sample implementation of a websocket client to communicate with the
	Pacbot game server, using asyncio.
	'''

	def __init__(self, connectURL: str, args: argparse.Namespace) -> None:
		'''
		Construct a new Pacbot client object
		'''

		# Connection URL (starts with ws://)
		self.connectURL: str = connectURL
		self.args = args

		# Private variable to store whether the socket is open
		self._socketOpen: bool = False

		# Connection object to communicate with the server
		self.connection: ClientConnection

		# Game state object to store the game information
		self.state: GameState = GameState(False if (args.games == 1 or args.competition_mode) else True)

		# Decision module (policy) to make high-level decisions
		self.decisionModule = make_decision_module(args, self.state)
  
		# list of scores for each game
		self.scores = []
  
		# timestamp of last game over
		self.last_game_over_time = time()

		# Optional record of how fast Pacman moves (see speedLogger.py)
		self.speedLogger = None
		if args.log_speed:
			import low_level
			from speedLogger import SpeedLogger
			# With the robot connected, the log also has the directions sent to it, so the
			# summary can leave out the moves the bot chose to wait in
			self.speedLogger = SpeedLogger(args.log_speed, commands=low_level.connected)
			if low_level.connected:
				low_level.on_send = self.speedLogger.command

	async def run(self) -> None:
		'''
		Connect to the server, then run
		'''

		# Connect to the websocket server
		await self.connect()

		try: # Try receiving messages indefinitely
			if self._socketOpen:
				await asyncio.gather(
					self.receiveLoop(),
					self.decisionModule.decisionLoop()
				)
		finally: # Disconnect once the connection is over
			await self.disconnect()

	async def connect(self) -> None:
		'''
		Connect to the websocket server
		'''

		# Connect to the specified URL
		try:
			self.connection = connect(self.connectURL)
			self._socketOpen = True
			self.state.setConnectionStatus(True)

		# If the connection is refused, log and return
		except ConnectionRefusedError:
			print(
				f'{RED}Websocket connection refused [{self.connectURL}]\n'
				f'Are the address and port correct, and is the '
				f'server running?{NORMAL}'
			)
			return

	async def disconnect(self) -> None:
		'''
		Disconnect from the websocket server
		'''

		# Close the connection
		if self._socketOpen:
			self.connection.close()
		self._socketOpen = False
		if self.speedLogger is not None:
			import low_level
			if low_level.on_send == self.speedLogger.command:
				low_level.on_send = None
			self.speedLogger.close()
			from speedLogger import moves, summarize, waits
			logged = moves(self.speedLogger.events)
			summarize(logged, wait_flags=waits(logged, self.speedLogger.commands)
			          if self.speedLogger.commands_logged else None)
			self.speedLogger = None
		self.state.setConnectionStatus(False)

	# Return whether the connection is open
	def isOpen(self) -> bool:
		'''
		Check whether the connection is open (unused)
		'''
		return self._socketOpen

	async def receiveLoop(self) -> None:
		'''
		Receive loop for capturing messages from the server
		'''

		# Receive values as long as the connection is open
		while self.isOpen():

			# Try to receive messages (and skip to except in case of an error)
			try:

				# Receive a message from the connection. The blocking recv()
				# runs in a worker thread so it does not stall the event loop
				# (and starve the decision loop)
				message: Data = await asyncio.to_thread(self.connection.recv)

				# Convert the message to bytes, if necessary
				messageBytes: bytes
				if isinstance(message, bytes):
					messageBytes = message # type: ignore
				else:
					messageBytes = message.encode('ascii') # type: ignore

				# Recorded before the state update, which skips messages while the state is locked
				if self.speedLogger is not None:
					self.speedLogger.observe(messageBytes)
				liveSpeed = getattr(self.decisionModule, 'live_speed', None)
				if liveSpeed is not None:
					liveSpeed.observe(messageBytes)

				# Update the state, given this message from the server
				should_resume = self.state.update(messageBytes)

				if self.state.isGameOver() and (time() - self.last_game_over_time > 10):
					self.scores.append(self.state.currScore)
					self.last_game_over_time = time()
					curr_num_games = len(self.scores)
					if self.args.games == curr_num_games:
						print(f'{RED}Simulation finished!{NORMAL}')
						print(f'{GREEN}Scores: {self.scores}{NORMAL}' if len(self.scores) > 1 else f'{GREEN}Score: {self.scores[0]}{NORMAL}')
						if len(self.scores) > 1:
							print(f'{GREEN}Average score: {int(np.mean(self.scores))}{NORMAL}')
							print(f'{GREEN}Standard deviation: {int(np.std(self.scores))}{NORMAL}')
						if self.args.output:
							with open(self.args.output, 'w') as f:
								f.write(str(self.scores))
						if not self.args.competition_mode:
							await debug_server.reset_game()
						await debug_server.pause_game()
						await self.disconnect()
						sys.exit(0)
					else:
						if self.args.games >= 10 and (curr_num_games % (self.args.games // 10) == 0):
							print(f'{PINK}Simulation {int(curr_num_games/self.args.games*100)}% complete, avg score: {int(np.mean(self.scores))}, std dev: {int(np.std(self.scores))}{NORMAL}')
						if self.args.delay > 0:
							await asyncio.sleep(self.args.delay / 1000)
						self.state.currLives = 3
						self.state.currLevel = 1
						if not self.args.competition_mode:
							await debug_server.reset_game()
				elif should_resume:
					await debug_server.resume_game()

				# Write a response back to the server if necessary. Sending is
				# paced by the per-message tick countdown, so it stays in this
				# loop (tied to inbound ticks); the blocking send() is offloaded
				# to a worker thread to keep the event loop responsive
				if self.state.writeServerBuf and self.state.writeServerBuf[0].tick():
					response: bytes = self.state.writeServerBuf.popleft().getBytes()
					if not self.args.competition_mode:
						await asyncio.to_thread(self.connection.send, response)

				# Free the event loop to allow another decision
				await asyncio.sleep(0)

			# Break once the connection is closed (clean or abnormal closures
			# both subclass ConnectionClosed)
			except ConnectionClosed as e:
				print(f'{RED}Connection lost...{NORMAL}', e)
				self.state.setConnectionStatus(False)
				self._socketOpen = False
				break

def gpio_init():
	print("Setting up GPIO")
	GPIO.setmode(GPIO.BCM)
	GPIO.setup(14, GPIO.OUT)
	GPIO.setup(15, GPIO.OUT)
	GPIO.setup(18, GPIO.OUT)

last_selected_pos = (1,1)
# Main function
async def main(args: argparse.Namespace):
	#gpio_init()
    
	# Start the debug server in the background
	global debug_server
	debug_server = DebugServer()
	asyncio.create_task(debug_server.run())
	DebugServer.instance = debug_server

	# Get the URL to connect to
	connectURL = getConnectURL()
	client = PacbotClient(connectURL, args)
	await client.run()
	
	# Once the connection is closed, end the event loop
	loop = asyncio.get_event_loop()
	loop.stop()


def report_rl_checkout() -> None:
	'''
	Warn if curc-pacbot-rl doesn't match what Pacbot-2026 records
	(see submoduleCheck.py); deliberate RL branches are used as-is.
	'''
	from pathlib import Path
	from submoduleCheck import check_rl_checkout

	result = check_rl_checkout(Path(__file__).resolve().parents[1])
	if result is None:
		return
	level, message = result
	color = YELLOW if level == 'warning' else CYAN
	print(f'{color}[RL] {message}{NORMAL}')


def run() -> None:
	import signal
	import low_level

	args = parse_args()
	report_rl_checkout()
	signal.signal(signal.SIGINT, signal.SIG_DFL)
	low_level.connect(force_no_bot=args.force_no_bot)
	asyncio.run(main(args))


if __name__ == '__main__':
	run()
