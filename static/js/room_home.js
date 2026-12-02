// Room home — three QR blocks + live roster. Connects to the read-only
// board WebSocket for state updates (we only care about .players).

(function () {
  const $ = (id) => document.getElementById(id);
  const ROOM = (document.body.dataset.room || "").toUpperCase();

  let ws = null;

  function connect() {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    ws = new WebSocket(`${proto}://${location.host}/ws/board?room=${encodeURIComponent(ROOM)}`);
    ws.addEventListener("message", (ev) => {
      let msg; try { msg = JSON.parse(ev.data); } catch { return; }
      if (msg.type === "state" && msg.snapshot) renderRoster(msg.snapshot);
    });
    ws.addEventListener("close", (ev) => {
      if (ev.code === 4404) {
        $("status_bar").textContent = "This room no longer exists.";
        return;
      }
      $("status_bar").textContent = "Disconnected — retrying…";
      setTimeout(connect, 1500);
    });
    ws.addEventListener("open", () => { $("status_bar").textContent = ""; });
  }

  function renderRoster(snap) {
    const ul = $("roster_list");
    const players = snap.players || [];
    $("roster_count").textContent = `(${players.filter(p => p.connected).length})`;
    ul.innerHTML = "";
    if (!players.length) {
      ul.innerHTML = '<li class="muted">Nobody has joined yet.</li>';
      return;
    }
    players.forEach(p => {
      const li = document.createElement("li");
      if (!p.connected) li.classList.add("disc");
      li.textContent = p.name;
      ul.appendChild(li);
    });
  }

  connect();
})();
