// Host control panel.
// The board page (/) is read-only; this page (/host) is what the human
// running the game uses: load a game, pick clues, see answers, judge
// right/wrong, adjust scores.

(function () {
  const $ = (id) => document.getElementById(id);

  const ROOM = (document.body.dataset.room || "").toUpperCase();
  const PASS_KEY = `jp_pass__${ROOM}`;
  // The room-home page bakes ?pass= into the Host URL so clicking it
  // skips the gate in a fresh tab (incognito, phone, whatever) where
  // there's no sessionStorage yet.
  const URL_PASS = new URLSearchParams(location.search).get("pass") || "";
  if (URL_PASS) sessionStorage.setItem(PASS_KEY, URL_PASS);
  let PASSPHRASE = URL_PASS || sessionStorage.getItem(PASS_KEY) || "";

  let ws = null;
  let state = null;

  function connect() {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    ws = new WebSocket(
      `${proto}://${location.host}/ws/host` +
      `?room=${encodeURIComponent(ROOM)}&passphrase=${encodeURIComponent(PASSPHRASE)}`
    );
    ws.addEventListener("message", (ev) => {
      let msg; try { msg = JSON.parse(ev.data); } catch { return; }
      if (msg.type === "state") { state = msg.snapshot; render(); }
      else if (msg.type === "error") { $("message_bar").textContent = "⚠ " + msg.message; }
    });
    ws.addEventListener("close", (ev) => {
      if (ev.code === 4403) {
        // Wrong passphrase — re-gate
        sessionStorage.removeItem(PASS_KEY);
        PASSPHRASE = "";
        $("pass_gate").classList.remove("gone");
        $("pass_status").textContent = "Wrong passphrase.";
        return;
      }
      if (ev.code === 4404) {
        $("pass_status").textContent = "Room no longer exists.";
        return;
      }
      setTimeout(connect, 1000);
    });
  }
  function send(obj) { if (ws && ws.readyState === 1) ws.send(JSON.stringify(obj)); }
  function withAuth(body) {
    return Object.assign({ room: ROOM, passphrase: PASSPHRASE }, body || {});
  }

  // Game loading
  $("load_btn").addEventListener("click", async () => loadGame({ game_id: $("game_id").value }));
  $("random_btn").addEventListener("click", async () => loadGame({ random: true }));
  $("load_custom_btn").addEventListener("click", async () => {
    const id = $("custom_game_select").value;
    if (!id) return;
    loadGame({ game_id: id });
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
  async function loadGame(payload) {
    $("load_status").textContent = "Loading…";
    try {
      const r = await fetch("/api/load_game", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(withAuth(payload)),
      });
      const j = await r.json();
      if (!r.ok) throw new Error(j.detail || "load failed");
      $("load_status").textContent = "Loaded.";
      renderGameMeta(j.data);
    } catch (e) {
      $("load_status").textContent = "Error: " + e.message;
    }
  }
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

  $("start_btn").addEventListener("click", async () => {
    const r = await fetch("/api/start", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(withAuth()),
    });
    if (!r.ok) {
      const j = await r.json().catch(() => ({}));
      $("message_bar").textContent = "Can't start: " + (j.detail || "unknown");
    }
  });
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

  $("restart_btn").addEventListener("click", async () => {
    const ok = await confirmModal({
      title: "Restart the whole game?",
      body: "Scores reset to 0 and the board resets to full. The loaded game stays loaded, so Start will reroll Daily Doubles and begin again.",
      okLabel: "Restart",
    });
    if (ok) send({ type: "restart" });
  });
  $("end_btn").addEventListener("click", async () => {
    const ok = await confirmModal({
      title: "End the game now?",
      body: "Current scores freeze, the winner is computed from the leaderboard, and everyone jumps to the end screen. Use Restart afterwards to play again.",
      okLabel: "End game",
    });
    if (ok) send({ type: "end_game" });
  });

  // Keyboard shortcuts
  window.addEventListener("keydown", (e) => {
    if (!state) return;
    if (document.activeElement &&
        ["INPUT","TEXTAREA"].includes(document.activeElement.tagName)) return;
    if (e.code === "Space") { e.preventDefault(); send({ type: "advance" }); }
    else if (e.code === "ArrowLeft") { e.preventDefault(); send({ type: "correct" }); }
    else if (e.code === "ArrowRight") { e.preventDefault(); send({ type: "incorrect" }); }
  });

  function render() {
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
          d.addEventListener("click", () => send({ type: "pick_clue", col, row }));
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
      addBtn(ctrl, "✓ Correct", "btn-correct", () => send({ type: "correct" }));
      addBtn(ctrl, "✗ Wrong", "btn-wrong", () => send({ type: "incorrect" }));
    } else if (state.state === "clue") {
      addBtn(ctrl, "Mark all stumped", "btn-advance", () => send({ type: "advance" }));
    } else if (state.state === "answering" && ac.answering_pid) {
      addBtn(ctrl, "✓ Correct", "btn-correct", () => send({ type: "correct" }));
      addBtn(ctrl, "✗ Wrong", "btn-wrong", () => send({ type: "incorrect" }));
    } else if (state.state === "answering") {
      addBtn(ctrl, "Next clue", "btn-advance", () => send({ type: "advance" }));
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
        addBtn(ctrl, "Reveal clue", "btn-advance", () => send({ type: "advance" }));
    } else if (state.state === "final_clue") {
      label.textContent = "Final Jeopardy — answering";
      det.innerHTML = `
        <div><strong>Clue:</strong> ${esc(q.text)}</div>
        <div><strong>Answer:</strong> ${esc(q.answer)}</div>
        <div>Players typing answers on their phones…</div>`;
      addBtn(ctrl, "Lock & judge", "btn-advance", () => send({ type: "advance" }));
    } else if (state.state === "final_judge") {
      label.textContent = "Final Jeopardy — judging";
      const cards = state.players.filter(p => p.connected).map(p => {
        const active = state.final_judge_pid === p.pid;
        const cls = ["fcard"];
        if (active) cls.push("active");
        if (p.final_judged === true) cls.push("correct");
        if (p.final_judged === false) cls.push("wrong");
        const reveal = active || p.final_judged !== null;
        return `<div class="${cls.join(" ")}">
          <div class="n">${esc(p.name)} ${active ? "👈" : ""}</div>
          <div>Answer: ${reveal ? esc(p.final_answer || "—") : "•••"}</div>
          <div>Wager: $${p.wager}</div>
          <div>Score: $${p.score}</div>
        </div>`;
      }).join("");
      det.innerHTML = `
        <div><strong>Clue:</strong> ${esc(q.text)}</div>
        <div><strong>Answer:</strong> ${esc(q.answer)}</div>
        <div class="final-grid">${cards}</div>`;
      addBtn(ctrl, "✓ Correct", "btn-correct", () => send({ type: "correct" }));
      addBtn(ctrl, "✗ Wrong", "btn-wrong", () => send({ type: "incorrect" }));
      addBtn(ctrl, "Next player", "btn-advance", () => send({ type: "advance" }));
    } else if (state.state === "end") {
      label.textContent = "Game over";
      const winners = state.players.filter(p => state.winner_pids.includes(p.pid))
        .map(p => esc(p.name));
      det.innerHTML = `<div><strong>Winner:</strong> ${winners.join(" & ") || "—"}</div>`;
      addBtn(ctrl, "Reset game", "btn-advance", () => send({ type: "advance" }));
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
    state.players.forEach(p => {
      const el = document.createElement("div");
      el.className = "player-card";
      if (p.pid === state.controller_pid) el.classList.add("controller");
      if (!p.connected) el.classList.add("dc");
      el.innerHTML = `
        <div class="pname">
          <span>${esc(p.name)}${p.pid === state.controller_pid ? " ★" : ""}</span>
          <button class="kick" title="Remove">✕</button>
        </div>
        <div class="pscore${p.score < 0 ? " negative" : ""}">$${p.score}</div>
        <div class="adjust">
          <button data-d="-1000">-1000</button>
          <button data-d="-100">-100</button>
          <button data-d="100">+100</button>
          <button data-d="1000">+1000</button>
        </div>`;
      el.querySelector(".kick").addEventListener("click", () => {
        if (confirm("Remove " + p.name + "?")) send({ type: "remove_player", pid: p.pid });
      });
      el.querySelectorAll(".adjust button").forEach(b => {
        b.addEventListener("click", () =>
          send({ type: "adjust_score", pid: p.pid, delta: parseInt(b.dataset.d) }));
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

  // Passphrase gate — unlock then connect.
  function unlockAndConnect() {
    $("pass_gate").classList.add("gone");
    connect();
  }
  $("pass_form").addEventListener("submit", (e) => {
    e.preventDefault();
    PASSPHRASE = $("pass_input").value;
    if (!PASSPHRASE) { $("pass_status").textContent = "Passphrase required."; return; }
    sessionStorage.setItem(PASS_KEY, PASSPHRASE);
    unlockAndConnect();
  });
  if (PASSPHRASE) {
    // Try the stored one first; if wrong, the WS close handler re-shows the gate.
    unlockAndConnect();
  }
})();
