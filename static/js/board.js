// Main-display controller: read-only view of the board and clue.
// Shows the current clue text but NEVER the answer, and NEVER host controls.
//
// Protocol: one Socket.IO connection, joined via the shared room-client
// contract (role=board, no passphrase). Receives `state` events; forwards
// LAN-peer buzzes to the server as the authoritative race judge.

(function () {
  const $ = (id) => document.getElementById(id);

  // room-client bootstrap — attaches a singleton at window.JP, resolves
  // the room code from ?room=/localStorage, and owns the (never-used
  // on board, but present for consistency) passphrase storage.
  const JP = RoomClient.create({
    globalName:    'JP',
    storagePrefix: 'jp:pass:',
    defaultRoom:   'STUDIOB',
    accent:        '#fcbf49',
  });
  const ROOM = JP.room;

  let state = null;

  // One-time sound unlock — browsers block audio until the page gets a user
  // gesture. Clicking anywhere on the gate counts.
  const gate = $("sound_gate");
  if (gate) {
    const dismiss = () => {
      if (window.unlockAudio) window.unlockAudio();
      gate.classList.add("gone");
    };
    gate.addEventListener("click", dismiss);
    gate.addEventListener("touchend", (e) => { e.preventDefault(); dismiss(); });
  }

  // Single socket for game protocol + lan-peer signaling.
  const sock = io();
  JP.socket = sock;

  sock.on("connect", () => {
    sock.emit("join", { code: ROOM, role: "board" }, (reply) => {
      if (reply && reply.ok === false) {
        if (reply.error === "room_not_found") {
          modalAlert('Room "' + ROOM + '" does not exist. Create it from the home page.', { title: 'Room missing' })
            .then(() => window.location.replace("/"));
        } else {
          console.warn("[board] join refused:", reply.error);
        }
      }
    });
  });
  sock.on("state", (msg) => {
    if (!msg || !msg.snapshot) return;
    state = msg.snapshot;
    render();
  });
  sock.on("room_deleted", async () => {
    await modalAlert('Room "' + ROOM + '" was deleted.', { title: 'Room deleted' });
    window.location.replace("/");
  });

  // lan-peer board. The display is the LAN-local race judge: phones
  // open an RTCPeerConnection to this page, and every buzz that lands
  // on an opened data channel is forwarded here to the server. If
  // lan-peer failed to load (ad blocker, caching glitch), the server's
  // Socket.IO buzz fallback from the phone still works.
  let peer = null;
  if (window.LanPeer) {
    peer = LanPeer.board(sock);
    peer.on("message", (fromSocketId, obj, meta) => {
      if (obj && obj.type === "buzz") {
        sock.emit("peer:buzzForward", {
          fromSocketId,
          receivedAt: meta && meta.wallAt,
        });
      }
    });
  }

  function render() {
    const inWelcome = state.state === "welcome";
    $("welcome").classList.toggle("hidden", !inWelcome);
    $("game").classList.toggle("hidden", inWelcome);

    if (inWelcome) {
      const connected = state.players.filter(p => p.connected).length;
      $("wait_player_count").textContent = connected;
      $("wait_s").textContent = connected === 1 ? "" : "s";
      return;
    }

    $("round_label").textContent = ["Jeopardy!","Double Jeopardy!","Final Jeopardy!"][state.round_index] || "";
    $("message_bar").textContent = state.message || "";

    if (state.sound) playSound(state.sound);
    // Stop the Final Jeopardy thinking music the moment we leave the
    // 30-second answer window — otherwise it keeps playing under judging.
    if (state.state !== "final_clue") stopSound("final_thinking");

    renderBoard();

    const ov = { clue_view: false, dd_view: false, final_view: false, end_view: false };
    const ac = state.active_clue;
    if (ac && (state.state === "clue" || state.state === "answering")) {
      ov.clue_view = true;
      $("clue_cat").textContent = ac.question.category || "";
      $("clue_value").textContent = ac.question.dd
        ? "DAILY DOUBLE — $" + (currentDDWager() ?? ac.question.value)
        : "$" + ac.question.value;
      $("clue_text").textContent = ac.question.text || "";
      // Flash the clue when time is up with nobody in (stumped).
      const timedOut = state.state === "answering" && !ac.answering_pid;
      const card = $("clue_view").querySelector(".clue-card");
      if (timedOut) card.classList.add("flash-expired");
      else card.classList.remove("flash-expired");
    } else if (state.state === "dd_wager") {
      ov.dd_view = true;
      $("dd_cat").textContent = ac ? ac.question.category : "";
      $("dd_player").textContent = nameOf(state.controller_pid);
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

  function currentDDWager() {
    if (!state || !state.active_clue || !state.active_clue.question.dd) return null;
    const ctl = state.players.find(p => p.pid === state.controller_pid);
    return ctl ? ctl.wager : null;
  }

  function renderBoard() {
    const b = state.board;
    const wrap = $("board");
    wrap.innerHTML = "";
    if (!b) return;
    b.categories.forEach(c => {
      const d = document.createElement("div");
      d.className = "cell category";
      d.textContent = c || "";
      wrap.appendChild(d);
    });
    for (let row = 0; row < 5; row++) {
      for (let col = 0; col < 6; col++) {
        const q = b.questions.find(q => q.index[0] === col && q.index[1] === row);
        const d = document.createElement("div");
        if (!q || q.complete) {
          d.className = "cell complete";
        } else {
          d.className = "cell value";
          d.textContent = "$" + q.value;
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
        <div class="score">$${p.score}</div>`;
      sb.appendChild(card);
    });
  }

  function renderFinal() {
    $("final_cat").textContent = state.final ? state.final.category : "";
    const body = $("final_body");
    body.innerHTML = "";
    if (state.state === "final_category") {
      const waiting = state.players.filter(p => p.connected && p.wager <= 0).map(p => p.name);
      body.innerHTML = `<div class="clue-text">Players are wagering…</div>
        <div class="clue-meta">${waiting.length ? "Waiting: " + waiting.map(esc).join(", ") : "All wagers in!"}</div>`;
      return;
    }
    if (state.state === "final_clue") {
      const q = state.final && state.final.question;
      body.innerHTML = `<div class="clue-text">${esc(q ? q.text : "")}</div>`;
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
        const reveal = judgee || p.final_judged !== null;
        return `
          <div class="${cls.join(" ")}">
            <div class="name">${esc(p.name)}</div>
            <div>${reveal ? esc(p.final_answer || "—") : "•••"}</div>
            <div>$${p.wager}</div>
          </div>`;
      }).join("");
      body.innerHTML = `
        <div class="clue-text">${esc(q ? q.text : "")}</div>
        <div class="final-answers">${cards}</div>`;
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
      <div class="final-answers">${list}</div>`;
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
})();
