// Lobby — pick a room, enter its passphrase, land on /r?room=…

(function () {
  const $ = (id) => document.getElementById(id);
  let pendingJoin = null;   // {code, name} while modal is open

  async function refresh() {
    try {
      const r = await fetch("/api/rooms");
      if (!r.ok) throw new Error("HTTP " + r.status);
      const j = await r.json();
      renderRooms(j.rooms || [], j.default);
    } catch (e) {
      $("room_list").innerHTML = `<li class="muted">Error: ${esc(e.message)}</li>`;
    }
  }

  function renderRooms(rooms, defaultCode) {
    const ul = $("room_list");
    ul.innerHTML = "";
    if (!rooms.length) {
      ul.innerHTML = '<li class="muted">No rooms yet — create one below.</li>';
      return;
    }
    rooms.sort((a, b) => a.code.localeCompare(b.code));
    rooms.forEach(r => {
      const li = document.createElement("li");
      if (r.code === defaultCode) li.classList.add("default");
      li.innerHTML = `
        <div class="r-info">
          <div>
            <span class="rname">${esc(r.name)}</span>
            <span class="rcode">${esc(r.code)}</span>
            ${r.code === defaultCode ? '<span class="rchip default">Default</span>' : ""}
          </div>
          <div class="rmeta">${labelFor(r)}</div>
        </div>
        <button class="join-btn primary">Join →</button>`;
      li.querySelector(".join-btn").addEventListener("click", () => openJoin(r));
      ul.appendChild(li);
    });
  }

  function labelFor(r) {
    const map = {
      welcome: "Open — no game started",
      round_intro: "Between rounds",
      board: "Round " + ((r.round_index || 0) + 1),
      clue: "In a clue",
      answering: "Judging",
      dd_wager: "Daily Double",
      final_category: "Final — wagering",
      final_clue: "Final — answering",
      final_judge: "Final — judging",
      end: "Game over",
    };
    const state = map[r.state] || r.state || "—";
    const players = r.players_connected || 0;
    return `${state} · ${players} player${players === 1 ? "" : "s"} connected`;
  }

  // ---- Join flow ----
  function openJoin(r) {
    pendingJoin = { code: r.code, name: r.name };
    $("join_title").textContent = `Join “${r.name}”`;
    $("join_status").textContent = "";
    $("join_pass").value = "";
    $("join_modal").classList.remove("hidden");
    setTimeout(() => $("join_pass").focus(), 0);
  }
  function closeJoin() {
    pendingJoin = null;
    $("join_modal").classList.add("hidden");
  }
  $("join_cancel").addEventListener("click", closeJoin);
  $("join_modal").addEventListener("click", (e) => {
    if (e.target.id === "join_modal") closeJoin();
  });
  window.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !$("join_modal").classList.contains("hidden")) closeJoin();
  });

  $("join_form").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!pendingJoin) return;
    const pass = $("join_pass").value;
    if (!pass) { $("join_status").textContent = "Passphrase required."; return; }
    $("join_status").textContent = "Checking…";
    try {
      const r = await fetch(`/api/rooms/${encodeURIComponent(pendingJoin.code)}/check`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ passphrase: pass }),
      });
      const j = await r.json();
      if (!r.ok) throw new Error(j.detail || "check failed");
      // Cache the passphrase for THIS tab so the room-home page + any
      // later host visit from the same browser doesn't re-prompt.
      sessionStorage.setItem(`jp_pass__${pendingJoin.code}`, pass);
      // Forward it to /r so the three URLs + QR codes on the room-home
      // page carry it — players scanning the QR skip re-entering it,
      // and the Host URL opens straight into the control panel. replace()
      // so the lobby doesn't sit in Back history for a transient form
      // submit — Back from the room home lands on the browser's prior
      // page, not a stale join form.
      location.replace(`/r?room=${encodeURIComponent(pendingJoin.code)}`
                    + `&pass=${encodeURIComponent(pass)}`);
    } catch (e) {
      $("join_status").textContent = e.message;
    }
  });

  // ---- Create flow ----
  $("create_form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const code = $("code").value.trim().toUpperCase().replace(/[^A-Z0-9-]/g, "");
    const name = $("name").value.trim();
    const passphrase = $("passphrase").value;
    $("create_status").textContent = "Creating…";
    try {
      const r = await fetch("/api/rooms", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ code, name, passphrase }),
      });
      const j = await r.json();
      if (!r.ok) throw new Error(j.detail || "create failed");
      sessionStorage.setItem(`jp_pass__${j.code}`, passphrase);
      location.replace(`/r?room=${encodeURIComponent(j.code)}`
                    + `&pass=${encodeURIComponent(passphrase)}`);
    } catch (e) {
      $("create_status").textContent = "Error: " + e.message;
    }
  });

  function esc(s) {
    return String(s ?? "")
      .replaceAll("&","&amp;").replaceAll("<","&lt;")
      .replaceAll(">","&gt;").replaceAll('"',"&quot;");
  }

  refresh();
  setInterval(refresh, 10_000);
})();
