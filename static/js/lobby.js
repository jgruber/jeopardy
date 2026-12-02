// Lobby — list rooms, create a room.

(function () {
  const $ = (id) => document.getElementById(id);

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
      ul.innerHTML = '<li class="muted">No rooms yet.</li>';
      return;
    }
    rooms.sort((a, b) => a.code.localeCompare(b.code));
    rooms.forEach(r => {
      const li = document.createElement("li");
      if (r.code === defaultCode) li.classList.add("default");
      const state = labelFor(r);
      li.innerHTML = `
        <div class="r-top">
          <div>
            <span class="rname">${esc(r.name)}</span>
            <span class="rcode">${esc(r.code)}</span>
          </div>
          <span class="rchip${r.code === defaultCode ? " default" : ""}">${state}</span>
        </div>
        <div class="rmeta">
          ${r.players_connected}/${r.players_total || r.players_connected} player(s) connected
          ${r.has_game_loaded ? " · Game: " + esc(r.game_date || "loaded") : ""}
        </div>
        <div class="rlinks">
          <a class="main" href="/?room=${encodeURIComponent(r.code)}">Main screen</a>
          <a href="/host?room=${encodeURIComponent(r.code)}">Host</a>
          <a href="/play?room=${encodeURIComponent(r.code)}">Join as player</a>
        </div>`;
      ul.appendChild(li);
    });
  }

  function labelFor(r) {
    const map = {
      welcome: "Lobby",
      board: "Round " + ((r.round_index || 0) + 1),
      clue: "In a clue",
      answering: "Judging",
      dd_wager: "Daily Double",
      round_intro: "Between rounds",
      final_category: "Final — wagering",
      final_clue: "Final — answering",
      final_judge: "Final — judging",
      end: "Game over",
    };
    return map[r.state] || r.state || "—";
  }

  $("refresh_btn").addEventListener("click", refresh);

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
      $("create_status").textContent = "Created " + j.code + ".";
      $("code").value = ""; $("name").value = ""; $("passphrase").value = "";
      await refresh();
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
