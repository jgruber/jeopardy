// JParty admin dashboard. Separate from the normal passphrase gate —
// authenticates against JPARTY_ADMIN_PASSWORD, gets back an ephemeral
// bearer token, then lists rooms + players, and lets the admin create /
// edit / delete rooms and reveal the MCP API key.
(function () {
  const $ = (id) => document.getElementById(id);
  const TOKEN_KEY = "jp_admin_token";

  let token = sessionStorage.getItem(TOKEN_KEY) || "";
  let rooms = [];
  let refreshTimer = null;

  // ----- Login -----
  $("login_form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const pw = $("admin_pw").value;
    $("login_status").textContent = "Signing in…";
    try {
      const r = await fetch("/api/admin/login", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ password: pw }),
      });
      const j = await r.json();
      if (!r.ok) throw new Error(j.detail || "sign-in failed");
      token = j.token;
      sessionStorage.setItem(TOKEN_KEY, token);
      $("admin_pw").value = "";
      $("login_status").textContent = "";
      showDashboard();
    } catch (err) {
      $("login_status").textContent = err.message;
    }
  });

  $("logout_btn").addEventListener("click", () => {
    token = "";
    sessionStorage.removeItem(TOKEN_KEY);
    stopPolling();
    $("dashboard").classList.add("hidden");
    $("login_gate").classList.remove("hidden");
    $("logout_btn").hidden = true;
  });

  async function authed(path, opts = {}) {
    opts.headers = Object.assign({ "Content-Type": "application/json" },
                                 opts.headers || {},
                                 { "Authorization": `Bearer ${token}` });
    const r = await fetch(path, opts);
    if (r.status === 401) {
      // Token expired or server restarted
      sessionStorage.removeItem(TOKEN_KEY);
      token = "";
      stopPolling();
      $("dashboard").classList.add("hidden");
      $("login_gate").classList.remove("hidden");
      $("login_status").textContent = "Session expired — sign in again.";
      throw new Error("unauthorized");
    }
    return r;
  }

  function showDashboard() {
    $("login_gate").classList.add("hidden");
    $("dashboard").classList.remove("hidden");
    $("logout_btn").hidden = false;
    refreshRooms();
    startPolling();
  }

  function startPolling() {
    stopPolling();
    refreshTimer = setInterval(refreshRooms, 5000);
  }
  function stopPolling() {
    if (refreshTimer) { clearInterval(refreshTimer); refreshTimer = null; }
  }

  // ----- Rooms list -----
  $("refresh_btn").addEventListener("click", refreshRooms);

  async function refreshRooms() {
    try {
      const r = await authed("/api/admin/rooms");
      const j = await r.json();
      if (!r.ok) throw new Error(j.detail || "list failed");
      rooms = j.rooms || [];
      renderRooms();
    } catch (e) {
      if (e.message !== "unauthorized") {
        $("rooms_wrap").innerHTML = `<p class="muted">Error: ${esc(e.message)}</p>`;
      }
    }
  }

  function renderRooms() {
    const wrap = $("rooms_wrap");
    if (rooms.length === 0) {
      wrap.innerHTML = `<p class="muted">No rooms. Create one above.</p>`;
      return;
    }
    const rowsHtml = rooms.map(r => {
      const defChip = r.is_default ? `<span class="chip gold">default</span>` : "";
      const gameChip = r.has_game_loaded
        ? `<span class="chip">game ${esc(r.game_id || "?")}</span>`
        : `<span class="chip muted">no game</span>`;
      const stateChip = `<span class="chip">${esc(r.state)}</span>`;
      const players = r.players && r.players.length
        ? r.players.map(p => {
            const dot = p.connected ? "●" : "○";
            const cls = p.connected ? "p-on" : "p-off";
            return `<span class="player ${cls}">${dot} ${esc(p.name)}</span>`;
          }).join("")
        : `<span class="muted small">no players</span>`;
      return `
        <div class="room-row">
          <div class="room-head">
            <div class="room-code">${esc(r.code)} <span class="room-name">· ${esc(r.name)}</span></div>
            <div class="room-chips">${defChip}${stateChip}${gameChip}</div>
          </div>
          <div class="room-meta">
            <span>Passphrase:
              <code class="pass-cell" data-pass="${esc(r.passphrase)}">••••••</code>
              <button class="btn ghost small reveal-btn" data-code="${esc(r.code)}">Reveal</button>
              <button class="btn ghost small change-pass" data-code="${esc(r.code)}">Change</button>
            </span>
            <span>·</span>
            <span>${r.players_connected}/${r.players.length} connected</span>
            <span>·</span>
            <span>${r.socket_count} socket${r.socket_count === 1 ? "" : "s"}</span>
          </div>
          <div class="room-players">${players}</div>
          <div class="room-actions">
            <a class="btn ghost small" target="_blank"
               href="/r?room=${encodeURIComponent(r.code)}&pass=${encodeURIComponent(r.passphrase)}">Open room home ↗</a>
            <button class="btn danger small del-room"
                    data-code="${esc(r.code)}" data-name="${esc(r.name)}">Delete</button>
          </div>
        </div>
      `;
    }).join("");
    wrap.innerHTML = rowsHtml;

    // Wire per-row controls
    wrap.querySelectorAll(".reveal-btn").forEach(b => {
      b.addEventListener("click", (e) => {
        const btn = e.currentTarget;
        const code = btn.dataset.code;
        const cell = wrap.querySelector(`.room-row [data-pass][data-code="${code}"]`)
                 || btn.parentElement.querySelector(".pass-cell");
        if (!cell) return;
        const revealed = cell.textContent !== "••••••";
        cell.textContent = revealed ? "••••••" : cell.dataset.pass;
        btn.textContent = revealed ? "Reveal" : "Hide";
      });
    });
    wrap.querySelectorAll(".change-pass").forEach(b => {
      b.addEventListener("click", () => openPassModal(b.dataset.code));
    });
    wrap.querySelectorAll(".del-room").forEach(b => {
      b.addEventListener("click", () => openDelModal(b.dataset.code, b.dataset.name));
    });
  }

  // ----- Create room -----
  $("create_form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const code = $("c_code").value.trim().toUpperCase().replace(/[^A-Z0-9-]/g, "");
    const name = $("c_name").value.trim();
    const passphrase = $("c_pass").value;
    $("create_status").textContent = "Creating…";
    try {
      const r = await authed("/api/admin/rooms", {
        method: "POST",
        body: JSON.stringify({ code, name, passphrase }),
      });
      const j = await r.json();
      if (!r.ok) throw new Error(j.detail || "create failed");
      $("create_status").textContent = `Created ${j.code}.`;
      $("c_code").value = ""; $("c_name").value = ""; $("c_pass").value = "";
      refreshRooms();
    } catch (err) {
      $("create_status").textContent = "Error: " + err.message;
    }
  });

  // ----- Change passphrase modal -----
  let passModalCode = null;
  function openPassModal(code) {
    passModalCode = code;
    const r = rooms.find(x => x.code === code);
    $("pass_modal_target").textContent = r ? `${r.code} — ${r.name}` : code;
    $("new_pass").value = "";
    $("pass_modal_status").textContent = "";
    $("pass_modal").classList.remove("hidden");
    setTimeout(() => $("new_pass").focus(), 0);
  }
  function closePassModal() {
    passModalCode = null;
    $("pass_modal").classList.add("hidden");
  }
  $("pass_cancel").addEventListener("click", closePassModal);
  $("pass_form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const newPass = $("new_pass").value.trim();
    if (!newPass || !passModalCode) return;
    $("pass_modal_status").textContent = "Saving…";
    try {
      const r = await authed(`/api/admin/rooms/${encodeURIComponent(passModalCode)}`, {
        method: "PATCH",
        body: JSON.stringify({ passphrase: newPass }),
      });
      const j = await r.json();
      if (!r.ok) throw new Error(j.detail || "patch failed");
      closePassModal();
      refreshRooms();
    } catch (err) {
      $("pass_modal_status").textContent = "Error: " + err.message;
    }
  });

  // ----- Delete modal -----
  let delModalCode = null;
  function openDelModal(code, name) {
    delModalCode = code;
    const r = rooms.find(x => x.code === code);
    const warn = r && r.is_default
      ? " This is the default room; it will be re-seeded on the next server restart."
      : "";
    $("del_title").textContent = `Delete ${code}?`;
    $("del_body").textContent =
      `Permanently delete “${name}”. Every open host, board and player socket for this room will be kicked.${warn}`;
    $("del_modal").classList.remove("hidden");
  }
  function closeDelModal() {
    delModalCode = null;
    $("del_modal").classList.add("hidden");
  }
  $("del_cancel").addEventListener("click", closeDelModal);
  $("del_confirm").addEventListener("click", async () => {
    if (!delModalCode) return;
    try {
      const r = await authed(`/api/admin/rooms/${encodeURIComponent(delModalCode)}`, {
        method: "DELETE",
      });
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.detail || "delete failed");
      closeDelModal();
      refreshRooms();
    } catch (err) {
      $("del_body").textContent = "Error: " + err.message;
    }
  });

  // ----- MCP key reveal -----
  let mcpKey = null;
  $("mcp_reveal").addEventListener("click", async () => {
    if (mcpKey === null) {
      try {
        const r = await authed("/api/admin/mcp_key");
        const j = await r.json();
        if (!r.ok) throw new Error(j.detail || "fetch failed");
        mcpKey = j.key;
        $("mcp_key_box").textContent = mcpKey;
        $("mcp_reveal").textContent = "Hide";
        $("mcp_copy").hidden = false;
      } catch (err) {
        $("mcp_key_box").textContent = "Error: " + err.message;
      }
    } else {
      // Toggle
      if ($("mcp_key_box").textContent === "••••••••••••••••") {
        $("mcp_key_box").textContent = mcpKey;
        $("mcp_reveal").textContent = "Hide";
      } else {
        $("mcp_key_box").textContent = "••••••••••••••••";
        $("mcp_reveal").textContent = "Reveal";
      }
    }
  });
  $("mcp_copy").addEventListener("click", async () => {
    if (!mcpKey) return;
    try {
      await navigator.clipboard.writeText(mcpKey);
      $("mcp_copy_status").textContent = " Copied.";
      setTimeout(() => $("mcp_copy_status").textContent = "", 2000);
    } catch {
      $("mcp_copy_status").textContent = " Clipboard denied; select the key manually.";
    }
  });

  function esc(s) {
    return String(s ?? "")
      .replaceAll("&","&amp;").replaceAll("<","&lt;")
      .replaceAll(">","&gt;").replaceAll('"',"&quot;");
  }

  // Esc closes modals
  window.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    if (!$("pass_modal").classList.contains("hidden")) closePassModal();
    if (!$("del_modal").classList.contains("hidden")) closeDelModal();
  });

  // If we already have a token, try to use it right away.
  if (token) {
    showDashboard();
  }
})();
