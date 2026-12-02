"""FastAPI server for JParty-Web.

Serves two pages:
  /           host page (big screen, keyboard driven)
  /play       player page (phone buzzer)
and three WebSockets:
  /ws/host    host control channel
  /ws/player  player buzzer channel (requires ?token=... from /join)
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import os
import socket
from typing import Optional

import qrcode
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .game import (
    Game,
    STATE_ANSWERING,
    STATE_BOARD,
    STATE_CLUE,
    STATE_DD_WAGER,
    STATE_END,
    STATE_FINAL_CATEGORY,
    STATE_FINAL_CLUE,
    STATE_FINAL_JUDGE,
    STATE_ROUND_INTRO,
    STATE_WELCOME,
)
from .retrieve import RetrievalException, get_game, get_random_game

log = logging.getLogger("jparty")
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

app = FastAPI(title="JParty-Web")
app.mount("/static", StaticFiles(directory=os.path.join(BASE_DIR, "static")), name="static")
templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))


# ---------------------------------------------------------------------------
# WebSocket registry + broadcaster
# ---------------------------------------------------------------------------

class Connections:
    def __init__(self) -> None:
        self.host_sockets: set[WebSocket] = set()
        self.board_sockets: set[WebSocket] = set()
        # pid -> set of sockets (allow multiple tabs for same player)
        self.player_sockets: dict[str, set[WebSocket]] = {}

    async def add_host(self, ws: WebSocket) -> None:
        self.host_sockets.add(ws)

    async def remove_host(self, ws: WebSocket) -> None:
        self.host_sockets.discard(ws)

    async def add_board(self, ws: WebSocket) -> None:
        self.board_sockets.add(ws)

    async def remove_board(self, ws: WebSocket) -> None:
        self.board_sockets.discard(ws)

    async def add_player(self, pid: str, ws: WebSocket) -> None:
        self.player_sockets.setdefault(pid, set()).add(ws)

    async def remove_player(self, pid: str, ws: WebSocket) -> None:
        if pid in self.player_sockets:
            self.player_sockets[pid].discard(ws)
            if not self.player_sockets[pid]:
                self.player_sockets.pop(pid, None)

    async def send_to_host(self, msg: dict) -> None:
        payload = json.dumps(msg)
        dead = []
        for ws in list(self.host_sockets):
            try:
                await ws.send_text(payload)
            except Exception:
                dead.append(ws)
        for d in dead:
            self.host_sockets.discard(d)

    async def send_to_board(self, msg: dict) -> None:
        payload = json.dumps(msg)
        dead = []
        for ws in list(self.board_sockets):
            try:
                await ws.send_text(payload)
            except Exception:
                dead.append(ws)
        for d in dead:
            self.board_sockets.discard(d)

    async def send_to_player(self, pid: str, msg: dict) -> None:
        sockets = self.player_sockets.get(pid, set())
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


connections = Connections()


async def broadcast() -> None:
    """Push the current snapshot to every connected host, board, and player."""
    snap = game.host_snapshot()
    try:
        await connections.send_to_host({"type": "state", "snapshot": snap})
    except Exception:
        log.exception("host broadcast failed")
    try:
        await connections.send_to_board({"type": "state", "snapshot": snap})
    except Exception:
        log.exception("board broadcast failed")
    for pid in list(game.players.keys()):
        if pid in connections.player_sockets:
            try:
                await connections.send_to_player(
                    pid, {"type": "state", "snapshot": game.player_snapshot(pid)}
                )
            except Exception:
                log.exception("player broadcast failed for %s", pid)


game = Game(broadcast_cb=broadcast)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _local_ip() -> str:
    """Best-effort LAN IP so the QR code points phones at the right host."""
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


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
async def board_page(request: Request):
    """The shared/main display: board, clue text, scores, and the join QR."""
    ip = _local_ip()
    port = request.url.port or 8000
    join_url = f"http://{ip}:{port}/play"
    host_url = f"http://{ip}:{port}/host"
    return templates.TemplateResponse(request, "board.html", {
        "join_url": join_url,
        "qr_data_url": _qr_data_url(join_url),
        "host_url": host_url,
        "host_qr_data_url": _qr_data_url(host_url),
    })


@app.get("/host", response_class=HTMLResponse)
async def host_page(request: Request):
    """Private control panel: load game, pick clues, see answers, judge,
    adjust scores."""
    return templates.TemplateResponse(request, "host.html", {})


@app.get("/play", response_class=HTMLResponse)
async def player_page(request: Request):
    return templates.TemplateResponse(request, "player.html", {})


# ---------------------------------------------------------------------------
# JSON API
# ---------------------------------------------------------------------------

@app.post("/api/join")
async def api_join(payload: dict):
    name = (payload or {}).get("name", "")
    try:
        p = game.add_player(name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await broadcast()
    return {"pid": p.pid, "token": p.token, "name": p.name}


@app.post("/api/load_game")
async def api_load_game(payload: dict):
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
    game.load_game(data)
    await broadcast()
    return {"ok": True, "data": data.to_dict()}


@app.post("/api/start")
async def api_start():
    try:
        game.start_game()
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await broadcast()
    return {"ok": True}


@app.post("/api/adjust_score")
async def api_adjust_score(payload: dict):
    pid = payload.get("pid")
    delta = int(payload.get("delta", 0))
    game.adjust_score(pid, delta)
    await broadcast()
    return {"ok": True}


@app.post("/api/restart")
async def api_restart():
    game.restart()
    await broadcast()
    return {"ok": True}


# ---------------------------------------------------------------------------
# WebSockets
# ---------------------------------------------------------------------------

@app.websocket("/ws/board")
async def ws_board(ws: WebSocket):
    """Read-only state feed for the main display."""
    await ws.accept()
    await connections.add_board(ws)
    try:
        await ws.send_text(json.dumps({"type": "state", "snapshot": game.host_snapshot()}))
        while True:
            # Discard whatever a display sends; it has no commands.
            await ws.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        await connections.remove_board(ws)


@app.websocket("/ws/host")
async def ws_host(ws: WebSocket):
    await ws.accept()
    await connections.add_host(ws)
    try:
        await ws.send_text(json.dumps({"type": "state", "snapshot": game.host_snapshot()}))
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            await handle_host_msg(msg)
    except WebSocketDisconnect:
        pass
    finally:
        await connections.remove_host(ws)


async def handle_host_msg(msg: dict) -> None:
    kind = msg.get("type")
    try:
        if kind == "pick_clue":
            await game.pick_clue(int(msg["col"]), int(msg["row"]))
        elif kind == "advance":
            await game.advance()
        elif kind == "correct":
            if game.state == STATE_FINAL_JUDGE:
                await game.judge_final(True)
            else:
                await game.judge(True)
        elif kind == "incorrect":
            if game.state == STATE_FINAL_JUDGE:
                await game.judge_final(False)
            else:
                await game.judge(False)
        elif kind == "adjust_score":
            game.adjust_score(msg["pid"], int(msg["delta"]))
        elif kind == "restart":
            game.restart()
        elif kind == "remove_player":
            game.remove_player(msg["pid"])
        elif kind == "ping":
            pass
    except ValueError as e:
        await connections.send_to_host({"type": "error", "message": str(e)})
    await broadcast()


@app.websocket("/ws/player")
async def ws_player(ws: WebSocket):
    pid = ws.query_params.get("pid")
    token = ws.query_params.get("token")
    # Accept first so the close code reaches the client; closing before accept
    # just returns HTTP 403 and loses the code.
    await ws.accept()
    if not pid or not token:
        await ws.close(code=4400)
        return
    p = game.get_player(pid)
    if p is None or p.token != token:
        await ws.close(code=4401)
        return
    p.connected = True
    await connections.add_player(pid, ws)
    await broadcast()
    try:
        await ws.send_text(json.dumps({"type": "state", "snapshot": game.player_snapshot(pid)}))
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            await handle_player_msg(pid, msg)
    except WebSocketDisconnect:
        pass
    finally:
        await connections.remove_player(pid, ws)
        # Mark disconnected if this was the last socket
        if pid not in connections.player_sockets:
            player = game.get_player(pid)
            if player:
                player.connected = False
            await broadcast()


async def handle_player_msg(pid: str, msg: dict) -> None:
    kind = msg.get("type")
    try:
        if kind == "buzz":
            await game.buzz(pid)
        elif kind == "dd_wager":
            await game.submit_dd_wager(pid, int(msg.get("wager", 0)))
        elif kind == "final_wager":
            await game.submit_final_wager(pid, int(msg.get("wager", 0)))
        elif kind == "final_answer":
            await game.submit_final_answer(pid, str(msg.get("answer", "")))
        elif kind == "ping":
            pass
    except ValueError as e:
        await connections.send_to_player(pid, {"type": "error", "message": str(e)})
    await broadcast()
