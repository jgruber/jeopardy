"""FastAPI server for JParty-Web.

Multi-room: one server hosts many concurrent games. The default room
(code STUDIOB, name "Studio B", passphrase "jeopardy") boots automatically
so the single-game URLs keep working.

Pages:
  /?room=XYZ         board (main display, read-only)
  /host?room=XYZ     host control panel (requires passphrase)
  /play?room=XYZ     player (phone buzzer; requires passphrase to join)
  /rooms             lobby — list rooms, create a room

WebSockets:
  /ws/board?room=XYZ                             read-only
  /ws/host?room=XYZ&passphrase=…                 bidirectional
  /ws/player?room=XYZ&pid=…&token=…              bidirectional

JSON API (every body includes "room": "<code>"):
  POST /api/rooms              {code, name, passphrase}  → create a room
  GET  /api/rooms                                        → list summaries
  DELETE /api/rooms/{code}     {passphrase}              → tear a room down
  POST /api/join               {room, name, passphrase}  → player join
  POST /api/load_game          {room, game_id|random, passphrase}
  POST /api/start              {room, passphrase}
  POST /api/restart            {room, passphrase}
  POST /api/adjust_score       {room, pid, delta, passphrase}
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
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from lan_peer_python import mount_socketio

from . import games_store
from .game import STATE_FINAL_JUDGE
from .games_store import CustomGameError
from .mcp_server import banner as mcp_banner, build_mcp_app, load_or_create_api_key
from .retrieve import RetrievalException, get_game, get_random_game
from .rooms import (
    DEFAULT_ROOM_CODE,
    DEFAULT_ROOM_NAME,
    DEFAULT_ROOM_PASSPHRASE,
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
# Socket.IO (lan-peer signaling only — the Jeopardy game protocol still
# flows over the existing raw WS endpoints at /ws/{board,host,player}).
#
# One connection per browser page, authenticated on connect via the
# socket.io `auth` payload: {room, passphrase, role}. The sid-to-room
# mapping is used by lan-peer's room_of() resolver so signals never
# leak between rooms.
# ---------------------------------------------------------------------------
sio = socketio.AsyncServer(
    async_mode="asgi",
    cors_allowed_origins="*",
    # The client bundle is served from /static/js/socket.io.min.js
    # (pinned locally for LAN-only play), so we don't need the auto-
    # serve path.
    serve_client=False,
)

_sid_to_room: dict[str, str] = {}
# role is 'board' | 'host' | 'player'; only the board may forward
# WebRTC-received buzzes via peer:buzzForward.
_sid_to_role: dict[str, str] = {}
# pid for role='player', so we can convert a forwarded WebRTC buzz
# ({fromSocketId: <player sid>}) into the game's internal pid.
_sid_to_pid: dict[str, str] = {}


@sio.event
async def connect(sid, environ, auth):
    """Attach a socket.io client to its game room.

    The browser sends ``{room, role, passphrase?, pid?, token?}`` in the
    connection auth payload.

    * ``role='board'`` (the TV display) is anonymous — no passphrase,
      no pid — same policy as the existing /ws/board HTTP endpoint.
    * ``role='player'`` must supply pid+token matching a player that
      was already registered via POST /api/join. The passphrase has
      already been checked at join time, so we don't re-check here.
    * ``role='host'`` must supply the room passphrase.
    """
    auth = auth or {}
    code = sanitize_code(auth.get("room") or DEFAULT_ROOM_CODE) or DEFAULT_ROOM_CODE
    room = registry.get(code)
    if room is None:
        raise socketio.exceptions.ConnectionRefusedError("room_not_found")
    role = str(auth.get("role") or "board")
    if role == "player":
        pid = str(auth.get("pid") or "")
        token = str(auth.get("token") or "")
        if not pid or not token:
            raise socketio.exceptions.ConnectionRefusedError("pid_token_required")
        p = room.game.get_player(pid)
        if p is None or p.token != token:
            raise socketio.exceptions.ConnectionRefusedError("bad_pid_or_token")
        _sid_to_pid[sid] = pid
    elif role != "board":
        supplied = str(auth.get("passphrase") or "")
        if supplied != room.passphrase:
            raise socketio.exceptions.ConnectionRefusedError("passphrase_required")
    await sio.enter_room(sid, code)
    _sid_to_room[sid] = code
    _sid_to_role[sid] = role


_lanpeer = mount_socketio(sio, room_of=lambda s: _sid_to_room.get(s))


@sio.on("peer:buzzForward")
async def on_peer_buzz_forward(sid, msg):
    """Board forwards a WebRTC-received buzz to the server.

    The board is the authoritative race judge: by the time this event
    arrives, the board has already decided which player buzzed first
    and in what order. The server just converts the forwarded sid to
    an internal pid and funnels into the same ``room.game.buzz(pid)``
    call the raw-WS path uses, so game-state effects are identical.
    Only board sockets are trusted — a player cannot forward for
    another player.
    """
    if _sid_to_role.get(sid) != "board":
        return
    room_code = _sid_to_room.get(sid)
    if not room_code:
        return
    room = registry.get(room_code)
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
    await _make_broadcaster(room)()


@sio.on("player:buzz")
async def on_player_buzz(sid, _msg=None):
    """Socket.IO-fallback buzz from a player whose WebRTC data channel
    never came up (AP client isolation, mobile data instead of LAN,
    etc.). The lan-peer client calls this via its ``fallbackEmit``
    hook; race ordering degrades to server-arrival order, same as the
    existing raw-WS buzz path."""
    if _sid_to_role.get(sid) != "player":
        return
    pid = _sid_to_pid.get(sid)
    if not pid:
        return
    room_code = _sid_to_room.get(sid)
    if not room_code:
        return
    room = registry.get(room_code)
    if room is None:
        return
    try:
        await room.game.buzz(pid)
    except ValueError:
        return
    await _make_broadcaster(room)()


@sio.event
async def disconnect(sid):
    # Order matters: lan-peer reads the room via room_of before we clear
    # the mapping, so boardGone can still be delivered.
    await _lanpeer.on_disconnect(sid)
    _sid_to_room.pop(sid, None)
    _sid_to_role.pop(sid, None)
    _sid_to_pid.pop(sid, None)


# Serve the lan-peer browser JS at the same URL as the Node sibling so
# game pages don't know which backend they're talking to.
_LANPEER_BROWSER = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "..",
    "lan-peer-python",
    "browser",
)
if os.path.isdir(_LANPEER_BROWSER):
    app.mount(
        "/lan-peer",
        _NoCacheStaticFiles(directory=_LANPEER_BROWSER),
        name="lan-peer",
    )
else:
    log.warning(
        "lan-peer browser dir not found at %s — install lan-peer-python",
        _LANPEER_BROWSER,
    )


# ---------------------------------------------------------------------------
# Broadcaster factory — bound to a specific Room
# ---------------------------------------------------------------------------

def _make_broadcaster(room: Room):
    async def broadcast() -> None:
        """Push the current snapshot to every socket in THIS room."""
        snap = room.game.host_snapshot()
        try:
            await room.connections.send_to_host({"type": "state", "snapshot": snap})
        except Exception:
            log.exception("[%s] host broadcast failed", room.code)
        try:
            await room.connections.send_to_board({"type": "state", "snapshot": snap})
        except Exception:
            log.exception("[%s] board broadcast failed", room.code)
        for pid in list(room.game.players.keys()):
            if pid in room.connections.player_sockets:
                try:
                    await room.connections.send_to_player(
                        pid, {"type": "state", "snapshot": room.game.player_snapshot(pid)}
                    )
                except Exception:
                    log.exception("[%s] player broadcast failed for %s", room.code, pid)
        room.touch()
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
            "socket_count": room.connections.socket_count(),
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
    for ws in list(room.connections.host_sockets):
        try: await ws.close(code=4404)
        except Exception: pass
    for ws in list(room.connections.board_sockets):
        try: await ws.close(code=4404)
        except Exception: pass
    for pid, bucket in list(room.connections.player_sockets.items()):
        for ws in list(bucket):
            try: await ws.close(code=4404)
            except Exception: pass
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
    # Kick everyone who's still connected.
    for ws in list(room.connections.host_sockets):
        try: await ws.close(code=4404)
        except Exception: pass
    for ws in list(room.connections.board_sockets):
        try: await ws.close(code=4404)
        except Exception: pass
    for pid, bucket in list(room.connections.player_sockets.items()):
        for ws in list(bucket):
            try: await ws.close(code=4404)
            except Exception: pass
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
# Per-room JSON API
# ---------------------------------------------------------------------------

@app.post("/api/join")
async def api_join(payload: dict):
    """Player joins a room. Needs the room's passphrase."""
    room = _require_room((payload or {}).get("room"))
    _require_passphrase(room, (payload or {}).get("passphrase"))
    name = (payload or {}).get("name", "")
    try:
        p = room.game.add_player(name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await _make_broadcaster(room)()
    return {"pid": p.pid, "token": p.token, "name": p.name, "room": room.code}


@app.post("/api/load_game")
async def api_load_game(payload: dict):
    room = _require_room((payload or {}).get("room"))
    _require_passphrase(room, (payload or {}).get("passphrase"))
    gid = (payload or {}).get("game_id", "").strip()
    random_pick = bool((payload or {}).get("random"))
    try:
        if random_pick:
            data = get_random_game()
        else:
            if not gid:
                raise HTTPException(status_code=400, detail="Missing game_id")
            data = get_game(gid)
    except RetrievalException as e:
        raise HTTPException(status_code=502, detail=f"Could not load game: {e}")
    except Exception as e:
        log.exception("Load failed")
        raise HTTPException(status_code=500, detail=str(e))
    if not data.valid():
        raise HTTPException(status_code=502,
                            detail="Game loaded but is incomplete or malformed")
    room.game.load_game(data)
    await _make_broadcaster(room)()
    return {"ok": True, "data": data.to_dict()}


@app.post("/api/start")
async def api_start(payload: dict):
    room = _require_room((payload or {}).get("room"))
    _require_passphrase(room, (payload or {}).get("passphrase"))
    try:
        room.game.start_game()
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await _make_broadcaster(room)()
    return {"ok": True}


@app.post("/api/adjust_score")
async def api_adjust_score(payload: dict):
    room = _require_room((payload or {}).get("room"))
    _require_passphrase(room, (payload or {}).get("passphrase"))
    pid = (payload or {}).get("pid")
    delta = int((payload or {}).get("delta", 0))
    room.game.adjust_score(pid, delta)
    await _make_broadcaster(room)()
    return {"ok": True}


@app.post("/api/restart")
async def api_restart(payload: dict):
    room = _require_room((payload or {}).get("room"))
    _require_passphrase(room, (payload or {}).get("passphrase"))
    room.game.restart()
    await _make_broadcaster(room)()
    return {"ok": True}


@app.post("/api/end_game")
async def api_end_game(payload: dict):
    """Host ends the current game mid-play — scores freeze, winners
    computed from the current leaderboard, end screen shown."""
    room = _require_room((payload or {}).get("room"))
    _require_passphrase(room, (payload or {}).get("passphrase"))
    room.game.end_game()
    await _make_broadcaster(room)()
    return {"ok": True}


# ---------------------------------------------------------------------------
# WebSockets
# ---------------------------------------------------------------------------

@app.websocket("/ws/board")
async def ws_board(ws: WebSocket):
    """Read-only state feed for the main display. No passphrase."""
    await ws.accept()
    code = sanitize_code(ws.query_params.get("room") or DEFAULT_ROOM_CODE) or DEFAULT_ROOM_CODE
    room = registry.get(code)
    if room is None:
        await ws.close(code=4404)
        return
    room.connections.add_board(ws)
    room.touch()
    try:
        await ws.send_text(json.dumps({"type": "state", "snapshot": room.game.host_snapshot()}))
        while True:
            # Discard anything a display sends; it has no commands.
            await ws.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        room.connections.remove_board(ws)


@app.websocket("/ws/host")
async def ws_host(ws: WebSocket):
    await ws.accept()
    code = sanitize_code(ws.query_params.get("room") or DEFAULT_ROOM_CODE) or DEFAULT_ROOM_CODE
    room = registry.get(code)
    if room is None:
        await ws.close(code=4404)
        return
    supplied = ws.query_params.get("passphrase", "")
    if supplied != room.passphrase:
        await ws.close(code=4403)
        return
    room.connections.add_host(ws)
    room.touch()
    broadcast = _make_broadcaster(room)
    try:
        await ws.send_text(json.dumps({"type": "state", "snapshot": room.game.host_snapshot()}))
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            await _handle_host_msg(room, broadcast, msg)
    except WebSocketDisconnect:
        pass
    finally:
        room.connections.remove_host(ws)


async def _handle_host_msg(room: Room, broadcast, msg: dict) -> None:
    kind = msg.get("type")
    try:
        if kind == "pick_clue":
            await room.game.pick_clue(int(msg["col"]), int(msg["row"]))
        elif kind == "advance":
            await room.game.advance()
        elif kind == "correct":
            if room.game.state == STATE_FINAL_JUDGE:
                await room.game.judge_final(True)
            else:
                await room.game.judge(True)
        elif kind == "incorrect":
            if room.game.state == STATE_FINAL_JUDGE:
                await room.game.judge_final(False)
            else:
                await room.game.judge(False)
        elif kind == "adjust_score":
            room.game.adjust_score(msg["pid"], int(msg["delta"]))
        elif kind == "restart":
            room.game.restart()
        elif kind == "end_game":
            room.game.end_game()
        elif kind == "remove_player":
            room.game.remove_player(msg["pid"])
        elif kind == "ping":
            pass
    except ValueError as e:
        await room.connections.send_to_host({"type": "error", "message": str(e)})
    await broadcast()


@app.websocket("/ws/player")
async def ws_player(ws: WebSocket):
    await ws.accept()
    code = sanitize_code(ws.query_params.get("room") or DEFAULT_ROOM_CODE) or DEFAULT_ROOM_CODE
    room = registry.get(code)
    if room is None:
        await ws.close(code=4404)
        return
    pid = ws.query_params.get("pid")
    token = ws.query_params.get("token")
    if not pid or not token:
        await ws.close(code=4400)
        return
    p = room.game.get_player(pid)
    if p is None or p.token != token:
        await ws.close(code=4401)
        return
    p.connected = True
    room.connections.add_player(pid, ws)
    room.touch()
    broadcast = _make_broadcaster(room)
    await broadcast()
    try:
        await ws.send_text(json.dumps({"type": "state", "snapshot": room.game.player_snapshot(pid)}))
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            await _handle_player_msg(room, broadcast, pid, msg)
    except WebSocketDisconnect:
        pass
    finally:
        room.connections.remove_player(pid, ws)
        if pid not in room.connections.player_sockets:
            player = room.game.get_player(pid)
            if player:
                player.connected = False
            await broadcast()


async def _handle_player_msg(room: Room, broadcast, pid: str, msg: dict) -> None:
    kind = msg.get("type")
    try:
        if kind == "buzz":
            await room.game.buzz(pid)
        elif kind == "dd_wager":
            await room.game.submit_dd_wager(pid, int(msg.get("wager", 0)))
        elif kind == "final_wager":
            await room.game.submit_final_wager(pid, int(msg.get("wager", 0)))
        elif kind == "final_answer":
            await room.game.submit_final_answer(pid, str(msg.get("answer", "")))
        elif kind == "ping":
            pass
    except ValueError as e:
        await room.connections.send_to_player(pid, {"type": "error", "message": str(e)})
    await broadcast()


# ---------------------------------------------------------------------------
# ASGI entry point: Socket.IO server with FastAPI mounted underneath.
# Everything the FastAPI app served (HTTP routes, /ws/* raw WebSockets,
# /static, /mcp, /lan-peer) is still reachable at the same URLs; the
# Socket.IO engine owns only /socket.io/.
# ---------------------------------------------------------------------------
sio_app = socketio.ASGIApp(sio, other_asgi_app=app)
