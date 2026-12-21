"""FastAPI server for JParty-Web.

Multi-room: one server hosts many concurrent games. The default room
(code STUDIOB, name "Studio B", passphrase "jeopardy") boots automatically
so the single-game URLs keep working.

The game protocol rides Socket.IO via the shared `room-client` contract
(see `room-client-python`). HTTP is used only for the rooms API, custom-
games API, and the /admin surface; there are no `/ws/*` endpoints.

Pages:
  /?room=XYZ         board (main display, read-only)
  /host?room=XYZ     host control panel (requires passphrase)
  /play?room=XYZ     player (phone buzzer; requires passphrase to join)
  /rooms             lobby — list rooms, create a room

Socket.IO events:
  join              {code, role, passphrase?, name?, pid?, token?} → ack
                    reply={ok:true, pid?, token?, name?} | {ok:false, error:…}
  state             server → client, per-scope snapshot
  room_deleted      server → client, on tear-down
  error             server → client, action failed
  host:*            host actions (pick_clue, advance, correct, incorrect,
                    adjust_score, restart, end_game, remove_player,
                    load_game, start_game)
  player:*          player actions (buzz, dd_wager, final_wager, final_answer)
  peer:*            lan-peer-python signaling (unchanged)

JSON API (rooms + custom games + admin only):
  POST /api/rooms              {code, name, passphrase}   → create a room
  GET  /api/rooms                                         → list summaries
  POST /api/rooms/{code}/check {passphrase}               → validate only
  DELETE /api/rooms/{code}     {passphrase}               → tear a room down
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import io
import json
import logging
import os
import secrets
import socket
import time
from typing import Optional

import qrcode
import socketio
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from lan_peer_python import mount_socketio as mount_lan_peer
from room_client_python import mount_socketio as mount_room_client

from . import games_store
from .game import STATE_FINAL_JUDGE
from .games_store import CustomGameError
from .mcp_server import banner as mcp_banner, build_mcp_app, load_or_create_api_key
from .retrieve import RetrievalException, get_game, get_random_game
from .rooms import (
    DEFAULT_LAN_PEER_MODE,
    DEFAULT_ROOM_CODE,
    DEFAULT_ROOM_NAME,
    DEFAULT_ROOM_PASSPHRASE,
    LAN_PEER_MODES,
    Room,
    RoomRegistry,
    sanitize_code,
)

log = logging.getLogger("jparty")
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Resolve / provision the MCP API key once at import time so the banner
# fires whether the server was started via `python run.py` or by an outside
# ASGI runner. The key is written to a bind-mounted data dir so it survives
# container rebuilds. Rotate by deleting the file and restarting.
_MCP_API_KEY, _MCP_KEY_WAS_CREATED = load_or_create_api_key()
print(mcp_banner(_MCP_API_KEY, _MCP_KEY_WAS_CREATED), flush=True)

# ---------------------------------------------------------------------------
# Admin password — settable via JPARTY_ADMIN_PASSWORD env var (Docker /
# docker-compose), defaults to the same 'jeopardy' passphrase the default
# room uses. When the operator changes it in compose, restart the container.
# ---------------------------------------------------------------------------
ADMIN_PASSWORD = os.environ.get("JPARTY_ADMIN_PASSWORD") or "jeopardy"
# token -> expiry-timestamp (seconds since epoch). In-memory only — admin
# re-logs in after a restart, which also forces re-auth after a key rotate.
_admin_tokens: dict[str, float] = {}
_ADMIN_TOKEN_TTL = 24 * 3600  # 24h

# Build the mounted MCP ASGI app once. The inner Starlette's lifespan
# needs to run for the streamable-http session manager to start, so we
# tie it into FastAPI's lifespan below.
_mcp_gated_app, _mcp_inner_app = build_mcp_app(_MCP_API_KEY)


@contextlib.asynccontextmanager
async def _lifespan(app: FastAPI):
    async with _mcp_inner_app.router.lifespan_context(_mcp_inner_app):
        yield


app = FastAPI(title="JParty-Web (multi-room)", lifespan=_lifespan)
class _NoCacheStaticFiles(StaticFiles):
    """Serve /static/* with Cache-Control: no-cache so edits during
    development land in the browser on the next reload instead of
    re-using a stale copy. In production everything is behind a short
    uptime anyway and the files are small, so the extra revalidation
    is cheap."""
    async def get_response(self, path: str, scope):
        resp = await super().get_response(path, scope)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


app.mount("/static", _NoCacheStaticFiles(directory=os.path.join(BASE_DIR, "static")), name="static")
templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))
app.mount("/mcp", _mcp_gated_app)

registry = RoomRegistry()

# ---------------------------------------------------------------------------
# Socket.IO — the game protocol
#
# Each browser page opens exactly one Socket.IO connection and uses it
# for both the game protocol (`join`, `state`, `host:*`, `player:*`)
# and lan-peer signaling (`peer:*`). Socket.IO rooms give us per-scope
# fan-out:
#
#   {code}                     — every sid for the room (lan-peer uses this)
#   {code}:board               — board sids
#   {code}:host                — host sids
#   {code}:player:{pid}        — all tabs for one player
#
# The join handshake follows the room-client contract so the browser JS
# shared with the Node games (room-client-node's room-client.js) works
# unmodified.
# ---------------------------------------------------------------------------
sio = socketio.AsyncServer(
    async_mode="asgi",
    cors_allowed_origins="*",
    # Client bundle is served locally from /static/js/socket.io.min.js
    # (pinned, LAN-friendly), not from the auto-serve path.
    serve_client=False,
)

# Per-sid bookkeeping. Populated by the `join` handler on success and
# cleared by disconnect().
_sid_to_room: dict[str, str] = {}
_sid_to_role: dict[str, str] = {}   # 'board' | 'host' | 'player'
_sid_to_pid: dict[str, str] = {}    # only for role='player'

# Live sids per (code, pid) so we can keep a player marked connected
# as long as any of their tabs are open.
_pid_sids: dict[tuple[str, str], set[str]] = {}

# Live sids per room — drives socket_count in the admin API and lets
# us know when a room has nobody in it.
_room_sids: dict[str, set[str]] = {}

# Per-sid lan-peer transport ('rtc' | 'ws' | 'unknown'), advertised by the
# player page whenever its LanPeer transport flips. Only consulted by the
# buzz handler to enforce 'require' mode.
_sid_to_transport: dict[str, str] = {}

# Per-(code, pid) rolling-median one-way latency in ms. Posted by players'
# LanPeer sampler; surfaced in snapshots so the host and board can show it,
# and used (future) for buzz-time fairness compensation.
_pid_latency: dict[tuple[str, str], int] = {}


def _socket_count(code: str) -> int:
    return len(_room_sids.get(code, ()))


def _augment_snapshot(room: "Room", snap: dict) -> dict:
    """Overlay the room-level lan-peer policy on a game snapshot. The game
    layer itself doesn't know about lan-peer — the Room does — so we merge
    at emit-time rather than teaching Game about it."""
    snap = dict(snap)
    snap["lan_peer_mode"] = room.lan_peer_mode
    # Latency sidecar: {pid: ms}. Omitted pids have no sample yet.
    snap["player_latencies"] = {
        pid: ms for (code, pid), ms in _pid_latency.items() if code == room.code
    }
    return snap


async def _emit_state(room: "Room") -> None:
    """Fan out the current snapshot to every sid in the room."""
    host_snap = _augment_snapshot(room, room.game.host_snapshot())
    code = room.code
    try:
        await sio.emit("state", {"snapshot": host_snap}, room=f"{code}:board")
    except Exception:
        log.exception("[%s] board state emit failed", code)
    try:
        await sio.emit("state", {"snapshot": host_snap}, room=f"{code}:host")
    except Exception:
        log.exception("[%s] host state emit failed", code)
    for pid in list(room.game.players.keys()):
        try:
            player_snap = _augment_snapshot(room, room.game.player_snapshot(pid))
            await sio.emit(
                "state",
                {"snapshot": player_snap},
                room=f"{code}:player:{pid}",
            )
        except Exception:
            log.exception("[%s] player %s state emit failed", code, pid)
    room.touch()


async def _emit_error(sid: str, message: str) -> None:
    try:
        await sio.emit("error", {"message": message}, to=sid)
    except Exception:
        log.exception("error emit to %s failed", sid)


async def _tear_down_room_sockets(code: str) -> None:
    """Tell every sid in the room the room is gone, then disconnect
    each one. Clients handle the `room_deleted` event by bouncing home
    (see room-client-node's bootstrap); the disconnect is a safety net
    for clients that don't."""
    sids = list(_room_sids.get(code, ()))
    try:
        await sio.emit("room_deleted", {}, room=code)
    except Exception:
        log.exception("[%s] room_deleted emit failed", code)
    for sid in sids:
        try:
            await sio.disconnect(sid)
        except Exception:
            log.exception("[%s] disconnect %s failed", code, sid)


async def _join_policy(sid: str, payload: dict):
    """Resolve a `join` request. See the module docstring for the shape.

    - board: anonymous, no passphrase
    - host: passphrase required
    - player (new): passphrase + name → add_player() → pid + token returned
    - player (reconnect): pid + token already held from a prior join
    """
    code = sanitize_code(payload.get("code") or "") or ""
    room = registry.get(code)
    if room is None:
        return {"ok": False, "error": "room_not_found"}
    role = str(payload.get("role") or "")
    if role not in ("board", "host", "player"):
        return {"ok": False, "error": "bad_role"}

    pid: Optional[str] = None
    token: Optional[str] = None
    player_name: Optional[str] = None

    if role == "host":
        if str(payload.get("passphrase") or "") != room.passphrase:
            return {"ok": False, "error": "passphrase_required"}
    elif role == "player":
        req_pid = str(payload.get("pid") or "")
        req_token = str(payload.get("token") or "")
        if req_pid and req_token:
            p = room.game.get_player(req_pid)
            if p is None or p.token != req_token:
                return {"ok": False, "error": "bad_pid_or_token"}
            p.connected = True
            pid, token, player_name = p.pid, p.token, p.name
        else:
            if str(payload.get("passphrase") or "") != room.passphrase:
                return {"ok": False, "error": "passphrase_required"}
            raw_name = str(payload.get("name") or "").strip()
            if not raw_name:
                return {"ok": False, "error": "name_required"}
            try:
                p = room.game.add_player(raw_name)
            except ValueError as e:
                return {"ok": False, "error": str(e)}
            pid, token, player_name = p.pid, p.token, p.name

    # Success — stake out this sid's scope rooms.
    await sio.enter_room(sid, code)                 # lan-peer room
    await sio.enter_room(sid, f"{code}:{role}")
    if role == "player" and pid:
        await sio.enter_room(sid, f"{code}:player:{pid}")
        _sid_to_pid[sid] = pid
        _pid_sids.setdefault((code, pid), set()).add(sid)
    _sid_to_room[sid] = code
    _sid_to_role[sid] = role
    _room_sids.setdefault(code, set()).add(sid)

    # Broadcast the updated snapshot so other pages see the new player /
    # new host arrival. The initial snapshot for this sid also lands here.
    await _emit_state(room)

    ack: dict = {"ok": True}
    if role == "player":
        ack.update({"pid": pid, "token": token, "name": player_name})
    return ack


mount_room_client(sio, _join_policy)

_lanpeer = mount_lan_peer(sio, room_of=lambda s: _sid_to_room.get(s))


# ---------------------------------------------------------------------------
# Role-gated action handlers — one small helper per gate so the hot path
# is readable.
# ---------------------------------------------------------------------------

def _room_for(sid: str, required_role: str):
    """Returns (room, pid_if_player) or (None, None) if the sid is not
    cleared for `required_role` in a live room."""
    if _sid_to_role.get(sid) != required_role:
        return None, None
    code = _sid_to_room.get(sid)
    if not code:
        return None, None
    room = registry.get(code)
    if room is None:
        return None, None
    return room, _sid_to_pid.get(sid)


# --- Host actions ----------------------------------------------------------

async def _call_host_action(sid, payload, mutation):
    room, _ = _room_for(sid, "host")
    if room is None:
        return
    try:
        await mutation(room.game, payload or {})
    except ValueError as e:
        await _emit_error(sid, str(e))
    await _emit_state(room)


@sio.on("host:pick_clue")
async def _host_pick_clue(sid, payload):
    async def mut(g, p):
        await g.pick_clue(int(p["col"]), int(p["row"]))
    await _call_host_action(sid, payload, mut)


@sio.on("host:advance")
async def _host_advance(sid, _payload=None):
    async def mut(g, _p):
        await g.advance()
    await _call_host_action(sid, None, mut)


@sio.on("host:correct")
async def _host_correct(sid, _payload=None):
    from .game import STATE_FINAL_JUDGE
    async def mut(g, _p):
        if g.state == STATE_FINAL_JUDGE:
            await g.judge_final(True)
        else:
            await g.judge(True)
    await _call_host_action(sid, None, mut)


@sio.on("host:incorrect")
async def _host_incorrect(sid, _payload=None):
    from .game import STATE_FINAL_JUDGE
    async def mut(g, _p):
        if g.state == STATE_FINAL_JUDGE:
            await g.judge_final(False)
        else:
            await g.judge(False)
    await _call_host_action(sid, None, mut)


@sio.on("host:adjust_score")
async def _host_adjust_score(sid, payload):
    async def mut(g, p):
        g.adjust_score(str(p["pid"]), int(p["delta"]))
    await _call_host_action(sid, payload, mut)


@sio.on("host:restart")
async def _host_restart(sid, _payload=None):
    async def mut(g, _p):
        g.restart()
    await _call_host_action(sid, None, mut)


@sio.on("host:end_game")
async def _host_end_game(sid, _payload=None):
    async def mut(g, _p):
        g.end_game()
    await _call_host_action(sid, None, mut)


@sio.on("host:toggle_pause")
async def _host_toggle_pause(sid, _payload=None):
    async def mut(g, _p):
        g.paused = not g.paused
        g.message = "⏸ Paused" if g.paused else ""
    await _call_host_action(sid, None, mut)


@sio.on("host:remove_player")
async def _host_remove_player(sid, payload):
    async def mut(g, p):
        g.remove_player(str(p["pid"]))
    await _call_host_action(sid, payload, mut)


@sio.on("host:start_game")
async def _host_start_game(sid, _payload=None):
    async def mut(g, _p):
        g.start_game()
    await _call_host_action(sid, None, mut)


@sio.on("host:load_game")
async def _host_load_game(sid, payload):
    """Host loads a J-Archive game by ID, picks a random one, or loads a
    saved custom game. Heavy enough to live here as its own handler
    rather than the tiny mutation closures above."""
    room, _ = _room_for(sid, "host")
    if room is None:
        return
    p = payload or {}
    gid = str(p.get("game_id") or "").strip()
    random_pick = bool(p.get("random"))
    try:
        if random_pick:
            data = get_random_game()
        else:
            if not gid:
                await _emit_error(sid, "Missing game_id")
                return
            data = get_game(gid)
    except RetrievalException as e:
        await _emit_error(sid, f"Could not load game: {e}")
        return
    except Exception as e:
        log.exception("[%s] host load_game failed", room.code)
        await _emit_error(sid, str(e))
        return
    if not data.valid():
        await _emit_error(sid, "Game loaded but is incomplete or malformed")
        return
    room.game.load_game(data)
    await _emit_state(room)


# --- Player actions --------------------------------------------------------

async def _call_player_action(sid, payload, mutation):
    room, pid = _room_for(sid, "player")
    if room is None or pid is None:
        return
    try:
        await mutation(room.game, pid, payload or {})
    except ValueError as e:
        await _emit_error(sid, str(e))
    await _emit_state(room)


@sio.on("player:rename")
async def _player_rename(sid, payload):
    """Change a joined player's display name without losing their
    score, buzz state, or reconnect token. Rejected silently if the
    sid isn't cleared as a player in a live room."""
    code = _sid_to_room.get(sid)
    room = registry.get(code) if code else None
    if room is None or _sid_to_role.get(sid) != "player":
        return
    pid = _sid_to_pid.get(sid)
    if pid is None:
        return
    new_name = str((payload or {}).get("name") or "").strip()
    if not new_name:
        return
    p = room.game.rename_player(pid, new_name)
    if p is None:
        return
    await _emit_state(room)


@sio.on("player:buzz")
async def _player_buzz(sid, _payload=None):
    """Socket.IO-fallback buzz from a player whose WebRTC data channel
    never came up (AP client isolation, mobile data instead of LAN,
    etc.). lan-peer's fallbackEmit hook delivers here; race ordering
    degrades to server-arrival order.

    In 'require' lan-peer mode this path is refused so a WAN phone can't
    beat a LAN phone that routed through the board."""
    code = _sid_to_room.get(sid)
    room = registry.get(code) if code else None
    if room and room.lan_peer_mode == "require":
        if _sid_to_transport.get(sid) != "rtc":
            await _emit_error(sid, "LAN required — join the game Wi-Fi to buzz.")
            return
    async def mut(g, pid, _p):
        await g.buzz(pid)
    await _call_player_action(sid, None, mut)


@sio.on("player:set_transport")
async def _player_set_transport(sid, payload):
    """Player page advertises its current lan-peer transport ('rtc' | 'ws'
    | 'unknown'). We track the latest value per sid so `player:buzz` can
    refuse non-rtc submissions when the room is in 'require' mode."""
    t = (payload or {}).get("transport", "unknown")
    if t not in ("rtc", "ws", "unknown"):
        t = "unknown"
    _sid_to_transport[sid] = t


@sio.on("player:set_latency")
async def _player_set_latency(sid, payload):
    """Player's LanPeer sampler reports a fresh rolling-median one-way
    latency. Stored per (code, pid) and broadcast only when it changes by
    more than a couple ms to keep state-churn low on noisy links."""
    code = _sid_to_room.get(sid)
    pid = _sid_to_pid.get(sid)
    if not code or not pid:
        return
    try:
        ms = int((payload or {}).get("oneWayMs"))
    except (TypeError, ValueError):
        return
    if ms < 0 or ms > 10000:
        return
    key = (code, pid)
    prev = _pid_latency.get(key)
    _pid_latency[key] = ms
    if prev is None or abs(prev - ms) > 2:
        room = registry.get(code)
        if room is not None:
            await _emit_state(room)


@sio.on("host:set_lan_peer_mode")
async def _host_set_lan_peer_mode(sid, payload):
    """Host flips the room's lan-peer policy. Rebroadcast state so every
    client's segmented control stays in step."""
    if _sid_to_role.get(sid) != "host":
        await _emit_error(sid, "Only the host can change the LAN mode.")
        return
    code = _sid_to_room.get(sid)
    room = registry.get(code) if code else None
    if room is None:
        return
    mode = (payload or {}).get("mode", DEFAULT_LAN_PEER_MODE)
    if mode not in LAN_PEER_MODES:
        await _emit_error(sid, f"Unknown LAN mode: {mode!r}")
        return
    room.lan_peer_mode = mode
    await _emit_state(room)


@sio.on("player:dd_wager")
async def _player_dd_wager(sid, payload):
    async def mut(g, pid, p):
        await g.submit_dd_wager(pid, int(p.get("wager", 0)))
    await _call_player_action(sid, payload, mut)


@sio.on("player:final_wager")
async def _player_final_wager(sid, payload):
    async def mut(g, pid, p):
        await g.submit_final_wager(pid, int(p.get("wager", 0)))
    await _call_player_action(sid, payload, mut)


@sio.on("player:final_answer")
async def _player_final_answer(sid, payload):
    async def mut(g, pid, p):
        await g.submit_final_answer(pid, str(p.get("answer", "")))
    await _call_player_action(sid, payload, mut)


# --- lan-peer: board-authoritative buzz forward ---------------------------

@sio.on("peer:buzzForward")
async def _peer_buzz_forward(sid, msg):
    """The board is the LAN-local race judge: by the time this event
    lands, the board has already ordered the incoming buzzes. We just
    translate the forwarded sid back to a pid and funnel into the same
    `game.buzz(pid)` the Socket.IO fallback path uses."""
    if _sid_to_role.get(sid) != "board":
        return
    code = _sid_to_room.get(sid)
    if not code:
        return
    room = registry.get(code)
    if room is None:
        return
    from_sid = (msg or {}).get("fromSocketId")
    pid = _sid_to_pid.get(from_sid) if from_sid else None
    if not pid or room.game.get_player(pid) is None:
        return
    try:
        await room.game.buzz(pid)
    except ValueError:
        return
    await _emit_state(room)


# --- Disconnect -----------------------------------------------------------

@sio.event
async def disconnect(sid):
    # lan-peer reads the sid-to-room mapping to deliver boardGone, so
    # clear it AFTER lan-peer's hook runs.
    try:
        await _lanpeer.on_disconnect(sid)
    except Exception:
        log.exception("lan-peer disconnect hook failed for %s", sid)
    code = _sid_to_room.pop(sid, None)
    role = _sid_to_role.pop(sid, None)
    pid = _sid_to_pid.pop(sid, None)
    _sid_to_transport.pop(sid, None)
    if code and sid in _room_sids.get(code, ()):
        _room_sids[code].discard(sid)
        if not _room_sids[code]:
            _room_sids.pop(code, None)
    if code and role == "player" and pid:
        bucket = _pid_sids.get((code, pid))
        if bucket is not None:
            bucket.discard(sid)
            if not bucket:
                _pid_sids.pop((code, pid), None)
                room = registry.get(code)
                if room is not None:
                    player = room.game.get_player(pid)
                    if player is not None:
                        player.connected = False
                    await _emit_state(room)


# ---------------------------------------------------------------------------
# Browser JS mounts — serve the lan-peer-python and room-client-python
# packages' /browser directories at stable URLs so the HTML templates
# use the same script paths as the Node sibling games.
# ---------------------------------------------------------------------------
_PKG_PARENT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "..",
)
for mount_url, pkg_dir in (("/lan-peer", "lan-peer-python"), ("/room-client", "room-client-python")):
    path = os.path.join(_PKG_PARENT, pkg_dir, "browser")
    if os.path.isdir(path):
        app.mount(mount_url, _NoCacheStaticFiles(directory=path), name=pkg_dir)
    else:
        log.warning("%s browser dir missing at %s — install %s", mount_url, path, pkg_dir)


# ---------------------------------------------------------------------------
# Broadcaster factory — bound to a specific Room
#
# The Game owns an async broadcast callback it fires from inside its own
# timer coroutines (clue window expiry, final-wager window, etc.). Now
# that fan-out rides Socket.IO, the factory just closes over the room
# and delegates to `_emit_state`.
# ---------------------------------------------------------------------------

def _make_broadcaster(room: "Room"):
    async def broadcast() -> None:
        await _emit_state(room)
    return broadcast


# ---------------------------------------------------------------------------
# Startup: seed the default room
# ---------------------------------------------------------------------------

@app.on_event("startup")
async def _seed_default_room() -> None:
    if registry.get(DEFAULT_ROOM_CODE) is None:
        registry.create(
            code=DEFAULT_ROOM_CODE,
            name=DEFAULT_ROOM_NAME,
            passphrase=DEFAULT_ROOM_PASSPHRASE,
            broadcaster_factory=_make_broadcaster,
        )
        log.info("Seeded default room %s (%s)", DEFAULT_ROOM_CODE, DEFAULT_ROOM_NAME)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _local_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 53))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


def _qr_data_url(text: str) -> str:
    img = qrcode.make(text, box_size=6, border=2)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/png;base64,{b64}"


def _room_from_query(request: Request) -> str:
    code = request.query_params.get("room") or DEFAULT_ROOM_CODE
    return sanitize_code(code) or DEFAULT_ROOM_CODE


def _require_room(code: Optional[str]) -> Room:
    room = registry.get(code or "")
    if room is None:
        raise HTTPException(status_code=404, detail=f"Room {code!r} not found")
    return room


def _require_passphrase(room: Room, supplied: Optional[str]) -> None:
    if (supplied or "") != room.passphrase:
        raise HTTPException(status_code=403, detail="Wrong room passphrase")


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
async def lobby_page(request: Request):
    """Entry point: pick (or create) a room."""
    return templates.TemplateResponse(request, "lobby.html", {})


@app.get("/rooms")
async def rooms_alias():
    """Legacy URL — the lobby lives at / now."""
    return RedirectResponse("/", status_code=307)


@app.get("/r", response_class=HTMLResponse)
async def room_home_page(request: Request):
    """The 'room home' hub — three QR codes (Players, Game Board, Host)
    and the live roster of joined players."""
    code = _room_from_query(request)
    if registry.get(code) is None:
        return RedirectResponse("/", status_code=303)
    room = registry.require(code)
    # Pick the base URL to put in QR codes + the typed URL under each
    # QR. Priority: JPARTY_PUBLIC_URL (operator override) > the request's
    # own scheme+host+port (uvicorn's proxy_headers=True forwards the
    # X-Forwarded-* from Traefik, so this is 'https://jparty.grubernet.org'
    # behind the proxy and 'http://<LAN-IP>:8000' on direct same-LAN
    # access) > a last-ditch _local_ip() fallback in case request.url
    # has no host.
    base = (os.environ.get("JPARTY_PUBLIC_URL") or "").rstrip("/")
    if not base:
        host = request.url.hostname or _local_ip()
        scheme = request.url.scheme or "http"
        # Hide the default port for its scheme — nothing worse than
        # QR-coding 'https://jparty.grubernet.org:443/play'.
        port = request.url.port
        default_port = (scheme == "https" and port == 443) or (scheme == "http" and port == 80)
        base = f"{scheme}://{host}" if (port is None or default_port) else f"{scheme}://{host}:{port}"
    # If the caller already proved they know the passphrase (the lobby
    # passes it along after a successful check), bake it into every URL
    # and QR code emitted on this page so player/host open authenticated.
    from urllib.parse import quote
    pass_q = request.query_params.get("pass") or ""
    suffix = f"&pass={quote(pass_q, safe='')}" if pass_q else ""
    play_url = f"{base}/play?room={code}{suffix}"
    board_url = f"{base}/board?room={code}{suffix}"
    host_url = f"{base}/host?room={code}{suffix}"
    return templates.TemplateResponse(request, "room_home.html", {
        "room_code": code,
        "room_name": room.name,
        "play_url": play_url,
        "play_qr": _qr_data_url(play_url),
        "board_url": board_url,
        "board_qr": _qr_data_url(board_url),
        "host_url": host_url,
        "host_qr": _qr_data_url(host_url),
    })


@app.get("/board", response_class=HTMLResponse)
async def board_page(request: Request):
    """Main TV display — read-only game board. Opens straight into a
    'waiting for host' banner pre-game."""
    code = _room_from_query(request)
    if registry.get(code) is None:
        return RedirectResponse("/", status_code=303)
    room = registry.require(code)
    return templates.TemplateResponse(request, "board.html", {
        "room_code": code,
        "room_name": room.name,
    })


@app.get("/host", response_class=HTMLResponse)
async def host_page(request: Request):
    code = _room_from_query(request)
    if registry.get(code) is None:
        return RedirectResponse("/", status_code=303)
    room = registry.require(code)
    return templates.TemplateResponse(request, "host.html", {
        "room_code": code,
        "room_name": room.name,
    })


@app.get("/play", response_class=HTMLResponse)
async def player_page(request: Request):
    code = _room_from_query(request)
    if registry.get(code) is None:
        return RedirectResponse("/", status_code=303)
    room = registry.require(code)
    return templates.TemplateResponse(request, "player.html", {
        "room_code": code,
        "room_name": room.name,
    })


@app.get("/editor", response_class=HTMLResponse)
async def editor_page(request: Request):
    return templates.TemplateResponse(request, "editor.html", {})


@app.get("/favicon.ico")
async def favicon():
    """Serve the SVG favicon for bare /favicon.ico requests browsers make
    even when a page doesn't link to it. Content type is image/svg+xml so
    modern browsers render it; older ones fall back to the default."""
    path = os.path.join(BASE_DIR, "static", "favicon.svg")
    with open(path, "rb") as f:
        return Response(content=f.read(), media_type="image/svg+xml")


@app.get("/admin", response_class=HTMLResponse)
async def admin_page(request: Request):
    """Admin dashboard. The page is public (HTML + a login form); every
    data endpoint underneath requires a bearer token issued via
    /api/admin/login."""
    return templates.TemplateResponse(request, "admin.html", {})


# ---------------------------------------------------------------------------
# Admin API — gated by JPARTY_ADMIN_PASSWORD. Tokens live in-process only.
# ---------------------------------------------------------------------------

def _issue_admin_token() -> str:
    tok = secrets.token_urlsafe(32)
    _admin_tokens[tok] = time.time() + _ADMIN_TOKEN_TTL
    # Opportunistic GC so a long-running process doesn't accumulate dead tokens
    for k, exp in list(_admin_tokens.items()):
        if exp < time.time():
            _admin_tokens.pop(k, None)
    return tok


def _require_admin(request: Request) -> None:
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="admin auth required")
    tok = auth.split(None, 1)[1].strip()
    exp = _admin_tokens.get(tok)
    if exp is None or exp < time.time():
        _admin_tokens.pop(tok, None)
        raise HTTPException(status_code=401, detail="invalid or expired admin token")


@app.post("/api/admin/login")
async def api_admin_login(payload: dict):
    pw = (payload or {}).get("password") or ""
    if not secrets.compare_digest(str(pw), ADMIN_PASSWORD):
        raise HTTPException(status_code=401, detail="wrong admin password")
    return {"token": _issue_admin_token(), "ttl_seconds": _ADMIN_TOKEN_TTL}


# Public pre-login check: lets the admin login form warn that the default
# password is still in use. Does NOT reveal the password itself.
@app.get("/api/admin/public_status")
async def api_admin_public_status():
    return {
        "admin_password_is_default": ADMIN_PASSWORD == "jeopardy",
    }


@app.get("/api/admin/rooms")
async def api_admin_list_rooms(request: Request):
    """Everything about every room, including passphrases and per-player
    connection state. Admin eyes only."""
    _require_admin(request)
    out = []
    for room in registry.all():
        snap = room.game.host_snapshot()
        players = [
            {"pid": p["pid"], "name": p["name"],
             "score": p.get("score", 0), "connected": bool(p.get("connected"))}
            for p in snap.get("players", [])
        ]
        out.append({
            "code": room.code,
            "name": room.name,
            "passphrase": room.passphrase,
            "state": snap.get("state"),
            "round_index": snap.get("round_index", 0),
            "has_game_loaded": snap.get("data") is not None,
            "game_id": (snap.get("data") or {}).get("game_id", ""),
            "players": players,
            "players_connected": sum(1 for p in players if p["connected"]),
            "is_default": room.code == DEFAULT_ROOM_CODE,
            "created": room.created,
            "last_activity": room.last_activity,
            "socket_count": _socket_count(room.code),
        })
    out.sort(key=lambda r: (not r["is_default"], r["code"]))
    return {"rooms": out, "default_code": DEFAULT_ROOM_CODE}


@app.post("/api/admin/rooms")
async def api_admin_create_room(request: Request, payload: dict):
    _require_admin(request)
    code = sanitize_code((payload or {}).get("code") or "")
    name = ((payload or {}).get("name") or "").strip() or code
    passphrase = (payload or {}).get("passphrase") or ""
    if not code:
        raise HTTPException(status_code=400, detail="code must be A-Z, 0-9 or dashes")
    if not passphrase:
        raise HTTPException(status_code=400, detail="passphrase required")
    try:
        room = registry.create(code, name, passphrase, _make_broadcaster)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return {"ok": True, "code": room.code, "name": room.name}


@app.patch("/api/admin/rooms/{code}")
async def api_admin_update_room(code: str, request: Request, payload: dict):
    """Change a room's passphrase and/or display name."""
    _require_admin(request)
    room = _require_room(code)
    p = payload or {}
    changed = []
    if "passphrase" in p:
        new_pass = (p.get("passphrase") or "").strip()
        if not new_pass:
            raise HTTPException(status_code=400, detail="passphrase can't be empty")
        room.passphrase = new_pass[:64]
        changed.append("passphrase")
    if "name" in p:
        new_name = (p.get("name") or "").strip()
        if not new_name:
            raise HTTPException(status_code=400, detail="name can't be empty")
        room.name = new_name[:64]
        changed.append("name")
    if not changed:
        raise HTTPException(status_code=400, detail="nothing to change")
    return {"ok": True, "code": room.code, "changed": changed}


@app.delete("/api/admin/rooms/{code}")
async def api_admin_delete_room(code: str, request: Request):
    """Force-delete a room — bypasses the normal passphrase check and
    is allowed on the default room too (it'll be re-seeded on the next
    server restart)."""
    _require_admin(request)
    room = _require_room(code)
    registry.delete(code, force=True)
    await _tear_down_room_sockets(code)
    return {"ok": True}


@app.get("/api/admin/mcp_key")
async def api_admin_mcp_key(request: Request):
    _require_admin(request)
    return {"key": _MCP_API_KEY, "created": _MCP_KEY_WAS_CREATED}


@app.get("/api-docs", response_class=HTMLResponse)
async def api_docs_page(request: Request):
    """Human-readable docs for the custom-games REST + MCP surfaces."""
    from .mcp_server import GAME_EXAMPLE, GAME_SCHEMA
    return templates.TemplateResponse(request, "api_docs.html", {
        "schema_json": json.dumps(GAME_SCHEMA, indent=2),
        "example_json": json.dumps(GAME_EXAMPLE, indent=2),
    })


# ---------------------------------------------------------------------------
# Rooms API
# ---------------------------------------------------------------------------

@app.get("/api/rooms")
async def api_list_rooms():
    return {
        "rooms": [r.summary() for r in registry.all()],
        "default": DEFAULT_ROOM_CODE,
    }


@app.post("/api/rooms")
async def api_create_room(payload: dict):
    code = sanitize_code((payload or {}).get("code", ""))
    name = (payload or {}).get("name", "") or code
    passphrase = (payload or {}).get("passphrase", "")
    if not code:
        raise HTTPException(status_code=400, detail="Room code required (A-Z, 0-9, -)")
    if not passphrase:
        raise HTTPException(status_code=400, detail="Passphrase required")
    try:
        room = registry.create(code, name, passphrase, _make_broadcaster)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return {"ok": True, "code": room.code, "name": room.name}


@app.post("/api/rooms/{code}/check")
async def api_check_room(code: str, payload: dict):
    """Validate a room's passphrase without doing anything else.

    Used by the lobby before redirecting into /r?room=... so a wrong
    passphrase surfaces an error instead of silently sending the user
    to a page that won't work anyway.
    """
    room = _require_room(code)
    _require_passphrase(room, (payload or {}).get("passphrase"))
    return {"ok": True, "code": room.code, "name": room.name}


@app.delete("/api/rooms/{code}")
async def api_delete_room(code: str, payload: Optional[dict] = None):
    room = _require_room(code)
    _require_passphrase(room, (payload or {}).get("passphrase"))
    try:
        registry.delete(code)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await _tear_down_room_sockets(code)
    return {"ok": True}


# ---------------------------------------------------------------------------
# Custom games API (editor + host "Load game")
# ---------------------------------------------------------------------------

@app.get("/api/games")
async def api_list_games():
    return {"games": games_store.list_games()}


@app.get("/api/games/{game_id}")
async def api_get_game(game_id: str):
    try:
        doc = games_store.read_game(game_id)
    except CustomGameError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return doc


@app.put("/api/games/{game_id}")
async def api_put_game(game_id: str, payload: dict):
    try:
        doc = games_store.write_game(game_id, payload or {})
    except CustomGameError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "game": games_store.doc_summary(doc, doc["id"])}


@app.delete("/api/games/{game_id}")
async def api_delete_game(game_id: str):
    try:
        gone = games_store.delete_game(game_id)
    except CustomGameError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not gone:
        raise HTTPException(status_code=404, detail="Game not found")
    return {"ok": True}


@app.get("/api/games/{game_id}/export")
async def api_export_game(game_id: str):
    """Download a game as a .json file."""
    try:
        doc = games_store.read_game(game_id)
    except CustomGameError as e:
        raise HTTPException(status_code=404, detail=str(e))
    body = json.dumps(doc, indent=2, ensure_ascii=False)
    gid = doc.get("id", game_id)
    return Response(
        content=body,
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{gid}.json"'},
    )


@app.post("/api/games/import")
async def api_import_game(payload: dict):
    """Create or overwrite a game from an uploaded JSON document.

    Body: {"doc": <game json>, "id": "<override id?>", "overwrite": bool}
    """
    doc = (payload or {}).get("doc") or {}
    override_id = (payload or {}).get("id")
    overwrite = bool((payload or {}).get("overwrite", False))
    if not isinstance(doc, dict):
        raise HTTPException(status_code=400, detail="doc must be an object")
    gid = str(override_id or doc.get("id") or "").strip()
    if not gid:
        raise HTTPException(status_code=400, detail="Game ID required (use 'id' field)")
    if games_store.game_exists(gid) and not overwrite:
        raise HTTPException(status_code=409, detail=f"Game {gid!r} already exists")
    try:
        saved = games_store.write_game(gid, doc)
    except CustomGameError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "game": games_store.doc_summary(saved, saved["id"])}


# ---------------------------------------------------------------------------
# ASGI entry point: Socket.IO server with FastAPI mounted underneath.
# Everything the FastAPI app serves (HTTP routes, /static, /mcp,
# /lan-peer, /room-client) is still reachable at the same URLs; the
# Socket.IO engine owns only /socket.io/. There are no raw WebSocket
# endpoints — the game protocol rides Socket.IO.
# ---------------------------------------------------------------------------
sio_app = socketio.ASGIApp(sio, other_asgi_app=app)
