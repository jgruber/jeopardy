# JParty-Web

A web rewrite of [stuartthomas25/JParty](https://github.com/stuartthomas25/JParty).
The original is a PyQt6 desktop app with a tornado WebSocket server for phone
buzzers; this version drops the desktop UI and ships one Python server
(FastAPI + Uvicorn) that renders both the host page (the TV / big screen,
keyboard-driven) and the player page (phone buzzers) in a browser.

## Features kept

* **J-Archive** loading by numeric game ID (1–6 digits) — with Internet
  Archive Wayback fallback when j-archive.com is down or the page was
  pulled.
* **Random J-Archive** picker from the homepage splash link.
* **Built-in game editor** at `/editor` — point-and-click builder for
  your own 6×5 Jeopardy / Double Jeopardy boards plus Final Jeopardy;
  JSON import and export; "Draft" badge + save-in-progress flow for
  partial games; styled "Are you sure?" delete confirmation. Games are
  stored as plain JSON files under `./data/games/` (mounted as a Docker
  volume so they survive container rebuilds). Custom game IDs can mix
  letters, digits, dashes and underscores — anything that isn't a pure
  1–6 digit number (reserved for J-Archive routing).
* **MCP endpoint** at `/mcp/` for AI agents. Exposes
  `explain_schema`, `list_games`, `get_game`, `save_game`, and
  `delete_game` via the Model Context Protocol (Streamable HTTP
  transport). Gated by an API key that's generated on first boot and
  persisted at `./data/mcp_api_key`; the key is printed to stdout every
  time the server starts. See `/api-docs` on the running server for the
  full reference.
* **Admin dashboard** at `/admin` — gated by `JPARTY_ADMIN_PASSWORD`
  (defaults to `jeopardy` if unset). Lets an operator create rooms,
  rename them, rotate per-room passphrases, force-delete rooms,
  reveal the live MCP API key, and see every player connected to
  every room in real time. There's an **Admin** link in the lobby
  top bar and on each room's home page.
* **Randomized Daily Doubles** — the engine re-rolls DD positions
  at every game start (1 in Single, 2 in Double) on random cells with
  real clue content.
* **Daily Doubles** with wager entry on the controller's phone.
* **Final Jeopardy** with wagering, typed answers, timer, and judging in
  ascending-score order.
* **Sounds**: theme, Daily Double sting, applause, stumped, Final music —
  the original clips from upstream `jparty/data/` ship with this repo
  in `static/sounds/`, transcoded to MP3 to keep the repo small. Delete
  any file to swap in a synthesized Web Audio placeholder, or replace
  any file to use your own clip.
* **Lowest-score starts each round / after a correct answer** rules.
* Host adjudicates with keyboard: `Space` = advance, `←` = correct,
  `→` = incorrect, `Esc` = restart. Manual ±100 score buttons on each
  player card.

## Install (local Python)

```bash
cd /data/project/jeopardy
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

## Run (local Python)

```bash
python run.py                 # LAN-bound on :8000
python run.py --port 9000     # pick a port
python run.py --reload        # dev auto-reload
```

## Run with Docker

```bash
docker build -t jparty-web .
docker run --rm --network host jparty-web
```

Or with Compose:

```bash
docker compose up -d        # host networking (phones can reach the LAN IP)
docker compose logs -f
docker compose down
```

The compose file uses `network_mode: host` so the QR code on the host page
points at the host machine's real LAN IP and phones on the same Wi-Fi can
connect. Swap to bridged networking by commenting `network_mode` out and
uncommenting the `ports:` block — if you do, the auto-detected QR URL still
works as long as you hit the server from the LAN IP in the first place.

Replace the `.mp3` files in `./static/sounds/` to use your own clips
(mounted read-only into the container).

## Three screens, many rooms

One server hosts many concurrent games. Every page takes a `?room=CODE`
query parameter and defaults to `STUDIOB` ("Studio B") with passphrase
`jeopardy` when no code is given.

- **`http://<server>/?room=CODE`** — **Main screen** (TV / shared display).
  Shows the board, the current clue text, player scores, and the join-QR
  pre-game. Read-only: never shows answers, has no controls, and no
  passphrase needed to open.
- **`http://<server>/host?room=CODE`** — **Host control** (requires the
  room passphrase). Load a game, pick clues, see Q+A side-by-side, judge
  Correct / Wrong, ±100/±1000 score adjust, restart.
- **`http://<server>/play?room=CODE`** — **Player** (phones; requires
  the room passphrase on join). Buzzer, Daily Double / Final wagers,
  typed Final answers.
- **`http://<server>/rooms`** — **Lobby**. Lists live rooms with
  status, lets anyone create a new room (code + display name +
  passphrase).
- **`http://<server>/editor`** — **Game editor**. Build your own
  Jeopardy games (6×5 boards + Final), save them under an ID of your
  choice, and load them from the host page by that ID. Import/export as
  JSON. Games are server-wide and reusable from any room.
- **`http://<server>/api-docs`** — **REST + MCP API docs**. The exact
  JSON schema, endpoints, example `curl` commands, and the MCP
  bearer-key flow. Open this when you want to automate or when an agent
  needs to understand the game format.
- **`http://<server>/mcp/`** (trailing slash required) — **MCP
  endpoint** for AI agents. Needs `Authorization: Bearer <key>`;
  the key is printed to stdout on every server start and persists in
  `./data/mcp_api_key`. Rotate by deleting the file and restarting.

The default room is always available; others are created on demand via
the lobby and garbage-collected after 24 hours of no sockets.

## Flow

1. **Host** opens `/host`, pastes a J-Archive game ID (e.g. `7000`) or
   a custom game ID previously built in `/editor`, clicks Load. Or
   Random J-Archive.
2. The **main screen** at `/` is open on the TV; players scan the QR,
   enter a name on `/play`, and show up in the lobby.
3. Host clicks **Start game**.
4. On the host screen, tap a dollar value on the picker to open the clue.
   The clue text appears on the main screen; the host screen shows the
   **question + the answer** so the host can judge. A 10-second timer
   auto-starts.
5. First player to buzz in gets the ✓/✗ call on the host. ✗ reopens
   buzzers with the **remaining** time (not a fresh 10s). If the timer
   expires with no one in, the answer flashes briefly on the host screen
   and the game auto-advances to the next pick.
6. Daily Doubles: controller wagers on their phone; host judges.
7. Final Jeopardy: category reveals, all players wager on their phones,
   host hits Reveal, players type answers against a 30s timer, then the
   host reveals each player in ascending score order.

Host keyboard shortcuts: `←` correct · `→` wrong · `Space` advance.

## File layout

```
run.py                 # uvicorn entry point
server/
  main.py              # FastAPI app, HTTP + WebSocket routes, QR
  game.py              # Game state machine (ported from jparty/game.py)
  rooms.py             # Multi-room registry
  retrieve.py          # J-Archive + Wayback loaders + GameData types
  games_store.py       # On-disk JSON store for editor-built games
  constants.py         # MONIES, timing
templates/
  board.html           # main TV screen
  host.html            # host control
  player.html          # phone page
  lobby.html           # /rooms page
  editor.html          # /editor page
static/
  css/*.css
  js/board.js, host.js, player.js, lobby.js, editor.js, sounds.js
  sounds/              # MP3s transcoded from upstream jparty/data/*.wav
data/
  games/*.json         # Editor-built games (mounted as a Docker volume)
```

## Notes

* **Many concurrent games** — rooms are first-class; the default room
  `STUDIOB` ("Studio B") boots automatically and the lobby at `/rooms`
  creates more on demand.
* **Passphrase gate** — host and player join each need the room's
  passphrase; the main TV display does not. No account system.
* **J-Archive HTML** may change; the parser follows the layout used by
  `jparty/retrieve.py` and will fall through to the Wayback Machine on
  HTTP failure.
* **Custom-game ID rules** — `[A-Za-z0-9_-]{1,32}` and NOT a pure 1–6
  digit number (those are reserved for J-Archive routing). The editor
  enforces this both client- and server-side.
* **Data dir** — `./data/games/` by default, overridable with
  `JPARTY_DATA_DIR`; the compose file bind-mounts it so edits survive
  rebuilds.
