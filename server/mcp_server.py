"""MCP server exposing the custom-games CRUD so AI agents can design games.

This runs as a Streamable HTTP MCP endpoint at /mcp, mounted by server.main.
Every request needs an `Authorization: Bearer <key>` header, where <key> is
stored in `$JPARTY_DATA_DIR/mcp_api_key` (mode 0600). On first boot the key
is generated and written there; subsequent boots read the same file. The
key is printed to stdout on startup so an admin running the container can
see it. Rotation = `rm` the file, restart the service.

The four tools exposed mirror the REST surface the editor uses:
  * list_games()
  * get_game(id)        — read the full JSON doc
  * save_game(doc)      — create or overwrite one game
  * delete_game(id)
"""

from __future__ import annotations

import logging
import os
import secrets
import sys
from typing import Any

from mcp.server.mcpserver import MCPServer
from starlette.applications import Starlette
from starlette.responses import JSONResponse

from . import games_store
from .games_store import CustomGameError

log = logging.getLogger("jparty.mcp")

API_KEY_FILENAME = "mcp_api_key"


# ---------------------------------------------------------------------------
# API-key persistence
# ---------------------------------------------------------------------------

def _key_path() -> str:
    """Resolve the on-disk path for the MCP API key.

    Lives beside the games dir so the whole MCP state is one bind mount.
    """
    root = os.environ.get("JPARTY_DATA_DIR") or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "data",
    )
    os.makedirs(root, exist_ok=True)
    return os.path.join(root, API_KEY_FILENAME)


def load_or_create_api_key() -> tuple[str, bool]:
    """Return (api_key, was_created). The key file is written 0600.

    Idempotent: calling it twice without deleting the file in between
    returns the same key both times.
    """
    path = _key_path()
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            key = f.read().strip()
        if key:
            return key, False
        # Fall through to regenerate for an empty file
    key = secrets.token_urlsafe(32)
    with open(path, "w", encoding="utf-8") as f:
        f.write(key + "\n")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return key, True


def banner(key: str, was_created: bool) -> str:
    """Pretty block the main process prints to stdout on boot."""
    status = "generated" if was_created else "loaded from disk"
    path = _key_path()
    bar = "=" * 72
    return (
        f"\n{bar}\n"
        f"  JParty MCP API key ({status})\n"
        f"  key:     {key}\n"
        f"  file:    {path}\n"
        f"  rotate:  rm {path!s}  &&  restart the service\n"
        f"  usage:   add header 'Authorization: Bearer {key}' to /mcp requests\n"
        f"{bar}\n"
    )


# ---------------------------------------------------------------------------
# MCP server
# ---------------------------------------------------------------------------

# Single source of truth for the game document shape. Returned by
# explain_schema and embedded in the server instructions so agents know
# the exact structure before they call save_game.
GAME_SCHEMA = {
    "type": "object",
    "required": ["id"],
    "properties": {
        "id": {"type": "string",
               "description": "Unique game identifier. [A-Za-z0-9_-]{1,32}. "
                              "Must NOT be a pure 1-6 digit number (reserved for J-Archive)."},
        "name": {"type": "string", "description": "Display name shown on the host page."},
        "author": {"type": "string"},
        "date": {"type": "string", "description": "Free-form date or season label."},
        "comments": {"type": "string"},
        "single": {
            "type": "object",
            "description": "The Jeopardy round (clue values $200-$1000).",
            "properties": {
                "categories": {
                    "type": "array", "minItems": 6, "maxItems": 6,
                    "items": {"type": "string"},
                    "description": "6 category headers, left to right.",
                },
                "clues": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["col", "row", "text", "answer"],
                        "properties": {
                            "col": {"type": "integer", "minimum": 0, "maximum": 5,
                                    "description": "Column 0-5 (matches categories)."},
                            "row": {"type": "integer", "minimum": 0, "maximum": 4,
                                    "description": "Row 0-4 (0=$200, 4=$1000 in single)."},
                            "text": {"type": "string", "description": "Clue shown to players."},
                            "answer": {"type": "string",
                                       "description": "Correct response the host reveals."},
                            "dd": {"type": "boolean", "default": False,
                                   "description": "Daily Double flag. The engine re-rolls "
                                                  "DD placements at every game start, so "
                                                  "this value is ignored at play time."},
                        },
                    },
                },
            },
        },
        "double": {
            "type": "object",
            "description": "The Double Jeopardy round (clue values $400-$2000).",
            "properties": {
                "categories": {"type": "array", "minItems": 6, "maxItems": 6,
                               "items": {"type": "string"}},
                "clues": {"type": "array", "items": {"$ref": "#/properties/single/properties/clues/items"}},
            },
        },
        "final": {
            "type": "object",
            "description": "Final Jeopardy (one clue).",
            "properties": {
                "category": {"type": "string"},
                "text": {"type": "string"},
                "answer": {"type": "string"},
            },
        },
    },
}

GAME_EXAMPLE = {
    "id": "SAMPLE-GAME",
    "name": "Sample Trivia Night",
    "author": "AI agent",
    "date": "2026-12-02",
    "comments": "A minimal example — one clue per round + Final.",
    "single": {
        "categories": ["SCIENCE", "HISTORY", "MOVIES", "MUSIC", "FOOD", "SPORTS"],
        "clues": [
            {"col": 0, "row": 0, "text": "Chemical formula for water.", "answer": "What is H2O?"},
            {"col": 1, "row": 2, "text": "Year the Berlin Wall fell.", "answer": "What is 1989?"},
        ],
    },
    "double": {
        "categories": ["GEOGRAPHY", "LIT", "TECH", "ART", "ANIMALS", "MYTHOLOGY"],
        "clues": [
            {"col": 2, "row": 1, "text": "Protocol that powers the web.", "answer": "What is HTTP?"},
        ],
    },
    "final": {
        "category": "US HISTORY",
        "text": "The only U.S. president to resign from office.",
        "answer": "Who was Richard Nixon?",
    },
}


def build_mcp_server() -> MCPServer:
    srv = MCPServer(
        "jparty-games",
        instructions=(
            "Design and manage custom Jeopardy games stored on this JParty "
            "server. A game has two 6x5 boards (Jeopardy and Double "
            "Jeopardy) plus a Final Jeopardy clue.\n\n"
            "Call `explain_schema` first to get the full JSON structure "
            "and a worked example — do not guess. Then use `list_games`, "
            "`get_game`, `save_game`, and `delete_game` to manage the "
            "store.\n\n"
            "ID rules: [A-Za-z0-9_-] up to 32 chars, and NOT a pure 1-6 "
            "digit number (those are reserved for J-Archive routing).\n\n"
            "Partial drafts are allowed — a game only needs to be complete "
            "(30 clues per round + Final) to actually be played."
        ),
    )

    @srv.tool()
    def explain_schema() -> dict:
        """Return the JSON schema and a worked example of the game document.

        Call this before save_game if you don't already know the format.
        The response has:
          * `schema`: full JSON Schema (draft-07 style) for a game doc.
          * `example`: a minimal but valid sample document.
          * `id_rules`: the character + length rules for game IDs.
          * `grid`: what column/row indices mean on each board.
          * `values`: the dollar value for each row of each round.
        """
        return {
            "schema": GAME_SCHEMA,
            "example": GAME_EXAMPLE,
            "id_rules": (
                "[A-Za-z0-9_-] up to 32 chars, not a pure 1-6 digit number "
                "(those are reserved for J-Archive game IDs)."
            ),
            "grid": {
                "col": "0-5, left to right, matches the categories array index.",
                "row": "0-4, top to bottom.",
                "cell_count_per_round": 30,
            },
            "values": {
                "single": [200, 400, 600, 800, 1000],
                "double": [400, 800, 1200, 1600, 2000],
                "note": "Row 0 is the cheapest, row 4 the most expensive.",
            },
            "notes": [
                "Daily Double positions are re-rolled by the game engine at "
                "every game start (1 in Single, 2 in Double), so the `dd` "
                "field you set is ignored at play time.",
                "Partial drafts are saved as-is; the host picker will mark "
                "them as drafts and disable loading until all 30+30+Final "
                "cells are filled.",
            ],
        }

    @srv.tool()
    def list_games() -> list[dict]:
        """List every custom game stored on this server.

        Each entry carries: id, name, author, date, single_filled (0-30),
        double_filled (0-30), has_final (bool).
        """
        return games_store.list_games()

    @srv.tool()
    def get_game(id: str) -> dict:
        """Read the full JSON document for one custom game by id.

        Returns the game document on success, or `{ok: False, error: ...}`
        if the game doesn't exist or the id is invalid. The document shape
        matches the schema from `explain_schema`.
        """
        try:
            return games_store.read_game(id)
        except CustomGameError as e:
            return {"ok": False, "error": str(e)}

    @srv.tool()
    def save_game(doc: dict) -> dict:
        """Create or overwrite one custom game.

        `doc` is a game document matching `explain_schema().schema`. It
        MUST include an `id` field. Categories are padded to 6; clues
        outside the 6x5 grid are dropped. Partial games are allowed.

        Returns `{ok: True, game: <summary>}` on success, or
        `{ok: False, error: "<why>"}` when validation fails (bad id,
        malformed doc, etc.). The summary has: id, name, author, date,
        single_filled, double_filled, has_final.
        """
        if not isinstance(doc, dict):
            return {"ok": False, "error": "doc must be a JSON object"}
        gid = str(doc.get("id") or "").strip()
        if not gid:
            return {"ok": False,
                    "error": "doc.id is required — call explain_schema for format"}
        try:
            saved = games_store.write_game(gid, doc)
        except CustomGameError as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "game": games_store.doc_summary(saved, saved["id"])}

    @srv.tool()
    def delete_game(id: str) -> dict:
        """Permanently delete one custom game by id.

        Returns `{ok: True, deleted: <id>}` on success, or
        `{ok: False, error: "<why>"}` when the id is invalid or the game
        isn't present.
        """
        try:
            gone = games_store.delete_game(id)
        except CustomGameError as e:
            return {"ok": False, "error": str(e)}
        if not gone:
            return {"ok": False, "error": f"Game {id!r} not found"}
        return {"ok": True, "deleted": id}

    return srv


# ---------------------------------------------------------------------------
# Auth wrapper for the mounted MCP app
# ---------------------------------------------------------------------------

def _bearer_gate(inner, expected_key: str):
    """Wrap an ASGI app in a Bearer-token check.

    Done at the ASGI layer (not as Starlette middleware) because the inner
    MCP app's middleware stack is already built when we get it, so adding
    a Starlette middleware after the fact is a no-op.
    """
    async def app(scope, receive, send):
        if scope["type"] != "http":
            # WebSocket/lifespan pass through — the MCP transport is HTTP-only
            # so there's nothing to authenticate for other scopes.
            return await inner(scope, receive, send)
        auth = ""
        for name, value in scope.get("headers", []):
            if name == b"authorization":
                auth = value.decode("latin-1")
                break
        ok = False
        if auth.lower().startswith("bearer "):
            token = auth.split(None, 1)[1].strip()
            ok = secrets.compare_digest(token, expected_key)
        if not ok:
            resp = JSONResponse(
                {"error": "unauthorized", "hint": "send Authorization: Bearer <key>"},
                status_code=401,
                headers={"www-authenticate": 'Bearer realm="jparty-mcp"'},
            )
            return await resp(scope, receive, send)
        return await inner(scope, receive, send)
    return app


def build_mcp_app(api_key: str):
    """Build the MCP app.

    Returns (gated_asgi_app, inner_starlette_app):

    * `gated_asgi_app` is what the main FastAPI app mounts at /mcp. It
      wraps the inner Starlette in a Bearer-token check.
    * `inner_starlette_app` is the underlying Starlette app from the MCP
      SDK. The main app needs direct access to it so it can enter its
      `router.lifespan_context` — otherwise the MCP streamable-http
      session manager's task group is never started and the first tool
      call raises "Task group is not initialized."

    The MCP route lives at the inner app's root (`/`) so when FastAPI
    mounts this app at `/mcp` the agent-facing URL is a clean `/mcp`.

    TransportSecuritySettings is relaxed to allow any Host/Origin — the
    server is meant to be reachable from LAN agents, and the Bearer key
    is the real access control.
    """
    from mcp.server.transport_security import TransportSecuritySettings
    srv = build_mcp_server()
    inner = srv.streamable_http_app(
        streamable_http_path="/",
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=False,
        ),
    )
    return _bearer_gate(inner, api_key), inner
