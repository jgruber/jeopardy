// Game editor — 6x5 boards + final + metadata + save/load/import/export.

(function () {
  const $ = (id) => document.getElementById(id);

  const MONIES = {
    single: [200, 400, 600, 800, 1000],
    double: [400, 800, 1200, 1600, 2000],
  };

  // Current in-memory game. .single/.double each have:
  //   categories: [6 strings], clues: {col,row,text,answer,dd}[]
  let game = emptyGame();
  let activeId = null;        // id of game currently loaded from server (null = new)
  let dirty = false;
  let drawerAt = null;        // {round, col, row} while open

  function emptyGame() {
    return {
      id: "", name: "", author: "", date: "", comments: "",
      single: { categories: ["","","","","",""], clues: [] },
      double: { categories: ["","","","","",""], clues: [] },
      final: { category: "", text: "", answer: "" },
    };
  }

  // ----- Dirty tracking -----
  function markDirty() {
    if (!dirty) { dirty = true; $("dirty_chip").hidden = false; }
  }
  function markClean() {
    dirty = false; $("dirty_chip").hidden = true;
  }
  window.addEventListener("beforeunload", (e) => {
    if (dirty) { e.preventDefault(); e.returnValue = ""; }
  });

  function status(msg, kind) {
    const el = $("status_bar");
    el.textContent = msg || "";
    el.classList.remove("ok", "err");
    if (kind) el.classList.add(kind);
  }

  // ----- Rendering -----
  function render() {
    $("game_id").value = game.id || "";
    $("name").value = game.name || "";
    $("author").value = game.author || "";
    $("date").value = game.date || "";
    $("comments").value = game.comments || "";
    $("final_cat").value = game.final.category || "";
    $("final_text").value = game.final.text || "";
    $("final_answer").value = game.final.answer || "";
    renderBoard("single");
    renderBoard("double");
    $("export_btn").disabled = !activeId;
    $("delete_btn").disabled = !activeId;
  }

  // ----- Confirm modal -----
  // Returns a promise resolving to true/false. Replaces window.confirm so the
  // "Are you sure" prompt is styled and doesn't get blocked on mobile.
  function confirmModal({ title, body, okLabel = "Delete", danger = true }) {
    return new Promise(resolve => {
      $("confirm_title").textContent = title || "Are you sure?";
      $("confirm_body").textContent = body || "";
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

  async function deleteById(id, { fromMainBar } = {}) {
    const ok = await confirmModal({
      title: `Delete “${id}”?`,
      body: "This can't be undone. The game's JSON file on the server will be removed. Any host screen that already loaded it keeps the copy in memory, so a game in progress isn't interrupted.",
      okLabel: "Delete game",
    });
    if (!ok) return;
    try {
      const r = await fetch(`/api/games/${encodeURIComponent(id)}`, { method: "DELETE" });
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.detail || "delete failed");
      if (activeId === id || fromMainBar) {
        game = emptyGame();
        activeId = null;
        markClean();
        render();
      }
      await refreshList();
      highlightActive();
      status(`Deleted ${id}.`, "ok");
    } catch (e) {
      status("Error: " + e.message, "err");
    }
  }

  function renderBoard(round) {
    const container = document.querySelector(`.board[data-round="${round}"]`);
    container.innerHTML = "";
    // Category header row — the <input> fills the whole cell and a click
    // anywhere in the header wrapper focuses the input (so users don't have
    // to hunt for the text cursor).
    for (let col = 0; col < 6; col++) {
      const h = document.createElement("div");
      h.className = "head";
      h.title = "Click to edit the category name";
      const inp = document.createElement("input");
      inp.maxLength = 64;
      inp.value = game[round].categories[col] || "";
      inp.placeholder = "Click to name…";
      inp.setAttribute("aria-label", `Category ${col + 1} name`);
      inp.addEventListener("input", () => {
        game[round].categories[col] = inp.value;
        markDirty();
      });
      // Also bubble the clue previews' shown category text when a cell is
      // rendered — but the clue cells pick cat names on render, so just
      // re-render the board after typing. Debounce lightly via blur so the
      // whole-board repaint doesn't fight the user's typing.
      inp.addEventListener("blur", () => renderBoard(round));
      h.appendChild(inp);
      h.addEventListener("click", (e) => {
        if (e.target !== inp) inp.focus();
      });
      container.appendChild(h);
    }
    // Clue rows: row 0 is $200, row 4 is $1000 (single)
    for (let row = 0; row < 5; row++) {
      for (let col = 0; col < 6; col++) {
        const clue = findClue(round, col, row);
        const cell = document.createElement("div");
        cell.className = "cell";
        cell.dataset.round = round;
        cell.dataset.col = col;
        cell.dataset.row = row;
        if (clue && clue.dd) cell.classList.add("dd");
        if (clue && (clue.text || clue.answer)) {
          cell.classList.add("filled");
          cell.innerHTML = `
            <div class="val">$${MONIES[round][row]}</div>
            <div class="preview">${esc(clue.text || clue.answer || "")}</div>`;
        } else {
          cell.textContent = `$${MONIES[round][row]}`;
        }
        cell.addEventListener("click", () => openDrawer(round, col, row));
        container.appendChild(cell);
      }
    }
  }

  function findClue(round, col, row) {
    return game[round].clues.find(c => c.col === col && c.row === row) || null;
  }

  function setClue(round, col, row, update) {
    const i = game[round].clues.findIndex(c => c.col === col && c.row === row);
    const current = i >= 0 ? game[round].clues[i] : { col, row, text:"", answer:"", dd:false };
    const next = Object.assign({}, current, update);
    if (!next.text && !next.answer) {
      // Removing the clue entirely (keep DD-only entries so toggles stick? No — if there's no content, drop it.)
      if (i >= 0) game[round].clues.splice(i, 1);
    } else {
      if (i >= 0) game[round].clues[i] = next;
      else game[round].clues.push(next);
    }
  }

  // ----- Drawer -----
  function openDrawer(round, col, row) {
    const clue = findClue(round, col, row) || { text:"", answer:"", dd:false };
    drawerAt = { round, col, row };
    $("drawer_title").textContent =
      `${round === "single" ? "Jeopardy" : "Double Jeopardy"} · ` +
      `${game[round].categories[col] || "Category " + (col+1)} · $${MONIES[round][row]}`;
    $("drawer_text").value = clue.text || "";
    $("drawer_answer").value = clue.answer || "";
    $("drawer_dd").checked = !!clue.dd;
    $("clue_drawer").classList.remove("hidden");
    setTimeout(() => $("drawer_text").focus(), 0);
  }
  function closeDrawer() {
    drawerAt = null;
    $("clue_drawer").classList.add("hidden");
  }
  $("drawer_close").addEventListener("click", closeDrawer);
  $("drawer_save").addEventListener("click", () => {
    if (!drawerAt) return closeDrawer();
    const { round, col, row } = drawerAt;
    setClue(round, col, row, {
      text: $("drawer_text").value.trim(),
      answer: $("drawer_answer").value.trim(),
      dd: $("drawer_dd").checked,
    });
    markDirty();
    renderBoard(round);
    closeDrawer();
  });
  $("drawer_clear").addEventListener("click", () => {
    $("drawer_text").value = "";
    $("drawer_answer").value = "";
    $("drawer_dd").checked = false;
  });
  // Click on backdrop closes
  $("clue_drawer").addEventListener("click", (e) => {
    if (e.target.id === "clue_drawer") closeDrawer();
  });
  // Escape also closes
  window.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !$("clue_drawer").classList.contains("hidden")) {
      closeDrawer();
    }
  });

  // ----- Metadata -----
  ["name","author","date","comments"].forEach(k => {
    $(k).addEventListener("input", () => { game[k] = $(k).value; markDirty(); });
  });
  $("game_id").addEventListener("input", () => { game.id = $("game_id").value; markDirty(); });
  ["final_cat","final_text","final_answer"].forEach(k => {
    const prop = k === "final_cat" ? "category" : k.replace("final_","");
    $(k).addEventListener("input", () => { game.final[prop] = $(k).value; markDirty(); });
  });

  // ----- Save / New / Delete -----
  $("save_btn").addEventListener("click", save);
  $("delete_btn").addEventListener("click", () => {
    if (!activeId) return;
    deleteById(activeId, { fromMainBar: true });
  });
  $("new_btn").addEventListener("click", async () => {
    if (dirty && !(await modalConfirm("Discard unsaved changes?", { title: "Unsaved changes", okText: "Discard", danger: true }))) return;
    game = emptyGame();
    activeId = null;
    markClean();
    render();
    highlightActive();
    status("New game. Fill it in and give it an ID to save.", "");
  });

  async function save() {
    const gid = ($("game_id").value || "").trim();
    if (!gid) {
      status("Set a game ID first.", "err");
      $("game_id").focus();
      return;
    }
    // Light client-side check: 1-6 digits is reserved for J-Archive.
    if (/^\d{1,6}$/.test(gid)) {
      status("IDs that are 1–6 digits are reserved for J-Archive. Use letters or more digits.", "err");
      $("game_id").focus();
      return;
    }
    if (!/^[A-Za-z0-9_-]{1,32}$/.test(gid)) {
      status("ID may only have letters, digits, dashes and underscores (max 32 chars).", "err");
      $("game_id").focus();
      return;
    }
    status("Saving…");
    try {
      const r = await fetch(`/api/games/${encodeURIComponent(gid)}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(game),
      });
      const j = await r.json();
      if (!r.ok) throw new Error(j.detail || "save failed");
      activeId = gid;
      markClean();
      status(`Saved as ${gid}.`, "ok");
      await refreshList();
      highlightActive();
    } catch (e) {
      status("Error: " + e.message, "err");
    }
  }

  // ----- Load -----
  async function loadGame(gid) {
    if (dirty && !(await modalConfirm("Discard unsaved changes?", { title: "Unsaved changes", okText: "Discard", danger: true }))) return;
    status("Loading " + gid + "…");
    try {
      const r = await fetch(`/api/games/${encodeURIComponent(gid)}`);
      const j = await r.json();
      if (!r.ok) throw new Error(j.detail || "load failed");
      game = Object.assign(emptyGame(), {
        id: j.id || gid,
        name: j.name || "",
        author: j.author || "",
        date: j.date || "",
        comments: j.comments || "",
        single: {
          categories: (j.single && j.single.categories) || ["","","","","",""],
          clues: (j.single && j.single.clues) || [],
        },
        double: {
          categories: (j.double && j.double.categories) || ["","","","","",""],
          clues: (j.double && j.double.clues) || [],
        },
        final: {
          category: (j.final && j.final.category) || "",
          text: (j.final && j.final.text) || "",
          answer: (j.final && j.final.answer) || "",
        },
      });
      activeId = gid;
      markClean();
      render();
      status(`Loaded ${gid}.`, "ok");
      highlightActive();
    } catch (e) {
      status("Error: " + e.message, "err");
    }
  }

  // ----- Games list -----
  async function refreshList() {
    try {
      const r = await fetch("/api/games");
      const j = await r.json();
      renderList(j.games || []);
    } catch (e) {
      $("games_ul").innerHTML = `<li class="muted">Error: ${esc(e.message)}</li>`;
    }
  }

  function renderList(items) {
    const ul = $("games_ul");
    ul.innerHTML = "";
    if (!items.length) {
      ul.innerHTML = '<li class="muted">No custom games yet.</li>';
      return;
    }
    items.sort((a, b) => a.id.localeCompare(b.id));
    items.forEach(it => {
      const li = document.createElement("li");
      li.dataset.id = it.id;
      const complete = it.single_filled === 30 && it.double_filled === 30 && it.has_final;
      const badge = complete ? "" : ' <span class="draft-badge">Draft</span>';
      li.innerHTML = `
        <div class="gname">${esc(it.name || it.id)}${badge}</div>
        <div class="gid">${esc(it.id)}</div>
        <div class="gmeta">
          ${it.single_filled}/30 single · ${it.double_filled}/30 double ·
          ${it.has_final ? "Final ✓" : "no Final"}
        </div>
        <button class="gdel" title="Delete" aria-label="Delete">✕</button>`;
      li.addEventListener("click", (e) => {
        if (e.target.classList.contains("gdel")) return;
        loadGame(it.id);
      });
      li.querySelector(".gdel").addEventListener("click", (e) => {
        e.stopPropagation();
        deleteById(it.id);
      });
      ul.appendChild(li);
    });
    highlightActive();
  }

  function highlightActive() {
    document.querySelectorAll("#games_ul li").forEach(li => {
      li.classList.toggle("active", li.dataset.id && li.dataset.id === activeId);
    });
  }

  // ----- Export / Import -----
  $("export_btn").addEventListener("click", () => {
    if (!activeId) return;
    window.open(`/api/games/${encodeURIComponent(activeId)}/export`, "_blank");
  });

  $("import_btn").addEventListener("click", () => $("import_file").click());
  $("import_file").addEventListener("change", async () => {
    const f = $("import_file").files[0];
    if (!f) return;
    try {
      const text = await f.text();
      const doc = JSON.parse(text);
      let gid = (doc.id || "").trim();
      if (!gid) {
        gid = await modalPrompt("Give this imported game an ID:", {
          title: "Import game",
          defaultValue: f.name.replace(/\.json$/i, ""),
          okText: "Import",
        });
        if (!gid) return;
      }
      let overwrite = false;
      const probe = await fetch(`/api/games/${encodeURIComponent(gid)}`);
      if (probe.ok) {
        if (!(await modalConfirm(`A game '${gid}' already exists. Overwrite it?`, { title: "Overwrite?", okText: "Overwrite", danger: true }))) return;
        overwrite = true;
      }
      const r = await fetch("/api/games/import", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ doc, id: gid, overwrite }),
      });
      const j = await r.json();
      if (!r.ok) throw new Error(j.detail || "import failed");
      status(`Imported ${j.game.id}.`, "ok");
      $("import_file").value = "";
      await refreshList();
      loadGame(j.game.id);
    } catch (e) {
      status("Import error: " + e.message, "err");
    }
  });

  function esc(s) {
    return String(s ?? "")
      .replaceAll("&","&amp;").replaceAll("<","&lt;")
      .replaceAll(">","&gt;").replaceAll('"',"&quot;");
  }

  // ----- Boot -----
  render();
  refreshList();
})();
