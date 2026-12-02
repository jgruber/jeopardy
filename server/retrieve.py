"""Load Jeopardy games from external sources.

Supports:
  * J-Archive numeric game IDs (shortest path)
  * Internet Archive Wayback Machine fallback for pulled/down pages
  * Google Sheets templates (6 categories x 5 clues, following the JParty layout)
  * Random J-Archive game pick from the homepage

Port of jparty/retrieve.py from https://github.com/stuartthomas25/JParty
"""

from __future__ import annotations

import csv
import html
import io
import json
import random
import re
from dataclasses import dataclass, field
from typing import Optional

import requests
from bs4 import BeautifulSoup

from .constants import MONIES

HTTP_TIMEOUT = 6
USER_AGENT = (
    "Mozilla/5.0 (compatible; JParty-Web/1.0; +https://github.com/stuartthomas25/JParty)"
)


class RetrievalException(Exception):
    """Raised when a game cannot be fetched from the network."""


class IncompleteException(Exception):
    """Raised when a game is reachable but missing clues/answers."""


@dataclass
class Question:
    index: tuple           # (col, row) zero-based
    text: str
    answer: str
    category: str
    value: int
    dd: bool = False
    complete: bool = False

    def to_dict(self) -> dict:
        return {
            "index": list(self.index),
            "text": self.text,
            "answer": self.answer,
            "category": self.category,
            "value": self.value,
            "dd": self.dd,
            "complete": self.complete,
        }


@dataclass
class Board:
    categories: list        # 6 strings
    questions: list         # list[Question]
    dj: bool = False        # True for Double Jeopardy
    size: tuple = (6, 5)

    def complete(self) -> bool:
        return len(self.questions) == self.size[0] * self.size[1] and all(
            q.complete for q in self.questions
        )

    def get(self, col: int, row: int) -> Optional[Question]:
        for q in self.questions:
            if q.index == (col, row):
                return q
        return None

    def to_dict(self) -> dict:
        return {
            "categories": self.categories,
            "questions": [q.to_dict() for q in self.questions],
            "dj": self.dj,
            "size": list(self.size),
        }


@dataclass
class FinalBoard:
    category: str
    question: Question

    def to_dict(self) -> dict:
        return {
            "category": self.category,
            "question": self.question.to_dict(),
        }


@dataclass
class GameData:
    rounds: list = field(default_factory=list)   # [Board, Board, FinalBoard]
    date: str = ""
    comments: str = ""
    game_id: str = ""
    source: str = ""
    unrevealed: int = 0   # count of clues that didn't air on the original show

    def valid(self) -> bool:
        if len(self.rounds) != 3:
            return False
        b1, b2, final = self.rounds
        if not isinstance(b1, Board) or not isinstance(b2, Board):
            return False
        if not isinstance(final, FinalBoard):
            return False
        # Must have at least one board of questions
        return len(b1.questions) > 0 and len(b2.questions) > 0

    def to_dict(self) -> dict:
        return {
            "date": self.date,
            "comments": self.comments,
            "game_id": self.game_id,
            "source": self.source,
            "unrevealed": self.unrevealed,
            "single": self.rounds[0].to_dict() if len(self.rounds) > 0 else None,
            "double": self.rounds[1].to_dict() if len(self.rounds) > 1 else None,
            "final": self.rounds[2].to_dict() if len(self.rounds) > 2 else None,
        }


# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------

def get_game(game_id: str) -> GameData:
    """Return a GameData for either a J-Archive numeric ID or a Google Sheet ID."""
    game_id = game_id.strip()
    if not game_id:
        raise RetrievalException("Empty game ID")

    # Google Sheet file IDs are long alphanumerics. J-Archive IDs are numeric.
    if game_id.isdigit() and len(game_id) < 7:
        try:
            return get_jarchive_game(game_id)
        except RetrievalException:
            return get_wayback_game(game_id)
    else:
        return get_gsheet_game(game_id)


# ---------------------------------------------------------------------------
# J-Archive
# ---------------------------------------------------------------------------

_ANSWER_RE = re.compile(r'correct_response&quot;&gt;(.*?)&lt;/em', re.DOTALL)
_ANSWER_RE_PLAIN = re.compile(r'correct_response">(.*?)</em', re.DOTALL)


def _find_answer(blob: str) -> str:
    m = _ANSWER_RE.search(blob)
    if m:
        return html.unescape(m.group(1)).strip()
    m = _ANSWER_RE_PLAIN.search(blob)
    if m:
        return html.unescape(m.group(1)).strip()
    # last-ditch: look for <em class="correct_response">
    m = re.search(r'<em[^>]*class="correct_response"[^>]*>(.*?)</em>', blob, re.DOTALL)
    if m:
        return html.unescape(m.group(1)).strip()
    return ""


def get_jarchive_game(game_id: str) -> GameData:
    url = f"http://www.j-archive.com/showgame.php?game_id={game_id}"
    return _parse_jarchive(url, game_id=game_id, source="j-archive")


def get_wayback_game(game_id: str) -> GameData:
    cdx_url = (
        "http://web.archive.org/cdx/search/cdx?url=j-archive.com/showgame.php"
        f"?game_id={game_id}&collapse=digest&limit=-2&fastLatest=true&output=json"
    )
    try:
        r = requests.get(cdx_url, timeout=HTTP_TIMEOUT,
                         headers={"User-Agent": USER_AGENT})
    except requests.RequestException as e:
        raise RetrievalException(f"Wayback CDX failed: {e}")
    if r.status_code != 200:
        raise RetrievalException(f"Wayback CDX returned HTTP {r.status_code}")
    try:
        data = r.json()
    except ValueError:
        raise RetrievalException("Wayback CDX returned non-JSON")
    if len(data) < 2:
        raise RetrievalException(f"No Wayback snapshot for game {game_id}")
    snap = data[-1]  # latest snapshot
    timestamp, original = snap[1], snap[2]
    archived_url = f"http://web.archive.org/web/{timestamp}/{original}"
    return _parse_jarchive(archived_url, game_id=game_id, source="j-archive (wayback)")


def _parse_jarchive(url: str, game_id: str, source: str) -> GameData:
    try:
        r = requests.get(url, timeout=HTTP_TIMEOUT,
                         headers={"User-Agent": USER_AGENT})
    except requests.RequestException as e:
        raise RetrievalException(f"J-Archive fetch failed: {e}")
    if r.status_code != 200:
        raise RetrievalException(f"J-Archive returned HTTP {r.status_code}")

    soup = BeautifulSoup(r.text, "html.parser")

    title_el = soup.select_one("#game_title h1")
    date = ""
    if title_el:
        m = re.search(r"(\w+,\s+\w+\s+\d+,\s+\d{4})", title_el.text)
        date = m.group(1) if m else title_el.text.strip()
    comments_el = soup.select_one("#game_comments")
    comments = comments_el.text.strip() if comments_el else ""

    rounds_divs = soup.select(".round")
    if len(rounds_divs) < 1:
        raise RetrievalException("No rounds found on page")

    boards: list = []
    unrevealed_total = 0
    for round_idx, round_div in enumerate(rounds_divs[:2]):
        cats = [c.text.strip() for c in round_div.select(".category .category_name")]
        if not cats:
            cats = [c.text.strip() for c in round_div.select(".category_name")]
        got: dict[tuple, Question] = {}
        for clue in round_div.select(".clue"):
            # clue_text's id encodes position: clue_J_<col>_<row>, clue_DJ_<col>_<row>
            clue_text_el = clue.select_one(".clue_text")
            if clue_text_el is None:
                continue
            cid = clue_text_el.get("id", "")
            m = re.search(r"_(\d+)_(\d+)$", cid)
            if not m:
                continue
            col = int(m.group(1)) - 1
            row = int(m.group(2)) - 1
            text = clue_text_el.get_text(" ", strip=True)
            dd = bool(clue.select_one(".clue_value_daily_double"))
            value = MONIES[round_idx][row]
            # Answer is in a second clue_text with id ..._r, or inside onmouseover attribute
            answer = ""
            resp_el = clue.find("em", class_="correct_response")
            if resp_el:
                answer = resp_el.get_text(" ", strip=True)
            else:
                # onmouseover inline HTML
                div = clue.select_one("div[onmouseover]")
                if div:
                    answer = _find_answer(div.get("onmouseover", ""))
            if not answer:
                # maybe in response block
                for em in clue.find_all("em"):
                    if em.get("class") and "correct_response" in em.get("class"):
                        answer = em.get_text(" ", strip=True)
                        break
            category = cats[col] if 0 <= col < len(cats) else ""
            got[(col, row)] = Question(
                index=(col, row), text=text, answer=answer,
                category=category, value=value, dd=dd,
            )
        # Fill in placeholders for any clues the broadcast never aired, marked
        # complete so the board picker renders them as crossed-out (not
        # pickable) instead of blank/clickable cells.
        questions = []
        for row in range(5):
            for col in range(6):
                if (col, row) in got:
                    questions.append(got[(col, row)])
                else:
                    unrevealed_total += 1
                    cat = cats[col] if col < len(cats) else ""
                    questions.append(Question(
                        index=(col, row),
                        text="(This clue didn't air on the original broadcast.)",
                        answer="(unrevealed)",
                        category=cat,
                        value=MONIES[round_idx][row],
                        dd=False,
                        complete=True,
                    ))
        boards.append(Board(categories=cats, questions=questions, dj=(round_idx == 1)))

    while len(boards) < 2:
        # Fill with empty boards if the game page is partial
        boards.append(Board(categories=["" for _ in range(6)], questions=[], dj=(len(boards) == 1)))

    # Final Jeopardy
    final_div = soup.select_one(".final_round")
    final_board: FinalBoard
    if final_div is None:
        raise IncompleteException("No final round found")
    f_cat_el = final_div.select_one(".category_name") or final_div.select_one(".category")
    f_cat = f_cat_el.get_text(" ", strip=True) if f_cat_el else ""
    f_clue_el = final_div.select_one(".clue_text")
    f_text = f_clue_el.get_text(" ", strip=True) if f_clue_el else ""
    # final answer
    f_answer = ""
    resp_em = final_div.find("em", class_="correct_response")
    if resp_em:
        f_answer = resp_em.get_text(" ", strip=True)
    else:
        div = final_div.select_one("div[onmouseover]")
        if div:
            f_answer = _find_answer(div.get("onmouseover", ""))
    final_q = Question(index=(0, 0), text=f_text, answer=f_answer,
                       category=f_cat, value=0, dd=False)
    final_board = FinalBoard(category=f_cat, question=final_q)

    return GameData(
        rounds=[boards[0], boards[1], final_board],
        date=date,
        comments=comments,
        game_id=game_id,
        source=source,
        unrevealed=unrevealed_total,
    )


# Conservative floor for J-Archive game IDs. The catalog starts at 1 but the
# earliest Season 1 shows rarely have usable clue/answer HTML, so prefer a
# later start when picking at random.
_RANDOM_MIN_ID = 1500
_RANDOM_MAX_FALLBACK = 9500   # updated opportunistically from the homepage
_cached_max_id: Optional[int] = None


def _discover_max_game_id() -> Optional[int]:
    """Scrape the J-Archive homepage for the highest game_id link seen."""
    global _cached_max_id
    if _cached_max_id is not None:
        return _cached_max_id
    try:
        r = requests.get("http://www.j-archive.com/", timeout=HTTP_TIMEOUT,
                         headers={"User-Agent": USER_AGENT})
    except requests.RequestException:
        return None
    if r.status_code != 200:
        return None
    soup = BeautifulSoup(r.text, "html.parser")
    best = 0
    for a in soup.select("a[href*='showgame.php?game_id=']"):
        m = re.search(r"game_id=(\d+)", a.get("href", ""))
        if m:
            best = max(best, int(m.group(1)))
    if best:
        _cached_max_id = best
    return _cached_max_id


def get_random_game() -> GameData:
    """Pick an actually-random J-Archive game.

    The original "random" link on the homepage always points at the most
    recent game, so sample uniformly across the catalog instead. Retry on
    missing or incomplete snapshots so a single skipped ID doesn't kill it.
    """
    max_id = _discover_max_game_id() or _RANDOM_MAX_FALLBACK
    attempts = 10
    tried = set()
    last_err: Optional[Exception] = None
    while len(tried) < attempts:
        gid = random.randint(_RANDOM_MIN_ID, max_id)
        if gid in tried:
            continue
        tried.add(gid)
        try:
            data = get_game(str(gid))
        except (RetrievalException, IncompleteException) as e:
            last_err = e
            continue
        # Skip games where more than a handful of clues never aired.
        if data.unrevealed > 4:
            last_err = RetrievalException(
                f"game {gid} has {data.unrevealed} unrevealed clues"
            )
            continue
        return data
    raise RetrievalException(
        f"Random J-Archive pick failed after {len(tried)} tries: {last_err}"
    )


# ---------------------------------------------------------------------------
# Google Sheets
# ---------------------------------------------------------------------------

def get_gsheet_game(file_id: str) -> GameData:
    """Load from a Google Sheet (public read access required).

    Expected layout (1-indexed rows, matches the JParty template):
      Row  1: Single round categories in cols B..G, DD cell in col H
      Rows 2..6: Single round clue text per row (cols B..G), col A = value
      Rows 8..12: Single round answers per row (cols B..G)
      Row 14: Double Jeopardy categories in cols B..G, DD cells in col H
      Rows 15..19: Double Jeopardy clue text per row (cols B..G), col A = value
      Rows 21..25: Double Jeopardy answers per row (cols B..G)
      Final row: category, clue, answer, date, comments in the final sheet row

    DD cells are addresses like "C3" that mark which cell is a daily double.
    """
    url = f"https://docs.google.com/spreadsheet/ccc?key={file_id}&output=csv"
    try:
        r = requests.get(url, timeout=HTTP_TIMEOUT,
                         headers={"User-Agent": USER_AGENT})
    except requests.RequestException as e:
        raise RetrievalException(f"Google Sheet fetch failed: {e}")
    if r.status_code != 200:
        raise RetrievalException(f"Google Sheet HTTP {r.status_code}")

    rows = list(csv.reader(io.StringIO(r.text)))
    return _rows_to_game(rows, game_id=file_id)


def _cell(rows: list, row_1: int, col_letter: str) -> str:
    """1-indexed row number and spreadsheet column letter -> string value (or '')."""
    col = ord(col_letter.upper()) - ord("A")
    if row_1 - 1 >= len(rows):
        return ""
    row = rows[row_1 - 1]
    if col >= len(row):
        return ""
    return row[col].strip()


def _parse_dd_cells(s: str) -> set:
    """Parse DD cell markers like 'C3,E5' into a set of (col, row) zero-based,
    where col is the spreadsheet col (B=0 -> first category) and row is 0..4."""
    out = set()
    if not s:
        return out
    for token in re.split(r"[,\s;]+", s):
        token = token.strip().upper()
        m = re.match(r"([A-Z])(\d+)$", token)
        if not m:
            continue
        col_letter, row_num = m.group(1), int(m.group(2))
        # B..G -> category index 0..5
        cat_col = ord(col_letter) - ord("B")
        # Clue rows are 2..6 for round 1, 15..19 for round 2
        if 2 <= row_num <= 6:
            out.add((cat_col, row_num - 2))
        elif 15 <= row_num <= 19:
            out.add((cat_col, row_num - 15))
    return out


def _rows_to_game(rows: list, game_id: str) -> GameData:
    boards = []
    for round_idx, (cat_row, clue_start, ans_start) in enumerate([
        (1, 2, 8),
        (14, 15, 21),
    ]):
        cats = [_cell(rows, cat_row, c) for c in "BCDEFG"]
        dd_marker = _cell(rows, cat_row, "H")
        dds = _parse_dd_cells(dd_marker)
        questions = []
        for row in range(5):
            for col in range(6):
                col_letter = chr(ord("B") + col)
                text = _cell(rows, clue_start + row, col_letter)
                answer = _cell(rows, ans_start + row, col_letter)
                if not text and not answer:
                    continue
                value = MONIES[round_idx][row]
                dd = (col, row) in dds
                questions.append(Question(
                    index=(col, row),
                    text=text,
                    answer=answer,
                    category=cats[col] if col < len(cats) else "",
                    value=value,
                    dd=dd,
                ))
        boards.append(Board(categories=cats, questions=questions, dj=(round_idx == 1)))

    # Final: look for a trailing row that mentions final-like layout.
    # Convention in the JParty template: last row holds (cat, clue, answer, date, comments).
    final_cat = ""
    final_text = ""
    final_answer = ""
    date = ""
    comments = ""
    for row in reversed(rows):
        vals = [c.strip() for c in row]
        nonblank = [v for v in vals if v]
        if len(nonblank) >= 3:
            final_cat = vals[0] if len(vals) > 0 else ""
            final_text = vals[1] if len(vals) > 1 else ""
            final_answer = vals[2] if len(vals) > 2 else ""
            date = vals[3] if len(vals) > 3 else ""
            comments = vals[4] if len(vals) > 4 else ""
            break

    final_q = Question(index=(0, 0), text=final_text, answer=final_answer,
                       category=final_cat, value=0, dd=False)
    final_board = FinalBoard(category=final_cat, question=final_q)

    return GameData(
        rounds=[boards[0], boards[1], final_board],
        date=date,
        comments=comments,
        game_id=game_id,
        source="google-sheet",
    )
