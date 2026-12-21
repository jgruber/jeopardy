// Player (phone) controller.
//
// Protocol: Socket.IO + room-client. The passphrase is owned by
// room-client (localStorage), so the join form only asks for a name.
// On a successful `join` the server returns {pid, token, name} which
// we stash in sessionStorage so a refresh reconnects transparently.

(function () {
  const $ = (id) => document.getElementById(id);

  const JP = RoomClient.create({
    globalName:    'JP',
    storagePrefix: 'jp:pass:',
    defaultRoom:   'STUDIOB',
    accent:        '#fcbf49',
  });
  const ROOM = JP.room;

  const PID_KEY = `jp_pid__${ROOM}`;
  const TOK_KEY = `jp_token__${ROOM}`;
  const NAME_KEY = `jp_name__${ROOM}`;

  let pid = sessionStorage.getItem(PID_KEY);
  let token = sessionStorage.getItem(TOK_KEY);

  let state = null;
  let finalAnswerSubmitted = false;
  let wagerLockedState = null;
  let joined = false;

  // Single socket for both game protocol and lan-peer signaling.
  const sock = io();
  JP.socket = sock;
  let peer = null;

  sock.on("connect", () => {
    if (pid && token) {
      // Session on hand — reconnect without the join form.
      doJoin({ code: ROOM, role: "player", pid, token });
    }
    // Otherwise wait for the join form submit.
  });

  sock.on("state", (msg) => {
    if (!msg || !msg.snapshot) return;
    state = msg.snapshot;
    syncLanPeerMode(state);
    render();
  });

  sock.on("error", (msg) => {
    if (msg && msg.message) {
      // Non-fatal — surface in the status strip so the player sees
      // "Wager too high" / "Already buzzed" etc.
      setStatus("⚠ " + msg.message);
    }
  });

  sock.on("room_deleted", async () => {
    await modalAlert('Room "' + ROOM + '" was deleted.', { title: 'Room deleted', okText: 'OK' });
    window.location.replace("/");
  });

  function doJoin(payload) {
    sock.emit("join", payload, (reply) => {
      if (reply && reply.ok === false) {
        if (reply.error === "passphrase_required") {
          JP.setPassphrase("");
          JP.showLockedScreen("Wrong passphrase. Try again.");
        } else if (reply.error === "room_not_found") {
          modalAlert('Room "' + ROOM + '" does not exist.', { title: 'Room missing' })
            .then(() => window.location.replace("/"));
        } else if (reply.error === "bad_pid_or_token") {
          // Session expired; clear and show the name form.
          sessionStorage.removeItem(PID_KEY);
          sessionStorage.removeItem(TOK_KEY);
          pid = null; token = null;
          joined = false;
          $("play").classList.add("hidden");
          $("join").classList.remove("hidden");
          $("join_btn").disabled = false;
          $("join_status").textContent = "Session expired — rejoin";
        } else {
          $("join_status").textContent = "Error: " + reply.error;
          $("join_btn").disabled = false;
        }
        return;
      }
      // Success.
      pid = reply.pid;
      token = reply.token;
      sessionStorage.setItem(PID_KEY, pid);
      sessionStorage.setItem(TOK_KEY, token);
      sessionStorage.setItem(NAME_KEY, reply.name);
      joined = true;
      $("join").classList.add("hidden");
      $("play").classList.remove("hidden");
      openLanPeer();
    });
  }

  $("join_btn").addEventListener("click", () => {
    const name = $("name").value.trim();
    if (!name) { $("join_status").textContent = "Enter a name first"; return; }
    if (!JP.getPassphrase()) {
      // No passphrase in storage (fresh browser, no QR) — show the
      // locked-screen rather than failing silently. The overlay
      // reloads the page on submit, at which point getPassphrase()
      // is populated and the user clicks Join again.
      JP.showLockedScreen("Enter the room passphrase to join.");
      return;
    }
    $("join_btn").disabled = true;
    $("join_status").textContent = "Joining…";
    doJoin({ code: ROOM, role: "player", name, passphrase: JP.getPassphrase() });
  });

  // lan-peer player. Opened once we've been assigned a pid+token so
  // the server can map peer:buzzForward's fromSocketId back to a pid.
  function openLanPeer() {
    if (!window.LanPeer || peer) return;
    peer = LanPeer.player(sock, {
      mode: "prefer",
      fallbackEmit: (msg) => {
        // Prefer the game socket; worst case, nothing (the raw-WS
        // fallback this code used to have is gone now).
        if (msg && msg.type === "buzz" && sock && sock.connected) {
          sock.emit("player:buzz", {});
        }
      },
      onTransportChange: (t) => {
        // Advertise the current transport so the server can enforce
        // 'require' mode (refuse Socket.IO fallback buzzes when the
        // host demands LAN-routed solves).
        if (sock && sock.connected) sock.emit("player:set_transport", { transport: t });
      },
    });
    peer.on("latency", (ms, meta) => {
      paintLatency(ms, meta && meta.transport);
      if (sock && sock.connected) sock.emit("player:set_latency", { oneWayMs: ms });
    });
  }

  function paintLatency(ms, transport) {
    const chip = document.getElementById("latencyChip");
    const val = document.getElementById("latencyValue");
    if (!chip || !val) return;
    if (ms == null) {
      chip.className = "latency-chip unknown";
      val.textContent = "…";
      return;
    }
    const cls = ms >= 150 ? "bad" : (ms >= 60 ? "warn" : "");
    chip.className = "latency-chip" + (cls ? " " + cls : "");
    val.textContent = ms + " ms · " + (transport === "rtc" ? "LAN" : "WAN");
  }

  // Keep lan-peer's internal mode in step with the host's choice.
  function syncLanPeerMode(s) {
    if (!peer || !s || !s.lan_peer_mode) return;
    if (peer.mode !== s.lan_peer_mode) peer.setMode(s.lan_peer_mode);
  }

  function send(event, data) {
    if (sock && sock.connected) sock.emit(event, data || {});
  }

  function setStatus(txt) { $("status").textContent = txt || ""; }

  // Buzzer. Keep a very fast local gate so double-taps don't stall.
  const buzzer = $("buzzer");
  function doBuzz() {
    if (!state || !state.can_buzz || buzzer.classList.contains("buzzed")) return;
    buzzer.classList.add("buzzed");
    // Preferred path: lan-peer. It'll use the LAN WebRTC data channel to
    // the board if one is open, else fall back via its fallbackEmit
    // (player:buzz Socket.IO event). If lan-peer never loaded, go
    // straight to Socket.IO.
    if (peer) peer.send({ type: "buzz" });
    else send("player:buzz", {});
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
      send("player:dd_wager", { wager: val });
    } else if (state.state === "final_category") {
      send("player:final_wager", { wager: val });
      wagerLockedState = "final_category";
    }
  });

  let finalAnswerTimer = null;
  function pushFinalAnswer() {
    const v = $("final_answer_input").value || "";
    send("player:final_answer", { answer: v });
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

  // Prefill the name input from the last successful join.
  $("name").value = sessionStorage.getItem(NAME_KEY) || "";

  // End-of-game exit button (visibility toggled inside render()).
  const endExit = $("end_exit");
  if (endExit) endExit.addEventListener("click", () => window.location.replace("/"));

  // Pencil icon next to your name: rename without losing score / buzz state.
  const editNameBtn = $("edit_name_btn");
  if (editNameBtn) editNameBtn.addEventListener("click", async () => {
    const current = state.name || "";
    const next = await modalPrompt("Change your name", {
      defaultValue: current, okText: "Save", placeholder: "Your name", allowEmpty: true,
    });
    if (next == null) return;
    const trimmed = String(next).trim().slice(0, 20);
    if (!trimmed) return;
    if (sock && sock.connected) sock.emit("player:rename", { name: trimmed });
    sessionStorage.setItem(NAME_KEY, trimmed);
  });

  function render() {
    $("my_name").textContent = state.name;
    $("my_score").textContent = state.score;

    // End-of-game panel: show on the "end" state, hide the buzzer so the
    // dead BUZZ button doesn't sit there inviting a tap.
    const endPanel = $("end_actions");
    const isEnd = state.state === "end";
    if (endPanel) endPanel.classList.toggle("hidden", !isEnd);
    buzzer.style.display = isEnd ? "none" : "";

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

    // Collapse the giant buzzer during the Final sequence so the status
    // line + answer input fit above the soft keyboard on phones.
    const isFinalMode = state.state === "final_category"
      || state.state === "final_clue"
      || state.state === "final_judge";
    document.body.classList.toggle("final-mode", isFinalMode);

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
