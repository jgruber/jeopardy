"""Multi-room registry.

Each room owns:
  * its own Game instance (no shared state)
  * its own set of host / board / player WebSocket connections
  * a display name and a passphrase that host + player must present

Boots with one always-available default room (code STUDIOB, name "Studio B",
passphrase "jeopardy"). Everything else is created on demand via the
HTTP /api/rooms endpoints.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional

from fastapi import WebSocket

from .game import Game

DEFAULT_ROOM_CODE = "STUDIOB"
DEFAULT_ROOM_NAME = "Studio B"
DEFAULT_ROOM_PASSPHRASE = "jeopardy"

# Rooms idle for longer than this (seconds) with no connected sockets are
# garbage-collected. Default room is protected.
IDLE_TTL_SECONDS = 60 * 60 * 24  # 24 hours

_CODE_RE = re.compile(r"[^A-Z0-9-]")


def sanitize_code(raw: str) -> str:
    """Uppercase, strip anything that isn't A-Z/0-9/dash, cap at 24 chars."""
    s = (raw or "").strip().upper()
    s = _CODE_RE.sub("", s)
    return s[:24]


class RoomConnections:
    """Per-room socket registry (what used to be module-global)."""

    def __init__(self) -> None:
        self.host_sockets: set[WebSocket] = set()
        self.board_sockets: set[WebSocket] = set()
        # pid -> set of sockets (multiple tabs for the same player)
        self.player_sockets: dict[str, set[WebSocket]] = {}

    def add_host(self, ws: WebSocket) -> None:
        self.host_sockets.add(ws)

    def remove_host(self, ws: WebSocket) -> None:
        self.host_sockets.discard(ws)

    def add_board(self, ws: WebSocket) -> None:
        self.board_sockets.add(ws)

    def remove_board(self, ws: WebSocket) -> None:
        self.board_sockets.discard(ws)

    def add_player(self, pid: str, ws: WebSocket) -> None:
        self.player_sockets.setdefault(pid, set()).add(ws)

    def remove_player(self, pid: str, ws: WebSocket) -> None:
        if pid in self.player_sockets:
            self.player_sockets[pid].discard(ws)
            if not self.player_sockets[pid]:
                self.player_sockets.pop(pid, None)

    def socket_count(self) -> int:
        return (
            len(self.host_sockets)
            + len(self.board_sockets)
            + sum(len(s) for s in self.player_sockets.values())
        )

    async def _send_many(self, bucket: set[WebSocket], payload: str) -> None:
        dead = []
        for ws in list(bucket):
            try:
                await ws.send_text(payload)
            except Exception:
                dead.append(ws)
        for d in dead:
            bucket.discard(d)

    async def send_to_host(self, msg: dict) -> None:
        await self._send_many(self.host_sockets, json.dumps(msg))

    async def send_to_board(self, msg: dict) -> None:
        await self._send_many(self.board_sockets, json.dumps(msg))

    async def send_to_player(self, pid: str, msg: dict) -> None:
        sockets = self.player_sockets.get(pid)
        if not sockets:
            return
        payload = json.dumps(msg)
        dead = []
        for ws in list(sockets):
            try:
                await ws.send_text(payload)
            except Exception:
                dead.append(ws)
        for d in dead:
            sockets.discard(d)


@dataclass
class Room:
    code: str
    name: str
    passphrase: str
    game: Game = field(init=False)
    connections: RoomConnections = field(default_factory=RoomConnections)
    created: float = field(default_factory=time.time)
    last_activity: float = field(default_factory=time.time)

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

    def gc_idle(self) -> list[str]:
        """Drop rooms with no sockets that have been quiet for IDLE_TTL_SECONDS.

        Default room is preserved. Returns the list of codes dropped.
        """
        now = time.time()
        gone: list[str] = []
        for code, room in list(self._rooms.items()):
            if code == DEFAULT_ROOM_CODE:
                continue
            if room.connections.socket_count() == 0 \
                    and now - room.last_activity > IDLE_TTL_SECONDS:
                self._rooms.pop(code)
                gone.append(code)
        return gone
