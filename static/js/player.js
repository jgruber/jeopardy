// Player (phone) controller.

(function () {
  const $ = (id) => document.getElementById(id);

  const ROOM = (document.body.dataset.room || "").toUpperCase();
  const PID_KEY = `jp_pid__${ROOM}`;
  const TOK_KEY = `jp_token__${ROOM}`;
  const NAME_KEY = `jp_name__${ROOM}`;

  let pid = sessionStorage.getItem(PID_KEY);
  let token = sessionStorage.getItem(TOK_KEY);

  // If the room-home QR carried ?pass= through, prefill it and hide
  // the field — the user already proved they know it once, no need
  // to type it a second time. We still SEND it with /api/join so the
  // server can validate.
  const URL_PASS = new URLSearchParams(location.search).get("pass") || "";
  if (URL_PASS) {
    const pp = document.getElementById("passphrase");
    if (pp) {
      pp.value = URL_PASS;
      pp.style.display = "none";
      const lbl = document.querySelector('label[for="passphrase"]');
      if (lbl) lbl.style.display = "none";
    }
  }
  let ws = null;
  let state = null;
  let finalAnswerSubmitted = false;
  let wagerLockedState = null;

  $("join_btn").addEventListener("click", async () => {
    const name = $("name").value.trim();
    const passphrase = $("passphrase").value;
    if (!name) { $("join_status").textContent = "Enter a name first"; return; }
    if (!passphrase) { $("join_status").textContent = "Enter the room passphrase"; return; }
    $("join_btn").disabled = true;
    $("join_status").textContent = "Joining…";
    try {
      const r = await fetch("/api/join", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ room: ROOM, name, passphrase }),
      });
      const j = await r.json();
      if (!r.ok) throw new Error(j.detail || "join failed");
      pid = j.pid; token = j.token;
      sessionStorage.setItem(PID_KEY, pid);
      sessionStorage.setItem(TOK_KEY, token);
      sessionStorage.setItem(NAME_KEY, j.name);
      connect();
    } catch (e) {
      $("join_status").textContent = "Error: " + e.message;
      $("join_btn").disabled = false;
    }
  });

  // Socket.IO + lan-peer player. Opened on connect(), torn down on
  // close(). Null when signaling or lan-peer failed to load — doBuzz()
  // falls back to the raw WS in that case.
  let sock = null;
  let peer = null;
  function openLanPeer() {
    if (!window.io || !window.LanPeer) return;
    if (sock) { try { sock.disconnect(); } catch (_) {} sock = null; peer = null; }
    const passphrase = (document.getElementById("passphrase") || {}).value || URL_PASS || "";
    sock = io({
      auth: { room: ROOM, role: "player", pid, token, passphrase },
    });
    peer = LanPeer.player(sock, {
      mode: "prefer",
      fallbackEmit: (msg) => {
        // Prefer socket.io fallback when it's connected; worst case drop
        // to the raw WS so a buzz still reaches the server.
        if (sock && sock.connected) sock.emit("player:buzz", msg);
        else if (ws && ws.readyState === 1) ws.send(JSON.stringify(msg));
      },
    });
  }
  function closeLanPeer() {
    if (sock) { try { sock.disconnect(); } catch (_) {} }
    sock = null;
    peer = null;
  }

  function connect() {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    ws = new WebSocket(
      `${proto}://${location.host}/ws/player` +
      `?room=${encodeURIComponent(ROOM)}` +
      `&pid=${encodeURIComponent(pid)}&token=${encodeURIComponent(token)}`
    );
    ws.addEventListener("open", () => {
      $("join").classList.add("hidden");
      $("play").classList.remove("hidden");
      openLanPeer();
    });
    ws.addEventListener("message", (ev) => {
      let msg; try { msg = JSON.parse(ev.data); } catch { return; }
      if (msg.type === "state") {
        state = msg.snapshot;
        render();
      }
    });
    let openedOnce = false;
    ws.addEventListener("open", () => { openedOnce = true; });
    ws.addEventListener("close", (ev) => {
      // Fresh join dialog whenever the server rejects the session, whether
      // via our 4400/4401 codes or an HTTP 403 handshake failure (which the
      // browser reports as a close without ever having opened).
      const rejected = ev.code === 4401 || ev.code === 4400 || ev.code === 4404 || !openedOnce;
      if (rejected) {
        closeLanPeer();
        sessionStorage.removeItem(PID_KEY);
        sessionStorage.removeItem(TOK_KEY);
        pid = null; token = null;
        $("play").classList.add("hidden");
        $("join").classList.remove("hidden");
        $("join_btn").disabled = false;
        $("join_status").textContent = "Session expired — rejoin";
        return;
      }
      setStatus("Reconnecting…");
      setTimeout(connect, 1000);
    });
  }

  function send(obj) { if (ws && ws.readyState === 1) ws.send(JSON.stringify(obj)); }

  function setStatus(txt) { $("status").textContent = txt || ""; }

  // Buzzer. Keep a very fast local gate so double-taps don't stall.
  const buzzer = $("buzzer");
  function doBuzz() {
    if (!state || !state.can_buzz || buzzer.classList.contains("buzzed")) return;
    buzzer.classList.add("buzzed");
    // Preferred path: lan-peer. It'll use the LAN WebRTC data channel to
    // the board if one is open, else fall back via its fallbackEmit
    // (socket.io or, worst case, the raw WS). If lan-peer never loaded,
    // go straight to the raw WS.
    if (peer) peer.send({ type: "buzz" });
    else send({ type: "buzz" });
    try { navigator.vibrate && navigator.vibrate(60); } catch {}
  }
  buzzer.addEventListener("pointerdown", (e) => { e.preventDefault(); doBuzz(); });
  buzzer.addEventListener("keydown", (e) => {
    if (e.code === "Space" || e.code === "Enter") { e.preventDefault(); doBuzz(); }
  });

  $("wager_submit").addEventListener("click", () => {
    const val = parseInt($("wager_input").value || "0", 10);
    if (!state) return;
    if (state.state === "dd_wager") {
      send({ type: "dd_wager", wager: val });
    } else if (state.state === "final_category") {
      send({ type: "final_wager", wager: val });
      wagerLockedState = "final_category";
    }
  });

  let finalAnswerTimer = null;
  function pushFinalAnswer() {
    const v = $("final_answer_input").value || "";
    send({ type: "final_answer", answer: v });
  }
  $("final_answer_input").addEventListener("input", () => {
    clearTimeout(finalAnswerTimer);
    finalAnswerTimer = setTimeout(pushFinalAnswer, 400);
  });
  $("final_answer_submit").addEventListener("click", () => {
    pushFinalAnswer();
    finalAnswerSubmitted = true;
    $("final_answer_submit").disabled = true;
    $("final_answer_submit").textContent = "Submitted";
  });

  // Try reconnecting if we have a session already.
  if (pid && token) {
    $("name").value = sessionStorage.getItem(NAME_KEY) || "";
    connect();
  }

  function render() {
    $("my_name").textContent = state.name;
    $("my_score").textContent = state.score;

    // Buzzer state
    buzzer.classList.remove("ready","locked","buzzed");
    if (state.can_buzz) {
      buzzer.classList.add("ready");
      buzzer.disabled = false;
      buzzer.textContent = "BUZZ";
    } else if (state.is_answering) {
      buzzer.classList.add("buzzed");
      buzzer.textContent = "YOU";
      buzzer.disabled = true;
    } else if (state.locked_out) {
      buzzer.classList.add("locked");
      buzzer.textContent = "LOCKED";
      buzzer.disabled = true;
    } else if (state.state === "clue") {
      buzzer.classList.add("locked");
      buzzer.textContent = "WAIT";
      buzzer.disabled = true;
    } else {
      buzzer.disabled = true;
      buzzer.textContent = statusLabel();
    }

    // Wager panel
    const showDD = (state.state === "dd_wager" && state.is_controller);
    const showFinalWager = (state.state === "final_category");
    const wp = $("wager_panel");
    if (showDD || showFinalWager) {
      wp.classList.remove("hidden");
      if (showDD) {
        $("wager_title").textContent = "Daily Double Wager";
        $("wager_cap").textContent = "Cap: $" + state.dd_wager_cap;
        $("wager_input").max = state.dd_wager_cap;
      } else {
        $("wager_title").textContent = "Final Jeopardy Wager";
        const cap = Math.max(state.score, 0);
        $("wager_cap").textContent = "Cap: $" + cap + (state.wager ? ` (locked: $${state.wager})` : "");
        $("wager_input").max = cap;
      }
      $("wager_submit").disabled = (showFinalWager && state.wager > 0);
      $("wager_submit").textContent = (showFinalWager && state.wager > 0) ? "Locked" : "Submit wager";
    } else {
      wp.classList.add("hidden");
    }

    // Reset wager locked flag when the state changes away
    if (wagerLockedState && state.state !== wagerLockedState) {
      wagerLockedState = null;
    }

    // Final answer panel
    const showFinalAns = (state.state === "final_clue");
    const fa = $("final_answer_panel");
    if (showFinalAns) {
      fa.classList.remove("hidden");
      if (!finalAnswerSubmitted) {
        $("final_answer_submit").disabled = false;
        $("final_answer_submit").textContent = "Submit";
      }
    } else {
      fa.classList.add("hidden");
      if (state.state === "final_judge" || state.state === "end") {
        finalAnswerSubmitted = false;
      }
    }

    // Status line
    setStatus(statusLabel());

    // Player bar
    const pb = $("player_bar");
    pb.innerHTML = "";
    state.players.forEach(p => {
      const d = document.createElement("div");
      d.className = "mini";
      if (p.pid === state.controller_pid) d.classList.add("controller");
      if (state.winner_pids && state.winner_pids.includes(p.pid)) d.classList.add("winner");
      d.innerHTML = `<div>${esc(p.name)}</div><div class="sc">$${p.score}</div>`;
      pb.appendChild(d);
    });
  }

  function statusLabel() {
    if (!state) return "";
    switch (state.state) {
      case "welcome": return "Waiting for game to start…";
      case "round_intro":
        return state.round_index === 2 ? "Final Jeopardy coming up…"
          : (state.round_index === 1 ? "Double Jeopardy!" : "Jeopardy!");
      case "board": return state.is_controller
        ? "Your pick — host is choosing" : "Waiting for a clue…";
      case "dd_wager": return state.is_controller
        ? "Enter your Daily Double wager" : "Waiting on Daily Double wager…";
      case "clue":
        if (state.active_category) return state.active_category + " — $" + state.active_value;
        return "Clue incoming…";
      case "answering": return state.is_answering ? "ANSWER!" : "Someone buzzed in";
      case "final_category":
        return "Final: " + (state.final_category || "—") + " — place your wager";
      case "final_clue": return "Type your answer — time is ticking";
      case "final_judge": return state.final_judge_pid === state.pid
        ? "Reveal your answer" : "Waiting for judging…";
      case "end":
        if (state.winner_pids && state.winner_pids.includes(state.pid)) return "🏆 You won!";
        return "Game over";
      default: return "";
    }
  }

  function esc(s) {
    return String(s ?? "")
      .replaceAll("&", "&amp;").replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;").replaceAll('"', "&quot;");
  }
})();
