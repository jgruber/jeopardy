"""Multi-room registry.

Each room owns:
  * its own Game instance (no shared state)
  * a display name and a passphrase that host + player must present

Socket fan-out is handled at the Socket.IO layer (see main._emit_state);
the Room dataclass itself carries no connection bookkeeping now that
the game protocol rides Socket.IO rooms.

Boots with one always-available default room (code STUDIOB, name "Studio B",
passphrase "jeopardy"). Everything else is created on demand via the
HTTP /api/rooms endpoints.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional

from .game import Game

DEFAULT_ROOM_CODE = "STUDIOB"
DEFAULT_ROOM_NAME = "Studio B"
DEFAULT_ROOM_PASSPHRASE = "jeopardy"

LAN_PEER_MODES = ("off", "prefer", "require")
DEFAULT_LAN_PEER_MODE = "prefer"

# Rooms idle for longer than this (seconds) are candidates for GC when
# the operator chooses to run it. gc_idle() needs a socket-count resolver
# because rooms.py no longer knows about Socket.IO.
IDLE_TTL_SECONDS = 60 * 60 * 24  # 24 hours

_CODE_RE = re.compile(r"[^A-Z0-9-]")


def sanitize_code(raw: str) -> str:
    """Uppercase, strip anything that isn't A-Z/0-9/dash, cap at 24 chars."""
    s = (raw or "").strip().upper()
    s = _CODE_RE.sub("", s)
    return s[:24]


@dataclass
class Room:
    code: str
    name: str
    passphrase: str
    game: Game = field(init=False)
    created: float = field(default_factory=time.time)
    last_activity: float = field(default_factory=time.time)
    # Host-selected lan-peer policy for the buzz-in race.
    # 'off'     — everyone over Socket.IO, no WebRTC.
    # 'prefer'  — phones try WebRTC to the board first, fall back to server.
    # 'require' — only LAN-routed buzzes count; WAN phones are blocked.
    lan_peer_mode: str = DEFAULT_LAN_PEER_MODE

    def touch(self) -> None:
        self.last_activity = time.time()

    def summary(self) -> dict:
        """Public-safe summary for the lobby. Never leaks the passphrase."""
        connected = sum(
            1 for p in self.game.players.values() if p.connected
        )
        return {
            "code": self.code,
            "name": self.name,
            "state": self.game.state,
            "round_index": self.game.round_index,
            "players_connected": connected,
            "players_total": len(self.game.players),
            "has_game_loaded": self.game.data is not None,
            "game_date": self.game.data.date if self.game.data else "",
            "last_activity": self.last_activity,
        }


class RoomRegistry:
    """Owns every live Room. One instance per server process."""

    def __init__(self) -> None:
        self._rooms: dict[str, Room] = {}

    def __contains__(self, code: str) -> bool:
        return sanitize_code(code) in self._rooms

    def get(self, code: str) -> Optional[Room]:
        return self._rooms.get(sanitize_code(code))

    def require(self, code: str) -> Room:
        """Resolve a room; raise KeyError if missing. Never auto-creates."""
        room = self.get(code)
        if room is None:
            raise KeyError(f"room {code!r} not found")
        return room

    def all(self) -> list[Room]:
        return list(self._rooms.values())

    def create(self, code: str, name: str, passphrase: str,
               broadcaster_factory: Callable[[Room], Callable[[], Awaitable[None]]]) -> Room:
        code = sanitize_code(code)
        if not code:
            raise ValueError("code must contain A-Z, 0-9, or dashes")
        if code in self._rooms:
            raise ValueError(f"room {code!r} already exists")
        if not (passphrase or "").strip():
            raise ValueError("passphrase is required")
        name = (name or code).strip()[:64]
        room = Room(code=code, name=name, passphrase=passphrase.strip()[:64])
        # Game broadcasts through a closure bound to this specific room.
        room.game = Game(broadcast_cb=broadcaster_factory(room))
        self._rooms[code] = room
        return room

    def delete(self, code: str, force: bool = False) -> Optional[Room]:
        code = sanitize_code(code)
        if code == DEFAULT_ROOM_CODE and not force:
            raise ValueError("cannot delete the default room")
        return self._rooms.pop(code, None)

    def gc_idle(self, socket_count: Callable[[str], int]) -> list[str]:
        """Drop rooms with no sockets that have been quiet for IDLE_TTL_SECONDS.

        Default room is preserved. `socket_count(code)` is injected by
        the caller (main.py owns the Socket.IO sid-tracking), so this
        module doesn't depend on Socket.IO.

        Returns the list of codes dropped.
        """
        now = time.time()
        gone: list[str] = []
        for code, room in list(self._rooms.items()):
            if code == DEFAULT_ROOM_CODE:
                continue
            if socket_count(code) == 0 \
                    and now - room.last_activity > IDLE_TTL_SECONDS:
                self._rooms.pop(code)
                gone.append(code)
        return gone
