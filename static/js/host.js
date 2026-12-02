// Host page controller. Opens /ws/host, renders the board and overlays, and
// forwards keyboard commands (Space / Left / Right / number keys).

(function () {
  const $ = (id) => document.getElementById(id);

  let ws = null;
  let state = null;

  function connect() {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    ws = new WebSocket(`${proto}://${location.host}/ws/host`);
    ws.addEventListener("message", (ev) => {
      let msg;
      try { msg = JSON.parse(ev.data); } catch { return; }
      if (msg.type === "state") {
        state = msg.snapshot;
        render();
      } else if (msg.type === "error") {
        setMsg("Error: " + msg.message);
      }
    });
    ws.addEventListener("close", () => {
      setMsg("Reconnecting…");
      setTimeout(connect, 1000);
    });
  }

  function send(obj) { if (ws && ws.readyState === 1) ws.send(JSON.stringify(obj)); }

  function setMsg(txt) { $("message_bar").textContent = txt || ""; }

  // ---- Setup screen handlers ----
  $("load_btn").addEventListener("click", async () => {
    await loadGame({ game_id: $("game_id").value });
  });
  $("random_btn").addEventListener("click", async () => {
    await loadGame({ random: true });
  });
  async function loadGame(payload) {
    $("load_status").textContent = "Loading…";
    try {
      const r = await fetch("/api/load_game", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const j = await r.json();
      if (!r.ok) throw new Error(j.detail || "load failed");
      $("load_status").textContent = "Loaded: " + (j.data.date || j.data.game_id);
      renderGameMeta(j.data);
    } catch (e) {
      $("load_status").textContent = "Error: " + e.message;
    }
  }
  function renderGameMeta(d) {
    const box = $("game_meta");
    box.classList.remove("hidden");
    box.innerHTML = `
      <div><strong>Date:</strong> ${esc(d.date) || "—"}</div>
      <div><strong>Source:</strong> ${esc(d.source)}</div>
      <div><strong>Game ID:</strong> ${esc(d.game_id)}</div>
      ${d.comments ? `<div><em>${esc(d.comments)}</em></div>` : ""}
    `;
  }
  $("start_btn").addEventListener("click", async () => {
    const r = await fetch("/api/start", { method: "POST" });
    if (!r.ok) {
      const j = await r.json().catch(() => ({}));
      setMsg("Can't start: " + (j.detail || "unknown"));
    }
  });

  // ---- Keyboard ----
  window.addEventListener("keydown", (e) => {
    if (!state) return;
    if (document.activeElement && ["INPUT","TEXTAREA"].includes(document.activeElement.tagName)) return;
    if (e.code === "Space") { e.preventDefault(); send({ type: "advance" }); }
    else if (e.code === "ArrowLeft") { e.preventDefault(); send({ type: "correct" }); }
    else if (e.code === "ArrowRight") { e.preventDefault(); send({ type: "incorrect" }); }
    else if (e.code === "Escape") { e.preventDefault(); if (confirm("Restart game?")) send({ type: "restart" }); }
  });

  // ---- Render ----
  function render() {
    renderSetup();
    renderGame();
  }

  function renderSetup() {
    const isWelcome = state.state === "welcome";
    $("welcome").classList.toggle("hidden", !isWelcome);
    $("game").classList.toggle("hidden", isWelcome);
    if (!isWelcome) return;

    const ul = $("player_list");
    ul.innerHTML = "";
    const connected = state.players.filter(p => p.connected);
    $("player_count").textContent = connected.length;
    state.players.forEach(p => {
      const li = document.createElement("li");
      if (!p.connected) li.classList.add("dc");
      li.innerHTML = `<span>${esc(p.name)}</span>
        <button class="secondary" data-pid="${p.pid}" title="Remove">✕</button>`;
      li.querySelector("button").addEventListener("click", () =>
        send({ type: "remove_player", pid: p.pid }));
      ul.appendChild(li);
    });

    const canStart = state.data && state.data.game_id && connected.length > 0;
    $("start_btn").disabled = !canStart;
  }

  function renderGame() {
    if (state.state === "welcome") return;

    // Round label
    const rl = ["Jeopardy!", "Double Jeopardy!", "Final Jeopardy!"][state.round_index] || "";
    $("round_label").textContent = rl;

    setMsg(state.message || "");
    $("hint_bar").textContent = hintFor(state.state);

    // Sound trigger (one-shot from server)
    if (state.sound) playSound(state.sound);

    // Board
    renderBoard();

    // Overlays
    const ov = {
      clue_view: false, dd_view: false, final_view: false, end_view: false,
    };
    const ac = state.active_clue;
    if (ac && (state.state === "clue" || state.state === "answering")) {
      ov.clue_view = true;
      $("clue_cat").textContent = ac.question.category || "";
      $("clue_value").textContent = "$" + ac.question.value;
      $("clue_text").textContent = ac.question.text || "";
      const showAns = (state.state === "answering" && !ac.answering_pid);
      $("clue_answer").textContent = showAns ? ac.question.answer : "";
      $("clue_answer").classList.toggle("hidden", !showAns);
      let meta = "";
      if (state.state === "clue" && ac.accepting_buzzes) meta = "Buzzers open";
      else if (state.state === "clue") meta = "Press SPACE to open buzzers";
      else if (state.state === "answering" && ac.answering_pid)
        meta = "← correct / → incorrect  ·  " + nameOf(ac.answering_pid);
      else if (state.state === "answering") meta = "SPACE for next clue";
      $("clue_meta").textContent = meta;
    } else if (state.state === "dd_wager") {
      ov.dd_view = true;
      $("dd_cat").textContent = ac ? ac.question.category : "";
      $("dd_player").textContent = nameOf(state.controller_pid);
      $("dd_wait").textContent = "Cap $" + state.dd_wager_cap;
    } else if (state.state === "clue" && ac && ac.question.dd) {
      // Daily double clue reading: use the clue overlay but hide buzzer hint
      ov.clue_view = true;
      $("clue_cat").textContent = ac.question.category || "";
      $("clue_value").textContent = "DAILY DOUBLE — $" + (state.players.find(p => p.pid === state.controller_pid)?.wager ?? ac.question.value);
      $("clue_text").textContent = ac.question.text || "";
      $("clue_answer").classList.add("hidden");
      $("clue_meta").textContent = "← correct / → incorrect";
    } else if (["final_category","final_clue","final_judge"].includes(state.state)) {
      ov.final_view = true;
      renderFinal();
    } else if (state.state === "end") {
      ov.end_view = true;
      renderEnd();
    }
    $("clue_view").classList.toggle("hidden", !ov.clue_view);
    $("dd_view").classList.toggle("hidden", !ov.dd_view);
    $("final_view").classList.toggle("hidden", !ov.final_view);
    $("end_view").classList.toggle("hidden", !ov.end_view);

    renderScoreboard();
  }

  function renderBoard() {
    const b = state.board;
    const wrap = $("board");
    wrap.innerHTML = "";
    if (!b) return;
    // 6 categories across row 1
    b.categories.forEach(c => {
      const d = document.createElement("div");
      d.className = "cell category";
      d.textContent = c || "";
      wrap.appendChild(d);
    });
    // 5 rows of 6 values
    for (let row = 0; row < 5; row++) {
      for (let col = 0; col < 6; col++) {
        const q = b.questions.find(q => q.index[0] === col && q.index[1] === row);
        const d = document.createElement("div");
        if (!q || q.complete) {
          d.className = "cell complete";
        } else {
          d.className = "cell value";
          d.textContent = "$" + q.value;
          d.addEventListener("click", () => {
            if (state.state === "board") send({ type: "pick_clue", col, row });
          });
        }
        wrap.appendChild(d);
      }
    }
  }

  function renderScoreboard() {
    const sb = $("scoreboard");
    sb.innerHTML = "";
    state.players.forEach(p => {
      const card = document.createElement("div");
      card.className = "score-card";
      if (!p.connected) card.classList.add("dc");
      if (p.pid === state.controller_pid) card.classList.add("controller");
      if (state.active_clue && state.active_clue.answering_pid === p.pid)
        card.classList.add("answering");
      if (state.winner_pids && state.winner_pids.includes(p.pid))
        card.classList.add("winner");
      if (p.score < 0) card.classList.add("negative");
      card.innerHTML = `
        <div class="name">${esc(p.name)}</div>
        <div class="score">$${p.score}</div>
        <div class="row">
          <button class="secondary" data-delta="-100">-100</button>
          <button class="secondary" data-delta="100">+100</button>
        </div>
      `;
      card.querySelectorAll("button[data-delta]").forEach(b => {
        b.addEventListener("click", (e) => {
          e.stopPropagation();
          send({ type: "adjust_score", pid: p.pid, delta: parseInt(b.dataset.delta) });
        });
      });
      sb.appendChild(card);
    });
  }

  function renderFinal() {
    $("final_cat").textContent = state.final ? state.final.category : "";
    const body = $("final_body");
    body.innerHTML = "";

    if (state.state === "final_category") {
      const waiting = state.players
        .filter(p => p.connected && p.wager <= 0)
        .map(p => p.name);
      body.innerHTML = `
        <div class="clue-text">Players enter wagers on their phones…</div>
        <div class="clue-meta">${waiting.length
          ? "Waiting on: " + waiting.map(esc).join(", ")
          : "All wagered — SPACE to reveal clue"}</div>`;
      return;
    }

    if (state.state === "final_clue") {
      const q = state.final && state.final.question;
      body.innerHTML = `
        <div class="clue-text">${esc(q ? q.text : "")}</div>
        <div class="clue-meta">Players typing answers… SPACE to lock & judge</div>`;
      return;
    }

    if (state.state === "final_judge") {
      const q = state.final && state.final.question;
      const cards = state.players.filter(p => p.connected).map(p => {
        const judgee = state.final_judge_pid === p.pid;
        const cls = ["card"];
        if (judgee) cls.push("revealed");
        if (p.final_judged === true) cls.push("correct");
        if (p.final_judged === false) cls.push("wrong");
        return `
          <div class="${cls.join(" ")}">
            <div class="name">${esc(p.name)} ${judgee ? "👈" : ""}</div>
            <div>Answer: ${judgee || p.final_judged !== null ? esc(p.final_answer || "—") : "•••"}</div>
            <div>Wager: $${p.wager}</div>
          </div>`;
      }).join("");
      body.innerHTML = `
        <div class="clue-text">${esc(q ? q.text : "")}</div>
        <div class="clue-meta">Correct answer: <strong>${esc(q ? q.answer : "")}</strong></div>
        <div class="final-answers">${cards}</div>
        <div class="clue-meta">← correct / → wrong  ·  SPACE next player</div>`;
      return;
    }
  }

  function renderEnd() {
    const winners = state.players.filter(p => state.winner_pids && state.winner_pids.includes(p.pid));
    const list = state.players.slice().sort((a,b) => b.score - a.score)
      .map(p => `<div class="score-card${state.winner_pids.includes(p.pid) ? " winner" : ""}">
        <div class="name">${esc(p.name)}</div>
        <div class="score">$${p.score}</div></div>`).join("");
    $("end_body").innerHTML = `
      <div class="clue-text">${winners.length > 1
        ? "Tie: " + winners.map(w => esc(w.name)).join(" & ")
        : "Winner: " + (winners[0] ? esc(winners[0].name) : "—")}</div>
      <div class="final-answers">${list}</div>
      <div class="clue-meta">SPACE to reset</div>`;
  }

  function hintFor(st) {
    switch (st) {
      case "board": return "Click a clue to open it";
      case "clue": return state.active_clue && state.active_clue.question.dd
        ? "← correct / → wrong (Daily Double, no buzzing)"
        : (state.active_clue && state.active_clue.accepting_buzzes
            ? "Waiting for buzz-in… SPACE to timeout"
            : "SPACE to open buzzers");
      case "answering": return "← correct / → wrong";
      case "dd_wager": return "Waiting for wager on phone";
      case "final_category": return "Waiting for wagers — SPACE when all in";
      case "final_clue": return "Players answering — SPACE to lock in";
      case "final_judge": return "← correct / → wrong, SPACE for next";
      case "end": return "SPACE to reset";
      case "round_intro": return "SPACE to continue";
      default: return "";
    }
  }

  function nameOf(pid) {
    const p = state.players.find(p => p.pid === pid);
    return p ? p.name : "—";
  }

  function esc(s) {
    return String(s ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;");
  }

  connect();
})();
