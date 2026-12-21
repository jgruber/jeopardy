"""Game state machine for JParty-Web.

Ports the rules in jparty/game.py from the original PyQt desktop version:
  * 6x5 Jeopardy + 6x5 Double Jeopardy + Final Jeopardy
  * Daily Double wager with max(score, DD_WAGER_FLOOR)
  * Control-of-board goes to lowest-score player at the start of each round
  * A player who just answered incorrectly cannot buzz again on the same clue
  * Final Jeopardy: wagers, then clue, then judged in ascending score order
  * Host adjudicates via "correct" / "incorrect" (keyboard: Left / Right)
  * Space advances state
  * Sounds: theme, daily double, applause, stumped, final
"""

from __future__ import annotations

import asyncio
import random
import secrets
import time
from dataclasses import dataclass, field
from typing import Optional

from .constants import (
    BUZZER_DELAY,
    DD_WAGER_FLOOR,
    FINAL_TIME,
    MAX_PLAYERS,
    MIN_PLAYERS,
    QUESTION_TIME,
    REBUZZ_TIME,
)
from .retrieve import Board, FinalBoard, GameData, Question


# ---------------------------------------------------------------------------
# States (host + player views both follow this)
# ---------------------------------------------------------------------------

STATE_WELCOME = "welcome"            # waiting for players + game to load
STATE_BOARD = "board"                # board visible, host picks a clue
STATE_DD_WAGER = "dd_wager"          # daily double wager entry
STATE_CLUE = "clue"                  # clue shown, may or may not accept buzzes
STATE_ANSWERING = "answering"        # a player buzzed, awaiting adjudication
STATE_ROUND_INTRO = "round_intro"    # between rounds
STATE_FINAL_CATEGORY = "final_category"  # final category revealed, wagers open
STATE_FINAL_CLUE = "final_clue"      # final clue, players type answers
STATE_FINAL_JUDGE = "final_judge"    # host reveals and judges each player
STATE_END = "end"                    # winner shown


@dataclass
class Player:
    pid: str
    name: str
    token: str = field(default_factory=lambda: secrets.token_hex(16))
    score: int = 0
    wager: int = 0
    final_answer: str = ""
    final_judged: Optional[bool] = None  # True=correct, False=wrong, None=not yet
    connected: bool = True

    def to_dict(self, include_private: bool = False) -> dict:
        d = {
            "pid": self.pid,
            "name": self.name,
            "score": self.score,
            "connected": self.connected,
        }
        if include_private:
            d["wager"] = self.wager
            d["final_answer"] = self.final_answer
            d["final_judged"] = self.final_judged
        return d


@dataclass
class ActiveClue:
    col: int
    row: int
    question: Question
    round_index: int             # 0 single, 1 double
    accepting_buzzes: bool = False
    answering_pid: Optional[str] = None
    locked_out: set = field(default_factory=set)  # pids who missed this clue
    opened_at: float = 0.0
    buzzers_open_at: float = 0.0  # when the lockout clears
    time_remaining: float = QUESTION_TIME

    time_total: float = QUESTION_TIME

    def to_dict(self) -> dict:
        return {
            "col": self.col,
            "row": self.row,
            "question": {
                "text": self.question.text,
                "answer": self.question.answer,
                "category": self.question.category,
                "value": self.question.value,
                "dd": self.question.dd,
            },
            "round_index": self.round_index,
            "accepting_buzzes": self.accepting_buzzes,
            "answering_pid": self.answering_pid,
            "locked_out": sorted(self.locked_out),
            "time_remaining": self.time_remaining,
            "time_total": self.time_total,
        }


class Game:
    """One active Jeopardy match."""

    def __init__(self, broadcast_cb):
        self.data: Optional[GameData] = None
        self.players: dict[str, Player] = {}
        self.player_order: list[str] = []
        self.state: str = STATE_WELCOME
        self.round_index: int = 0           # 0 single, 1 double, 2 final
        self.active_clue: Optional[ActiveClue] = None
        self.controller_pid: Optional[str] = None  # who picks next clue
        self.final_judge_order: list[str] = []
        self.final_judge_index: int = 0
        self.message: str = ""
        self.sound: Optional[str] = None    # transient sound trigger
        self.winner_pids: list[str] = []
        # Host-togglable pause. When True, the clue timer stops ticking and
        # the buzzers stop accepting. The game stays on whatever state it
        # was in — nothing advances until unpaused.
        self.paused: bool = False

        self._lock = asyncio.Lock()
        self._broadcast = broadcast_cb
        self._clue_timer_task: Optional[asyncio.Task] = None
        self._final_timer_task: Optional[asyncio.Task] = None

    # ------------------------------------------------------------------
    # Player management
    # ------------------------------------------------------------------
    def add_player(self, name: str) -> Player:
        if len(self.players) >= MAX_PLAYERS:
            raise ValueError("Max players reached")
        name = (name or "").strip()[:20] or f"Player {len(self.players) + 1}"
        pid = secrets.token_urlsafe(8)
        p = Player(pid=pid, name=name)
        self.players[pid] = p
        self.player_order.append(pid)
        return p

    def remove_player(self, pid: str) -> None:
        if pid in self.players:
            self.players[pid].connected = False  # keep score for reconnect
            # If they were answering, cancel their turn
            if self.active_clue and self.active_clue.answering_pid == pid:
                self.active_clue.answering_pid = None

    def get_player(self, pid: str) -> Optional[Player]:
        return self.players.get(pid)

    def rename_player(self, pid: str, new_name: str) -> Optional[Player]:
        """Change a joined player's display name in place. Score, buzz
        history and reconnect token are preserved. Returns the player or
        None if pid is unknown."""
        p = self.players.get(pid)
        if p is None:
            return None
        name = (new_name or "").strip()[:20] or p.name
        p.name = name
        return p

    def connected_players(self) -> list[Player]:
        return [self.players[pid] for pid in self.player_order
                if self.players[pid].connected]

    # ------------------------------------------------------------------
    # Game loading
    # ------------------------------------------------------------------
    def load_game(self, data: GameData) -> None:
        self.data = data
        self.round_index = 0
        self.active_clue = None
        self.state = STATE_WELCOME
        self.message = f"Game loaded: {data.date or data.game_id}"

    def start_game(self) -> None:
        if not self.data or not self.data.valid():
            raise ValueError("No valid game loaded")
        if not self.connected_players():
            raise ValueError("No players connected")
        # Reset scores
        for p in self.players.values():
            p.score = 0
            p.wager = 0
            p.final_answer = ""
            p.final_judged = None
        # Reset completion on both boards
        for rnd in self.data.rounds[:2]:
            for q in rnd.questions:
                q.complete = False
        # Real Jeopardy places one Daily Double in Single Jeopardy and
        # two in Double Jeopardy; the specific cells change every taping.
        # Re-roll both rounds each time the game starts so a replayed
        # J-Archive game or a custom game isn't predictable.
        self._randomize_daily_doubles()
        self.round_index = 0
        self._pick_controller()
        self.state = STATE_BOARD
        self.sound = "board_fill"
        self.message = "Round 1 — Jeopardy!"

    def _randomize_daily_doubles(self) -> None:
        """Place 1 DD in Single Jeopardy and 2 DDs in Double Jeopardy, on
        random real-content cells, clearing any that were there before.

        Skips placeholder cells (empty text + empty answer) so a partial
        game or a J-Archive game with unrevealed clues doesn't land a DD
        on a blank square.
        """
        if not self.data:
            return
        for round_idx, count in ((0, 1), (1, 2)):
            if round_idx >= len(self.data.rounds):
                continue
            board = self.data.rounds[round_idx]
            for q in board.questions:
                q.dd = False
            eligible = [q for q in board.questions
                        if (q.text or q.answer) and not q.complete]
            if not eligible:
                continue
            for q in random.sample(eligible, min(count, len(eligible))):
                q.dd = True

    def end_game(self) -> None:
        """Host hit 'End game' mid-play. Compute winners from current
        scores and jump to the end screen. No-op from welcome/end."""
        if self.state in (STATE_WELCOME, STATE_END):
            return
        # Any running timer (clue or Final) would clobber state after
        # we flip to STATE_END, so cancel both.
        for task_attr in ("_clue_timer_task", "_final_timer_task"):
            t = getattr(self, task_attr, None)
            if t and not t.done():
                t.cancel()
            setattr(self, task_attr, None)
        self.active_clue = None
        self._compute_winners()
        self.state = STATE_END
        self.message = "Game ended by host."
        self.sound = "applause"

    def restart(self) -> None:
        self.state = STATE_WELCOME
        self.active_clue = None
        self.round_index = 0
        self.winner_pids = []
        for p in self.players.values():
            p.score = 0
            p.wager = 0
            p.final_answer = ""
            p.final_judged = None
        if self.data:
            for rnd in self.data.rounds[:2]:
                for q in rnd.questions:
                    q.complete = False
        self.message = "Game reset"

    # ------------------------------------------------------------------
    # Board logic
    # ------------------------------------------------------------------
    def _pick_controller(self) -> None:
        players = self.connected_players()
        if not players:
            self.controller_pid = None
            return
        # Lowest score; tie-break by earliest joiner
        players.sort(key=lambda p: (p.score, self.player_order.index(p.pid)))
        self.controller_pid = players[0].pid

    def current_board(self) -> Optional[Board]:
        if not self.data:
            return None
        if self.round_index < 2:
            return self.data.rounds[self.round_index]
        return None

    def final_board(self) -> Optional[FinalBoard]:
        if not self.data or len(self.data.rounds) < 3:
            return None
        return self.data.rounds[2]

    def round_complete(self) -> bool:
        board = self.current_board()
        if board is None:
            return False
        return all(q.complete for q in board.questions)

    # ------------------------------------------------------------------
    # Clue picking (host)
    # ------------------------------------------------------------------
    async def pick_clue(self, col: int, row: int) -> None:
        if self.state != STATE_BOARD:
            raise ValueError("Not in board state")
        board = self.current_board()
        if board is None:
            raise ValueError("No board")
        q = board.get(col, row)
        if q is None or q.complete:
            raise ValueError("Clue not available")
        self.active_clue = ActiveClue(
            col=col, row=row, question=q, round_index=self.round_index,
            time_remaining=QUESTION_TIME,
        )
        if q.dd:
            self.state = STATE_DD_WAGER
            self.sound = "dd"
            self.message = "Daily Double!"
        else:
            self.state = STATE_CLUE
            self.sound = None
            self.message = ""
            # Automatically arm the buzzer timer the moment the clue is
            # revealed — host no longer needs to press Space.
            await self.open_buzzers()

    # ------------------------------------------------------------------
    # Daily Double wager
    # ------------------------------------------------------------------
    def dd_wager_cap(self) -> int:
        p = self.controller_player()
        base = max(p.score, DD_WAGER_FLOOR) if p else DD_WAGER_FLOOR
        # True Daily Double caps also by round max — align with original JParty
        return max(base, DD_WAGER_FLOOR)

    def controller_player(self) -> Optional[Player]:
        if self.controller_pid is None:
            return None
        return self.players.get(self.controller_pid)

    async def submit_dd_wager(self, pid: str, wager: int) -> None:
        if self.state != STATE_DD_WAGER:
            raise ValueError("Not in DD wager state")
        if pid != self.controller_pid:
            raise ValueError("Only the controller wagers on a Daily Double")
        if self.active_clue is None:
            return
        cap = self.dd_wager_cap()
        wager = max(5, min(cap, int(wager)))
        self.players[pid].wager = wager
        self.state = STATE_CLUE
        self.message = f"Wager: ${wager}"

    # ------------------------------------------------------------------
    # Buzzer flow
    # ------------------------------------------------------------------
    async def open_buzzers(self) -> None:
        if self.state != STATE_CLUE or self.active_clue is None:
            return
        if self.active_clue.question.dd:
            # Daily doubles have no buzzing
            return
        now = time.monotonic()
        self.active_clue.opened_at = now
        self.active_clue.buzzers_open_at = now + BUZZER_DELAY
        self.active_clue.accepting_buzzes = True
        self.active_clue.time_remaining = QUESTION_TIME
        # Timer: when it runs out with no buzz, call stumped()
        if self._clue_timer_task and not self._clue_timer_task.done():
            self._clue_timer_task.cancel()
        self._clue_timer_task = asyncio.create_task(self._clue_timer())

    async def _clue_timer(self, initial_remaining: float = QUESTION_TIME) -> None:
        if self.active_clue is None:
            return
        try:
            # Only burn the pre-buzzer hold on the first arming; a resume
            # (after a wrong buzz) reopens buzzers immediately.
            if initial_remaining >= QUESTION_TIME - 1e-6:
                await asyncio.sleep(BUZZER_DELAY)
                await self._broadcast()
            remaining = initial_remaining
            if self.active_clue is not None:
                self.active_clue.time_remaining = remaining
                self.active_clue.time_total = initial_remaining
            while remaining > 0:
                if self.active_clue is None or not self.active_clue.accepting_buzzes:
                    return
                # Pause honours a short tick without decrementing time. This
                # keeps the broadcast loop alive so unpause is visible, but
                # leaves the clue timer frozen.
                if self.paused:
                    await asyncio.sleep(0.5)
                    continue
                tick = min(1.0, remaining)
                await asyncio.sleep(tick)
                remaining -= tick
                if self.active_clue is not None:
                    self.active_clue.time_remaining = max(0.0, remaining)
                await self._broadcast()
            # Stumped
            await self.stumped()
            await self._broadcast()
        except asyncio.CancelledError:
            return

    async def buzz(self, pid: str) -> None:
        if self.state != STATE_CLUE or self.active_clue is None:
            return
        if not self.active_clue.accepting_buzzes:
            return
        if self.paused:
            return
        if time.monotonic() < self.active_clue.buzzers_open_at:
            # early buzz — lock player out briefly, same as original
            self.active_clue.locked_out.add(pid)
            return
        if pid in self.active_clue.locked_out:
            return
        if pid not in self.players or not self.players[pid].connected:
            return
        # First to buzz
        self.active_clue.answering_pid = pid
        self.active_clue.accepting_buzzes = False
        self.state = STATE_ANSWERING
        self.message = f"{self.players[pid].name} buzzed in"
        if self._clue_timer_task and not self._clue_timer_task.done():
            self._clue_timer_task.cancel()

    async def judge(self, correct: bool) -> None:
        """Host hit left (correct) or right (incorrect)."""
        clue = self.active_clue
        if clue is None:
            return
        is_dd = clue.question.dd

        if is_dd:
            if self.state != STATE_CLUE:
                return
            p = self.controller_player()
            if p is None:
                return
            wager = p.wager
            if correct:
                p.score += wager
                self.sound = "rightanswer"
                self.message = f"{p.name}: correct (+${wager})"
            else:
                p.score -= wager
                self.sound = "incorrect"
                self.message = f"{p.name}: incorrect (-${wager})"
            clue.question.complete = True
            self.active_clue = None
            self._next_after_clue()
            return

        if self.state != STATE_ANSWERING or clue.answering_pid is None:
            return
        p = self.players[clue.answering_pid]
        value = clue.question.value
        if correct:
            p.score += value
            self.controller_pid = p.pid
            self.sound = "rightanswer"
            self.message = f"{p.name}: correct (+${value})"
            clue.question.complete = True
            self.active_clue = None
            self._next_after_clue()
        else:
            p.score -= value
            clue.locked_out.add(p.pid)
            clue.answering_pid = None
            self.sound = "incorrect"
            self.message = f"{p.name}: incorrect (-${value})"
            # Is there anyone left who could actually buzz in? Connected
            # players not already locked out on this clue. If nobody is
            # left (single-player game, or everyone else already missed),
            # don't waste a rebuzz window — go straight to stumped so the
            # answer is revealed and we auto-advance.
            eligible = [pl for pl in self.connected_players()
                        if pl.pid not in clue.locked_out]
            if not eligible:
                await self.stumped()
                return
            # Reopen buzzers for the other players on a fresh short window
            # (REBUZZ_TIME), not whatever was left on the clock.
            self.state = STATE_CLUE
            clue.accepting_buzzes = True
            clue.buzzers_open_at = time.monotonic()
            clue.time_total = REBUZZ_TIME
            clue.time_remaining = REBUZZ_TIME
            if self._clue_timer_task and not self._clue_timer_task.done():
                self._clue_timer_task.cancel()
            self._clue_timer_task = asyncio.create_task(
                self._clue_timer(initial_remaining=REBUZZ_TIME)
            )

    async def stumped(self) -> None:
        clue = self.active_clue
        if clue is None:
            return
        clue.accepting_buzzes = False
        self.sound = "stumped"
        self.message = "Time's up — no one got it"
        # Show the answer briefly then auto-advance.
        self.state = STATE_ANSWERING
        clue.answering_pid = None
        await self._broadcast()
        # Hold the answer on screen for a few seconds so everyone sees it.
        asyncio.create_task(self._auto_advance_after_stumped(clue.question))

    async def _auto_advance_after_stumped(self, q: Question) -> None:
        try:
            await asyncio.sleep(4.0)
            # Only dismiss if we're still looking at this stumped clue
            if self.state == STATE_ANSWERING and self.active_clue is not None \
                    and self.active_clue.question is q and self.active_clue.answering_pid is None:
                self.active_clue.question.complete = True
                self.active_clue = None
                self._next_after_clue()
                await self._broadcast()
        except asyncio.CancelledError:
            return

    def _next_after_clue(self) -> None:
        if self.round_complete():
            if self.round_index == 0:
                self.round_index = 1
                self._pick_controller()
                self.state = STATE_ROUND_INTRO
                self.message = "Double Jeopardy!"
            elif self.round_index == 1:
                self.round_index = 2
                self.state = STATE_ROUND_INTRO
                self.message = "Final Jeopardy!"
        else:
            self.state = STATE_BOARD

    async def advance(self) -> None:
        """Host hit Space — move the game forward from the current state."""
        if self.state == STATE_CLUE and self.active_clue and not self.active_clue.question.dd:
            # Open buzzers
            await self.open_buzzers()
            return
        if self.state == STATE_ANSWERING and self.active_clue:
            # Dismiss the clue (after stumped or after a judged answer that
            # left us in ANSWERING)
            self.active_clue.question.complete = True
            self.active_clue = None
            self._next_after_clue()
            return
        if self.state == STATE_ROUND_INTRO:
            if self.round_index < 2:
                self.state = STATE_BOARD
                # Fresh round, fresh board — play the board-fill whoosh.
                self.sound = "board_fill"
            else:
                self.state = STATE_FINAL_CATEGORY
                # Open wagers on all players
                for p in self.players.values():
                    p.wager = 0
                    p.final_answer = ""
                    p.final_judged = None
                self.message = "Final Jeopardy: enter your wagers"
            return
        if self.state == STATE_FINAL_CATEGORY:
            # Check all connected players have wagered
            missing = [p.name for p in self.connected_players() if p.wager <= 0]
            if missing:
                self.message = "Waiting on wagers: " + ", ".join(missing)
                return
            self.state = STATE_FINAL_CLUE
            self.message = "Final Jeopardy clue!"
            # Thinking music plays for the whole 30-second answer window.
            self.sound = "final_thinking"
            if self._final_timer_task and not self._final_timer_task.done():
                self._final_timer_task.cancel()
            self._final_timer_task = asyncio.create_task(self._final_timer())
            return
        if self.state == STATE_FINAL_CLUE:
            # Lock answers and go to judging
            await self._finish_final_answers()
            return
        if self.state == STATE_FINAL_JUDGE:
            # Advance to the next player (reveal their answer, then wait for judge)
            # The actual judge happens via /correct /incorrect, but Space here
            # reveals the next player's answer.
            self.final_judge_index += 1
            if self.final_judge_index >= len(self.final_judge_order):
                self._compute_winners()
                self.state = STATE_END
                self.message = "Game over!"
                self.sound = "applause"
            return
        if self.state == STATE_END:
            # Space from end -> welcome (host can reload or restart)
            self.restart()
            return

    async def _final_timer(self) -> None:
        try:
            await asyncio.sleep(FINAL_TIME)
            if self.state == STATE_FINAL_CLUE:
                await self._finish_final_answers()
        except asyncio.CancelledError:
            return

    async def _finish_final_answers(self) -> None:
        self.state = STATE_FINAL_JUDGE
        # Judge order: ascending score (lowest reveals first)
        players = self.connected_players()
        players.sort(key=lambda p: (p.score, self.player_order.index(p.pid)))
        self.final_judge_order = [p.pid for p in players]
        self.final_judge_index = 0
        self.sound = None
        self.message = "Reveal answers"

    def current_final_judgee(self) -> Optional[Player]:
        if self.state != STATE_FINAL_JUDGE:
            return None
        if self.final_judge_index >= len(self.final_judge_order):
            return None
        return self.players.get(self.final_judge_order[self.final_judge_index])

    async def judge_final(self, correct: bool) -> None:
        if self.state != STATE_FINAL_JUDGE:
            return
        p = self.current_final_judgee()
        if p is None:
            return
        if p.final_judged is not None:
            return  # already judged
        p.final_judged = correct
        if correct:
            p.score += p.wager
            self.sound = "rightanswer"
        else:
            p.score -= p.wager
            self.sound = "incorrect"

    def _compute_winners(self) -> None:
        players = self.connected_players()
        if not players:
            self.winner_pids = []
            return
        top = max(p.score for p in players)
        self.winner_pids = [p.pid for p in players if p.score == top]

    # ------------------------------------------------------------------
    # Wagers / final answers from players
    # ------------------------------------------------------------------
    async def submit_final_wager(self, pid: str, wager: int) -> None:
        if self.state != STATE_FINAL_CATEGORY:
            raise ValueError("Wagers not open")
        p = self.players.get(pid)
        if p is None:
            return
        wager = max(0, min(max(p.score, 0), int(wager)))
        p.wager = wager

    async def submit_final_answer(self, pid: str, answer: str) -> None:
        if self.state != STATE_FINAL_CLUE:
            raise ValueError("Answers not open")
        p = self.players.get(pid)
        if p is None:
            return
        p.final_answer = (answer or "")[:200]

    def adjust_score(self, pid: str, delta: int) -> None:
        p = self.players.get(pid)
        if p is None:
            return
        p.score += int(delta)

    # ------------------------------------------------------------------
    # Snapshot for websocket clients
    # ------------------------------------------------------------------
    def host_snapshot(self) -> dict:
        board = self.current_board()
        final = self.final_board()
        snap = {
            "role": "host",
            "state": self.state,
            "round_index": self.round_index,
            "message": self.message,
            "sound": self.sound,
            "paused": self.paused,
            "players": [self.players[pid].to_dict(include_private=True)
                        for pid in self.player_order],
            "controller_pid": self.controller_pid,
            "board": board.to_dict() if board else None,
            "final": final.to_dict() if final else None,
            "active_clue": self.active_clue.to_dict() if self.active_clue else None,
            "data": {
                "date": self.data.date if self.data else "",
                "comments": self.data.comments if self.data else "",
                "game_id": self.data.game_id if self.data else "",
                "source": self.data.source if self.data else "",
            } if self.data else None,
            "winner_pids": self.winner_pids,
            "dd_wager_cap": self.dd_wager_cap() if self.state == STATE_DD_WAGER else 0,
            "final_judge_pid": (self.current_final_judgee().pid
                                if self.current_final_judgee() else None),
        }
        # Consume one-shot sound so we don't replay on reconnect
        self.sound = None
        return snap

    def player_snapshot(self, pid: str) -> dict:
        p = self.players.get(pid)
        if not p:
            return {"role": "player", "state": "unknown"}
        is_controller = (self.controller_pid == pid)
        is_answering = bool(self.active_clue and self.active_clue.answering_pid == pid)
        locked = bool(self.active_clue and pid in self.active_clue.locked_out)
        can_buzz = (
            self.state == STATE_CLUE
            and self.active_clue is not None
            and not self.active_clue.question.dd
            and self.active_clue.accepting_buzzes
            and not locked
        )
        final_judge_pid = (self.current_final_judgee().pid
                           if self.current_final_judgee() else None)
        return {
            "role": "player",
            "pid": pid,
            "name": p.name,
            "score": p.score,
            "wager": p.wager,
            "final_answer": p.final_answer,
            "state": self.state,
            "round_index": self.round_index,
            "is_controller": is_controller,
            "is_answering": is_answering,
            "locked_out": locked,
            "can_buzz": can_buzz,
            "controller_pid": self.controller_pid,
            "dd_wager_cap": self.dd_wager_cap() if (self.state == STATE_DD_WAGER and is_controller) else 0,
            "players": [self.players[pp].to_dict() for pp in self.player_order],
            "final_judge_pid": final_judge_pid,
            "paused": self.paused,
            "message": self.message,
            "active_category": (self.active_clue.question.category
                                if self.active_clue else None),
            "active_value": (self.active_clue.question.value
                             if self.active_clue else None),
            "final_category": (self.final_board().category
                               if self.final_board() and self.state in (
                                   STATE_FINAL_CATEGORY, STATE_FINAL_CLUE,
                                   STATE_FINAL_JUDGE, STATE_END) else None),
            "winner_pids": self.winner_pids,
        }
