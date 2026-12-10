from gameState import Directions
import socket
import asyncio
from typing import Callable

# Create the robot socket only when the executable asks to connect. This keeps
# importing the A* client safe on developer machines without robot hardware.
s: socket.socket | None = None

connected = False

# Called with each direction character sent to the robot (n, s, e, w, x; unstuck:DIR from
# unstuck()), as the bot client's --log-speed records them. None: nothing is called.
on_send: Callable[[str], None] | None = None

def connect(force_no_bot: bool = False):
    global connected, s
    if force_no_bot:
        print("[Low level] force_no_bot: skipping robot socket connection")
        connected = False
        return
    try:
        if s is None:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect("/tmp/pacbot.sock")
        connected = True
    except socket.error as e:
        print(f"[Low level] Could not connect to robot socket: {e}")
        connected = False

chars = {
    Directions.UP: 'n',
    Directions.DOWN: 's',
    Directions.RIGHT: 'e',
    Directions.LEFT: 'w',
    Directions.NONE: 'x'
}

def send_direction(direction: Directions, unstuck: bool = False) -> None:
    '''
    Send a movement direction to the low-level motor controller.
    Called only when the desired direction changes.
    '''
    if not connected:
        print("[Low level] Not connected to robot socket.")
        return

    try:
        if s is not None:
            s.sendall(f"{chars[direction]}\n".encode())
            if on_send is not None:
                on_send(f"unstuck:{chars[direction]}" if unstuck else chars[direction])
    except socket.error as e:
        print(f"[Low level] Could not send direction to robot socket: {e}")

async def unstuck(state, stuck_pos: tuple) -> None:
    '''
    Send all four directions in quick succession to try to free the robot if it's stuck.
    Exits early if pacbot moves away from stuck_pos.
    '''
    print(f"[Low level] UNSTUCK triggered at {stuck_pos}")
    for direction in [Directions.UP, Directions.DOWN, Directions.RIGHT, Directions.LEFT, Directions.NONE]:
        if (state.pacmanLoc.row, state.pacmanLoc.col) != stuck_pos:
            print("[Low level] Pacbot moved, exiting unstuck")
            break
        send_direction(direction, unstuck=True)
        await asyncio.sleep(0.2)
