"""On-disk store for custom games built in the editor.

Each game is one JSON file at $JPARTY_DATA_DIR/games/<id>.json. The data dir
defaults to ./data under the project root and is meant to be mounted as a
Docker volume so games survive container rebuilds.

Game ID rules (enforced by validate_custom_id):
  * 1-32 chars, [A-Za-z0-9_-] only
  * Must NOT be purely 1-6 digits — that pattern is reserved for J-Archive
    IDs (otherwise `get_game` would route to the online archive instead of
    looking up the local file).
"""

from __future__ import annotations

import json
import os
import re
import time
from typing import Optional

from .constants import MONIES
from .retrieve import Board, FinalBoard, GameData, Question

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DATA_DIR = os.path.join(BASE_DIR, "data")
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_JARCHIVE_RESERVED = re.compile(r"^\d{1,6}$")


class CustomGameError(Exception):
    """Raised for invalid IDs, bad schema, or I/O problems."""


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

def data_dir() -> str:
    """Resolved games directory (<data root>/games). Created on demand."""
    root = os.environ.get("JPARTY_DATA_DIR", DEFAULT_DATA_DIR)
    games = os.path.join(root, "games")
    os.makedirs(games, exist_ok=True)
    return games


def _path_for(game_id: str) -> str:
    gid = validate_custom_id(game_id)
    return os.path.join(data_dir(), f"{gid}.json")


# ---------------------------------------------------------------------------
# ID validation
# ---------------------------------------------------------------------------

def validate_custom_id(game_id: str) -> str:
    """Strict ID validation. Raises CustomGameError on any violation."""
    if not isinstance(game_id, str):
        raise CustomGameError("Game ID must be a string")
    gid = game_id.strip()
    if not gid:
        raise CustomGameError("Game ID required")
    if not _ID_RE.match(gid):
        raise CustomGameError(
            "Game ID may only contain letters, digits, dashes and underscores "
            "(max 32 chars)"
        )
    if _JARCHIVE_RESERVED.match(gid):
        raise CustomGameError(
            "Game IDs that are 1-6 digits are reserved for J-Archive. "
            "Use a letter, a dash, or 7+ characters."
        )
    return gid


def is_custom_id(game_id: str) -> bool:
    """Quick predicate: would validate_custom_id accept this?"""
    try:
        validate_custom_id(game_id)
    except CustomGameError:
        return False
    return True


# ---------------------------------------------------------------------------
# Schema <-> GameData conversion
# ---------------------------------------------------------------------------

def _board_from_rows(cats: list, clues: list, round_idx: int) -> Board:
    """Build a Board from a list of category names and a list of clue dicts."""
    cats = [(c or "")[:64] for c in (cats or [])]
    while len(cats) < 6:
        cats.append("")
    cats = cats[:6]
    by_index: dict[tuple, Question] = {}
    for c in clues or []:
        try:
            col = int(c.get("col", -1))
            row = int(c.get("row", -1))
        except (TypeError, ValueError):
            continue
        if not (0 <= col < 6 and 0 <= row < 5):
            continue
        text = str(c.get("text", "") or "").strip()
        answer = str(c.get("answer", "") or "").strip()
        dd = bool(c.get("dd", False))
        by_index[(col, row)] = Question(
            index=(col, row),
            text=text,
            answer=answer,
            category=cats[col],
            value=MONIES[round_idx][row],
            dd=dd,
        )
    # Fill empty cells with placeholder-complete questions so the board
    # picker renders them crossed out (same treatment as unrevealed
    # J-Archive clues).
    questions: list = []
    for row in range(5):
        for col in range(6):
            if (col, row) in by_index:
                questions.append(by_index[(col, row)])
            else:
                questions.append(Question(
                    index=(col, row),
                    text="",
                    answer="",
                    category=cats[col],
                    value=MONIES[round_idx][row],
                    dd=False,
                    complete=True,
                ))
    return Board(categories=cats, questions=questions, dj=(round_idx == 1))


def doc_to_game(doc: dict, game_id: str) -> GameData:
    """Turn a JSON document into a loaded GameData."""
    if not isinstance(doc, dict):
        raise CustomGameError("Game JSON must be an object")
    single_raw = doc.get("single") or {}
    double_raw = doc.get("double") or {}
    final_raw = doc.get("final") or {}
    single = _board_from_rows(single_raw.get("categories"),
                              single_raw.get("clues"), round_idx=0)
    double = _board_from_rows(double_raw.get("categories"),
                              double_raw.get("clues"), round_idx=1)
    final_q = Question(
        index=(0, 0),
        text=str(final_raw.get("text", "") or "").strip(),
        answer=str(final_raw.get("answer", "") or "").strip(),
        category=str(final_raw.get("category", "") or "").strip(),
        value=0,
        dd=False,
    )
    final = FinalBoard(category=final_q.category, question=final_q)
    # Count unrevealed (= empty) clues across both boards.
    unrevealed = sum(
        1 for b in (single, double)
        for q in b.questions
        if not q.text and not q.answer
    )
    return GameData(
        rounds=[single, double, final],
        date=str(doc.get("date", "") or ""),
        comments=str(doc.get("comments", "") or ""),
        game_id=game_id,
        source="custom",
        unrevealed=unrevealed,
    )


def doc_summary(doc: dict, game_id: str) -> dict:
    """Short summary for a listing (lobby/editor index)."""
    name = str((doc or {}).get("name", "") or game_id)
    author = str((doc or {}).get("author", "") or "")
    date = str((doc or {}).get("date", "") or "")
    single = (doc or {}).get("single") or {}
    double = (doc or {}).get("double") or {}
    final = (doc or {}).get("final") or {}
    def count(section): return len([c for c in (section.get("clues") or [])
                                    if (c.get("text") or c.get("answer"))])
    return {
        "id": game_id,
        "name": name,
        "author": author,
        "date": date,
        "single_filled": count(single),
        "double_filled": count(double),
        "has_final": bool(final.get("text") and final.get("answer")),
    }


# ---------------------------------------------------------------------------
# Disk I/O
# ---------------------------------------------------------------------------

def list_games() -> list[dict]:
    out = []
    for name in sorted(os.listdir(data_dir())):
        if not name.endswith(".json"):
            continue
        gid = name[:-5]
        try:
            with open(os.path.join(data_dir(), name), "r", encoding="utf-8") as f:
                doc = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        out.append(doc_summary(doc, gid))
    return out


def read_game(game_id: str) -> dict:
    path = _path_for(game_id)
    if not os.path.exists(path):
        raise CustomGameError(f"Game {game_id!r} not found")
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def write_game(game_id: str, doc: dict) -> dict:
    """Persist a game document, stamping updated_at and keeping id consistent."""
    gid = validate_custom_id(game_id)
    if not isinstance(doc, dict):
        raise CustomGameError("Game JSON must be an object")
    doc["id"] = gid
    doc["updated_at"] = int(time.time())
    if "created_at" not in doc:
        doc["created_at"] = doc["updated_at"]
    # Light schema normalization to keep stored files tidy
    for key, default in (("name", gid), ("author", ""), ("date", ""),
                         ("comments", "")):
        doc[key] = str(doc.get(key, default) or default)
    for section in ("single", "double"):
        sec = doc.get(section) or {}
        cats = [str(c or "") for c in (sec.get("categories") or [""] * 6)][:6]
        while len(cats) < 6:
            cats.append("")
        clues = []
        for c in (sec.get("clues") or []):
            if not isinstance(c, dict):
                continue
            col = c.get("col")
            row = c.get("row")
            if not isinstance(col, int) or not isinstance(row, int):
                continue
            if not (0 <= col < 6 and 0 <= row < 5):
                continue
            clues.append({
                "col": col,
                "row": row,
                "text": str(c.get("text", "") or "").strip(),
                "answer": str(c.get("answer", "") or "").strip(),
                "dd": bool(c.get("dd", False)),
            })
        doc[section] = {"categories": cats, "clues": clues}
    final = doc.get("final") or {}
    doc["final"] = {
        "category": str(final.get("category", "") or "").strip(),
        "text": str(final.get("text", "") or "").strip(),
        "answer": str(final.get("answer", "") or "").strip(),
    }
    path = _path_for(gid)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)
    return doc


def delete_game(game_id: str) -> bool:
    path = _path_for(game_id)
    if os.path.exists(path):
        os.remove(path)
        return True
    return False


def game_exists(game_id: str) -> bool:
    try:
        return os.path.exists(_path_for(game_id))
    except CustomGameError:
        return False


# Called from retrieve.get_game when the ID is not a J-Archive candidate.
def load_as_game_data(game_id: str) -> GameData:
    doc = read_game(game_id)
    return doc_to_game(doc, validate_custom_id(game_id))
