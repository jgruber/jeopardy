// Host control panel.
// The board page (/) is read-only; this page (/host) is what the human
// running the game uses: load a game, pick clues, see answers, judge
// right/wrong, adjust scores.
//
// Protocol: Socket.IO + room-client. The passphrase lives in
// localStorage (room-client's locked-screen overlay captures it if the
// server returns passphrase_required). Every host action is an
// `host:*` Socket.IO event; state updates arrive via `state`.

(function () {
  const $ = (id) => document.getElementById(id);

  // room-client bootstrap. absorbPassphraseFromUrl() runs here and
  // stores any ?pass= it finds in localStorage before we open the
  // socket, so the join below already has the right passphrase.
  const JP = RoomClient.create({
    globalName:    'JP',
    storagePrefix: 'jp:pass:',
    defaultRoom:   'STUDIOB',
    accent:        '#fcbf49',
  });
  const ROOM = JP.room;

  let state = null;
  const sock = io();
  JP.socket = sock;

  function openSocketAndJoin() {
    sock.emit("join", {
      code: ROOM,
      role: "host",
      passphrase: JP.getPassphrase(),
    }, (reply) => {
      if (reply && reply.ok === false) {
        if (reply.error === "passphrase_required") {
          JP.setPassphrase("");
          JP.showLockedScreen("Wrong passphrase. Try again.");
        } else if (reply.error === "room_not_found") {
          modalAlert('Room "' + ROOM + '" does not exist. Create it from the home page.', { title: 'Room missing' })
            .then(() => window.location.replace("/"));
        } else {
          $("message_bar").textContent = "⚠ join refused: " + reply.error;
        }
      } else {
        // Join accepted — hide any prior gate.
        const gate = $("pass_gate");
        if (gate) gate.classList.add("gone");
      }
    });
  }

  sock.on("connect", openSocketAndJoin);

  sock.on("state", (msg) => {
    if (!msg || !msg.snapshot) return;
    state = msg.snapshot;
    render();
  });

  sock.on("error", (msg) => {
    $("message_bar").textContent = "⚠ " + (msg && msg.message ? msg.message : "error");
  });

  sock.on("room_deleted", async () => {
    await modalAlert('Room "' + ROOM + '" was deleted.', { title: 'Room deleted' });
    window.location.replace("/");
  });

  function send(event, data) { sock.emit(event, data || {}); }

  // Game loading
  $("load_btn").addEventListener("click", () => send("host:load_game", { game_id: $("game_id").value }));
  $("random_btn").addEventListener("click", () => send("host:load_game", { random: true }));
  $("load_custom_btn").addEventListener("click", () => {
    const id = $("custom_game_select").value;
    if (!id) return;
    send("host:load_game", { game_id: id });
  });
  $("custom_game_select").addEventListener("change", () => {
    $("load_custom_btn").disabled = !$("custom_game_select").value;
  });

  async function refreshCustomGames() {
    try {
      const r = await fetch("/api/games");
      if (!r.ok) return;
      const j = await r.json();
      const sel = $("custom_game_select");
      const current = sel.value;
      sel.innerHTML = '<option value="">— choose —</option>';
      (j.games || []).sort((a,b) => (a.name || a.id).localeCompare(b.name || b.id))
        .forEach(g => {
          const complete = g.single_filled === 30 && g.double_filled === 30 && g.has_final;
          const opt = document.createElement("option");
          opt.value = g.id;
          const name = g.name || g.id;
          const suffix = complete
            ? ""
            : ` — draft (${g.single_filled}/30 · ${g.double_filled}/30${g.has_final ? " · Final" : ""})`;
          opt.textContent = `${name} [${g.id}]${suffix}`;
          if (!complete) opt.disabled = true;
          sel.appendChild(opt);
        });
      if (current && [...sel.options].some(o => o.value === current)) {
        sel.value = current;
      }
      $("load_custom_btn").disabled = !sel.value;
    } catch { /* non-fatal */ }
  }
  refreshCustomGames();

  function renderGameMeta(d) {
    const box = $("game_meta");
    box.classList.remove("hidden");
    const unrev = d.unrevealed
      ? `<div>⚠ ${d.unrevealed} clue${d.unrevealed === 1 ? "" : "s"} didn't air on the original show — crossed out on the board.</div>`
      : "";
    box.innerHTML = `
      <div><strong>Date:</strong> ${esc(d.date) || "—"}</div>
      <div><strong>Source:</strong> ${esc(d.source)}</div>
      <div><strong>Game ID:</strong> ${esc(d.game_id)}</div>
      ${d.comments ? `<div><em>${esc(d.comments)}</em></div>` : ""}
      ${unrev}`;
  }

  $("start_btn").addEventListener("click", () => send("host:start_game"));

  // Styled confirmation modal shared by End game + Restart.
  // Returns a promise that resolves to true (ok) or false (cancel).
  function confirmModal({ title, body, okLabel = "Confirm", danger = true }) {
    return new Promise(resolve => {
      $("confirm_title").textContent = title;
      $("confirm_body").textContent = body;
      const ok = $("confirm_ok");
      ok.textContent = okLabel;
      ok.classList.toggle("danger", !!danger);
      ok.classList.toggle("primary", !danger);
      const modal = $("confirm_modal");
      modal.classList.remove("hidden");
      setTimeout(() => ok.focus(), 0);
      const cleanup = (val) => {
        modal.classList.add("hidden");
        ok.removeEventListener("click", onOk);
        $("confirm_cancel").removeEventListener("click", onCancel);
        window.removeEventListener("keydown", onKey);
        modal.removeEventListener("click", onBackdrop);
        resolve(val);
      };
      const onOk = () => cleanup(true);
      const onCancel = () => cleanup(false);
      const onKey = (e) => {
        if (e.key === "Escape") cleanup(false);
        else if (e.key === "Enter") cleanup(true);
      };
      const onBackdrop = (e) => { if (e.target === modal) cleanup(false); };
      ok.addEventListener("click", onOk);
      $("confirm_cancel").addEventListener("click", onCancel);
      window.addEventListener("keydown", onKey);
      modal.addEventListener("click", onBackdrop);
    });
  }

  // Pause toggle: no modal — a Pause button people hit by mistake just
  // un-pauses on the next click. No state is lost.
  const $pauseBtnEl = $("pause_btn");
  if ($pauseBtnEl) $pauseBtnEl.addEventListener("click", () => send("host:toggle_pause"));

  $("restart_btn").addEventListener("click", async () => {
    const ok = await confirmModal({
      title: "Restart the whole game?",
      body: "Scores reset to 0 and the board resets to full. The loaded game stays loaded, so Start will reroll Daily Doubles and begin again.",
      okLabel: "Restart",
    });
    if (ok) send("host:restart");
  });
  $("end_btn").addEventListener("click", async () => {
    const ok = await confirmModal({
      title: "End the game now?",
      body: "Current scores freeze, the winner is computed from the leaderboard, and everyone jumps to the end screen. Use Restart afterwards to play again.",
      okLabel: "End game",
    });
    if (ok) send("host:end_game");
  });

  // Keyboard shortcuts
  window.addEventListener("keydown", (e) => {
    if (!state) return;
    if (document.activeElement &&
        ["INPUT","TEXTAREA"].includes(document.activeElement.tagName)) return;
    if (e.code === "Space") { e.preventDefault(); send("host:advance"); }
    else if (e.code === "ArrowLeft") { e.preventDefault(); send("host:correct"); }
    else if (e.code === "ArrowRight") { e.preventDefault(); send("host:incorrect"); }
  });

  // LAN fast-buzz segmented control
  const LAN_MODE_KEY = `jp:lanMode:${ROOM}`;
  const LAN_MODE_HINTS = {
    off:     'Everyone buzzes over Socket.IO. No WebRTC.',
    prefer:  'Phones try WebRTC to the main screen; fall back to server if it fails.',
    require: 'Only LAN-routed buzzes count. WAN phones are blocked.',
  };
  const lanButtons = document.querySelectorAll('.lan-mode-card .seg');
  function renderLanMode(mode) {
    lanButtons.forEach((btn) => {
      const is = btn.dataset.mode === mode;
      btn.classList.toggle('active', is);
      btn.setAttribute('aria-checked', is ? 'true' : 'false');
    });
    const hint = $('lan_mode_hint');
    if (hint) hint.textContent = LAN_MODE_HINTS[mode] || '';
  }
  lanButtons.forEach((btn) => {
    btn.addEventListener('click', () => {
      const mode = btn.dataset.mode;
      try { localStorage.setItem(LAN_MODE_KEY, mode); } catch (_) {}
      sock.emit('host:set_lan_peer_mode', { mode });
    });
  });
  sock.on('connect', () => {
    // Re-assert any saved preference once on (re)connect so this host's
    // choice sticks across refreshes even before the server emits state.
    try {
      const saved = localStorage.getItem(LAN_MODE_KEY);
      if (saved) sock.emit('host:set_lan_peer_mode', { mode: saved });
    } catch (_) {}
  });

  function render() {
    renderLanMode(state.lan_peer_mode || 'prefer');
    // Keep game_meta populated on reconnect.
    if (state.data && state.data.game_id) renderGameMeta(state.data);

    // Round chip + message (message_bar is also used for transient errors)
    const chip = $("round_chip");
    if (state.state === "welcome") chip.textContent = "Setup";
    else chip.textContent = ["Jeopardy!","Double Jeopardy!","Final Jeopardy!"][state.round_index] || "—";
    if (!$("message_bar").textContent.startsWith("⚠"))
      $("message_bar").textContent = state.message || "";

    if (state.sound) playSound(state.sound);
    if (state.state !== "final_clue") stopSound("final_thinking");

    const isWelcome = state.state === "welcome";
    const isEnd = state.state === "end";
    $("setup_panel").classList.toggle("hidden", !isWelcome);
    $("restart_btn").hidden = isWelcome;
    // End game is only meaningful MID-play — hidden on the setup screen
    // (nothing to end) and on the end screen (already ended).
    $("end_btn").hidden = isWelcome || isEnd;
    const $pauseBtn = $("pause_btn");
    if ($pauseBtn) {
      $pauseBtn.hidden = isWelcome || isEnd;
      $pauseBtn.textContent = state.paused ? "▶ Resume" : "⏸ Pause";
      $pauseBtn.classList.toggle("active", !!state.paused);
    }

    const hasGame = Boolean(state.data && state.data.game_id);
    const connectedCount = state.players.filter(p => p.connected).length;
    const canStart = hasGame && connectedCount > 0;
    $("start_btn").disabled = !canStart;
    // Tell the host *why* Start is disabled, not just that it is.
    const hint = $("start_hint");
    if (!hint) { /* older template */ }
    else if (canStart) hint.textContent = "";
    else if (!hasGame) hint.textContent = "Load a game first.";
    else hint.textContent = "Waiting for at least one player to join — share the player URL/QR from the room home page.";

    renderPlayers();

    // Picker vs clue vs final vs end
    const hasClue = state.active_clue &&
      (state.state === "clue" || state.state === "answering" || state.state === "dd_wager");
    $("clue_panel").classList.toggle("hidden", !hasClue);
    $("picker_panel").classList.toggle("hidden",
      !(state.state === "board" && state.board));
    $("final_panel").classList.toggle("hidden",
      !["final_category","final_clue","final_judge","end"].includes(state.state));

    if (state.state === "board" && state.board) renderPicker();
    if (hasClue) renderClue();
    if (["final_category","final_clue","final_judge","end"].includes(state.state)) renderFinal();
  }

  function renderPicker() {
    $("picker_hint").textContent = state.controller_pid
      ? nameOf(state.controller_pid) + " has control — tap a clue to open it."
      : "Pick a clue to open it.";
    const el = $("picker_board");
    el.innerHTML = "";
    state.board.categories.forEach(c => {
      const d = document.createElement("div");
      d.className = "pcell cat";
      d.textContent = c || "";
      el.appendChild(d);
    });
    for (let row = 0; row < 5; row++) {
      for (let col = 0; col < 6; col++) {
        const q = state.board.questions.find(q => q.index[0] === col && q.index[1] === row);
        const d = document.createElement("div");
        if (!q || q.complete) {
          d.className = "pcell done";
        } else {
          d.className = "pcell val";
          d.textContent = "$" + q.value;
          d.addEventListener("click", () => send("host:pick_clue", { col, row }));
        }
        el.appendChild(d);
      }
    }
  }

  function renderClue() {
    const ac = state.active_clue;
    $("ap_cat").textContent = ac.question.category || "";
    const wager = ac.question.dd
      ? (state.players.find(p => p.pid === state.controller_pid)?.wager || 0)
      : 0;
    $("ap_value").textContent = ac.question.dd
      ? "DAILY DOUBLE" + (wager ? ` — $${wager}` : "")
      : "$" + ac.question.value;
    $("ap_text").textContent = ac.question.text || "";
    // ANSWER visible on the host screen only.
    $("ap_answer").textContent = ac.question.answer || "(no recorded answer)";

    // Timer bar — percentage against the current window's total.
    const denom = (ac.time_total || 10);
    const pct = Math.max(0, Math.min(1, (ac.time_remaining || 0) / denom));
    $("ap_timer_fill").style.width = (pct * 100) + "%";
    $("ap_timer_fill").style.background = pct > 0.4 ? "var(--jp-gold)" : "#e24";

    // Buzzed-in line
    const bl = $("ap_buzzed");
    if (ac.answering_pid) {
      bl.classList.remove("hidden");
      bl.textContent = "Buzz: " + nameOf(ac.answering_pid);
    } else if (state.state === "answering") {
      bl.classList.remove("hidden");
      bl.textContent = "No one buzzed in time.";
    } else {
      bl.classList.add("hidden");
    }

    // Controls
    const ctrl = $("ap_controls");
    ctrl.innerHTML = "";
    if (state.state === "dd_wager") {
      addBtn(ctrl, "Waiting for wager on phone", "btn-waiting", () => {}, true);
    } else if (ac.question.dd && state.state === "clue") {
      // Daily Double clue reading — no buzzing, host adjudicates directly
      addBtn(ctrl, "✓ Correct", "btn-correct", () => send("host:correct"));
      addBtn(ctrl, "✗ Wrong", "btn-wrong", () => send("host:incorrect"));
    } else if (state.state === "clue") {
      addBtn(ctrl, "Mark all stumped", "btn-advance", () => send("host:advance"));
    } else if (state.state === "answering" && ac.answering_pid) {
      addBtn(ctrl, "✓ Correct", "btn-correct", () => send("host:correct"));
      addBtn(ctrl, "✗ Wrong", "btn-wrong", () => send("host:incorrect"));
    } else if (state.state === "answering") {
      addBtn(ctrl, "Next clue", "btn-advance", () => send("host:advance"));
    }
  }

  function renderFinal() {
    const q = state.final && state.final.question;
    const det = $("final_detail");
    const ctrl = $("final_controls");
    ctrl.innerHTML = "";
    const label = $("final_phase_label");

    if (state.state === "final_category") {
      label.textContent = "Final Jeopardy — wagering";
      const waiting = state.players.filter(p => p.connected && p.wager <= 0);
      det.innerHTML = `
        <div><strong>Category:</strong> ${esc(state.final.category)}</div>
        <div><strong>Clue (hidden until reveal):</strong> ${esc(q.text)}</div>
        <div><strong>Answer:</strong> ${esc(q.answer)}</div>
        <div><strong>Status:</strong> ${waiting.length
          ? "Waiting on wagers: " + waiting.map(p => esc(p.name)).join(", ")
          : "All wagers in."}</div>`;
      if (!waiting.length)
        addBtn(ctrl, "Reveal clue", "btn-advance", () => send("host:advance"));
    } else if (state.state === "final_clue") {
      label.textContent = "Final Jeopardy — answering";
      det.innerHTML = `
        <div><strong>Clue:</strong> ${esc(q.text)}</div>
        <div><strong>Answer:</strong> ${esc(q.answer)}</div>
        <div>Players typing answers on their phones…</div>`;
      addBtn(ctrl, "Lock & judge", "btn-advance", () => send("host:advance"));
    } else if (state.state === "final_judge") {
      label.textContent = "Final Jeopardy — judging";
      const cards = state.players.filter(p => p.connected).map(p => {
        const active = state.final_judge_pid === p.pid;
        const cls = ["fcard"];
        if (active) cls.push("active");
        if (p.final_judged === true) cls.push("correct");
        if (p.final_judged === false) cls.push("wrong");
        const reveal = active || p.final_judged !== null;
        // Per-card tap targets: the keyboard shortcuts are useless on tablets.
        const actions = active
          ? `<div class="fcard-actions">
              <button class="btn btn-correct" data-fjudge="correct">✓ Correct</button>
              <button class="btn btn-wrong"   data-fjudge="wrong">✗ Wrong</button>
              <button class="btn btn-advance" data-fjudge="next">Next ▶</button>
            </div>`
          : "";
        return `<div class="${cls.join(" ")}">
          <div class="n">${esc(p.name)} ${active ? "👈" : ""}</div>
          <div>Answer: ${reveal ? esc(p.final_answer || "—") : "•••"}</div>
          <div>Wager: $${p.wager}</div>
          <div>Score: $${p.score}</div>
          ${actions}
        </div>`;
      }).join("");
      det.innerHTML = `
        <div><strong>Clue:</strong> ${esc(q.text)}</div>
        <div><strong>Answer:</strong> ${esc(q.answer)}</div>
        <div class="final-grid">${cards}</div>`;
      det.querySelectorAll("[data-fjudge]").forEach((b) => {
        b.addEventListener("click", () => {
          const act = b.dataset.fjudge;
          if (act === "correct") send("host:correct");
          else if (act === "wrong") send("host:incorrect");
          else send("host:advance");
        });
      });
      addBtn(ctrl, "✓ Correct", "btn-correct", () => send("host:correct"));
      addBtn(ctrl, "✗ Wrong", "btn-wrong", () => send("host:incorrect"));
      addBtn(ctrl, "Next player", "btn-advance", () => send("host:advance"));
    } else if (state.state === "end") {
      label.textContent = "Game over";
      const winners = state.players.filter(p => state.winner_pids.includes(p.pid))
        .map(p => esc(p.name));
      det.innerHTML = `<div><strong>Winner:</strong> ${winners.join(" & ") || "—"}</div>`;
      // Three host-only room actions and a personal exit. Reset/Restart uses
      // the same host:restart the top-right button does; delete needs its own
      // confirm-modal flow matching the Setup card's.
      addBtn(ctrl, "Play another game", "btn-advance", async () => {
        const ok = await confirmModal({
          title: "Restart the whole game?",
          body: "Scores reset to 0 and the board resets to full. The loaded game stays loaded.",
          okLabel: "Restart",
        });
        if (ok) send("host:restart");
      });
      addBtn(ctrl, "Delete room", "btn-wrong", async () => {
        const ok = await confirmModal({
          title: `Delete room "${ROOM}"?`,
          body: "Everyone connected is disconnected and the room is removed. This can't be undone.",
          okLabel: "Delete",
        });
        if (!ok) return;
        try {
          const res = await fetch(`/api/rooms/${encodeURIComponent(ROOM)}`, {
            method: "DELETE",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ passphrase: JP.getPassphrase() }),
          });
          if (res.ok) window.location.replace("/");
          else {
            const j = await res.json().catch(() => ({}));
            modalAlert("Could not delete: " + (j.detail || res.statusText), { title: 'Delete failed' });
          }
        } catch (e) {
          modalAlert("Could not delete: " + e.message, { title: 'Delete failed' });
        }
      });
      addBtn(ctrl, "Exit to home", "btn-advance", () => window.location.replace("/"));
    }
  }

  function renderPlayers() {
    $("player_count").textContent = state.players.filter(p => p.connected).length;
    const container = $("player_cards");
    container.innerHTML = "";
    if (!state.players.length) {
      container.innerHTML = '<p class="hint">No players yet. Share the main screen so they can scan the QR.</p>';
      return;
    }
    const latencies = (state && state.player_latencies) || {};
    const latencyBadge = (pid) => {
      const ms = latencies[pid];
      if (ms == null) return '<span class="roster-latency" title="No latency sample yet">· ms</span>';
      const cls = ms >= 150 ? ' bad' : (ms >= 60 ? ' warn' : '');
      return `<span class="roster-latency${cls}" title="Measured one-way latency">${ms} ms</span>`;
    };
    state.players.forEach(p => {
      const el = document.createElement("div");
      el.className = "player-card";
      if (p.pid === state.controller_pid) el.classList.add("controller");
      if (!p.connected) el.classList.add("dc");
      el.innerHTML = `
        <div class="pname">
          <span>${esc(p.name)}${p.pid === state.controller_pid ? " ★" : ""} ${latencyBadge(p.pid)}</span>
          <button class="kick" title="Remove">✕</button>
        </div>
        <div class="pscore${p.score < 0 ? " negative" : ""}">$${p.score}</div>
        <div class="adjust">
          <button data-d="-1000">-1000</button>
          <button data-d="-100">-100</button>
          <button data-d="100">+100</button>
          <button data-d="1000">+1000</button>
        </div>`;
      el.querySelector(".kick").addEventListener("click", async () => {
        const ok = await modalConfirm("Remove " + p.name + "?", { title: 'Remove player', okText: 'Remove', danger: true });
        if (ok) send("host:remove_player", { pid: p.pid });
      });
      el.querySelectorAll(".adjust button").forEach(b => {
        b.addEventListener("click", () =>
          send("host:adjust_score", { pid: p.pid, delta: parseInt(b.dataset.d) }));
      });
      container.appendChild(el);
    });
  }

  function addBtn(container, label, cls, fn, disabled) {
    const b = document.createElement("button");
    b.className = cls;
    b.textContent = label;
    if (disabled) b.disabled = true;
    b.addEventListener("click", fn);
    container.appendChild(b);
  }

  function nameOf(pid) {
    const p = state && state.players.find(p => p.pid === pid);
    return p ? p.name : "—";
  }
  function esc(s) {
    return String(s ?? "")
      .replaceAll("&","&amp;").replaceAll("<","&lt;")
      .replaceAll(">","&gt;").replaceAll('"',"&quot;");
  }

  // Passphrase gate — kept as a progressive-enhancement fallback for
  // users without a stored passphrase. On submit, stash it in
  // localStorage (via room-client) and reload so the connect flow
  // picks it up fresh. The room-client locked-screen overlay is still
  // what the server-side 'passphrase_required' response triggers.
  $("pass_form").addEventListener("submit", (e) => {
    e.preventDefault();
    const v = $("pass_input").value;
    if (!v) { $("pass_status").textContent = "Passphrase required."; return; }
    JP.setPassphrase(v);
    $("pass_gate").classList.add("gone");
    window.location.reload();
  });
  // If a passphrase is already stored (QR URL baked it in, or a
  // previous session set it), hide the gate — the socket connect/join
  // dance will prove it correct or show the locked-screen.
  if (JP.getPassphrase()) $("pass_gate").classList.add("gone");
})();
