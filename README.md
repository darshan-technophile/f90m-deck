# F90M Deck — a desk deck for the JioPhone F90M (KaiOS / GerdaOS)

**Turn a JioPhone F90M into a tiny desk display.** F90M Deck is a
keypad-first KaiOS app for the **Jio F90M** running **GerdaOS (Greda OS)**
plus a small **LAN companion server** for your PC. Drop a GIF on the PC
and it appears on the phone. Watch live PC stats (CPU, RAM, disk,
uptime). Share a todo list between PC and phone. Flip the phone into
landscape fullscreen — remotely, from the PC. Everything runs on your
local Wi-Fi: no cloud, no accounts, no build step.

> **Verified on real hardware.** F90M Deck runs on a physical Jio F90M
> with GerdaOS ported to it by the author — see
> [docs/PORTING.md](docs/PORTING.md) for the full flashing/porting
> guide (EDL, `boot.img` roulette, stock keylayout rescue, and why
> Wi-Fi died on the Nokia 8110 port). The deck was the reward at the
> end of the port.

**Repo:** https://github.com/darshan-technophile/f90m-deck
**Author:** [Darshan](https://github.com/darshan-technophile) ·
[@darsh.ml](https://www.instagram.com/darsh.ml/)

| GIF tab | Stats tab | Todo tab | Server URL |
| --- | --- | --- | --- |
| ![GIF tab](docs/screenshots/gif-tab.svg) | ![Stats tab](docs/screenshots/stats-tab.svg) | ![Todo tab](docs/screenshots/todo-tab.svg) | ![Server URL dialog](docs/screenshots/server-url-dialog.svg) |

| Fullscreen Stats | Fullscreen GIF | Fullscreen Todo |
| --- | --- | --- |
| ![Fullscreen Stats](docs/screenshots/fullscreen-stats.svg) | ![Fullscreen GIF](docs/screenshots/fullscreen-gif.svg) | ![Fullscreen Todo](docs/screenshots/fullscreen-todo.svg) |

![PC upload page — drop a GIF, edit todos, control the deck display](docs/screenshots/pc-upload-page.svg)

![PC display controls](docs/screenshots/pc-display-controls.svg)

*Screenshots are desktop browser previews at the phone's 240×320 /
320×240 canvas sizes, not photos of the F90M screen. The app itself is
verified working on the physical phone.*

---

## Features

**On the phone (`f90m-deck/`)** — QVGA 240×320, keypad-first, ES5-safe
JavaScript (Gecko 48 friendly), no frameworks, no external assets.

- Three tabs — `STATS`, `TODO`, `GIF` — cycled with `ArrowLeft` /
  `ArrowRight`; soft keys open the server URL dialog and trigger sync.
- **GIF tab:** polls for the latest GIF dropped from the PC (every 3 s,
  only while the tab is open), cache-busted so new drops appear without
  restarting. Local file preview fallback included.
- **Stats tab:** live CPU / RAM / disk / uptime cards from the PC,
  polled every 4 s only while visible. Open any single stat fullscreen.
- **Todo tab:** shared list, synced every 3 s; add and tick off tasks
  from the keypad.
- **Landscape fullscreen** for stats, todo and GIF — press `#` on the
  phone (CSS-rotated 320×240 canvas, since a packaged KaiOS app cannot
  force orientation).
- **Remote control:** the PC page can switch the phone between normal
  and fullscreen views; the phone follows within ~2 s and posts local
  changes back, so both sides stay in sync.

**On the PC (`server/server.py`)** — Python stdlib + `psutil`, one file.

- Drag-and-drop GIF upload page with live preview.
- Shared todo editing (add, tick, rename inline, delete).
- Deck display panel: eight buttons to flip the phone's fullscreen view.
- JSON API with CORS (`Access-Control-Allow-Origin: *`), atomic writes,
  `Cache-Control: no-store` on the GIF so the phone never shows a stale
  drop.

**Packaging (`scripts/package.sh`)** — builds both install formats:

- `dist/f90m-deck-gerdapkg.zip` — **the one to install on the phone**
  (GerdaPKG / OmniSD / Wallace Toolbox layout: `application.zip` +
  `metadata.json` + `update.webapp`).
- `dist/f90m-deck.zip` — plain WebIDE package (`manifest.webapp` at the
  ZIP root) for WebIDE / `gdeploy` sideloading.

## Quick start

Requirements: Python 3.8+ on the PC (tested on 3.10), a Jio F90M (or
compatible KaiOS 2.5 device) with a way to sideload packaged apps, and
both devices on the same Wi-Fi/LAN with TCP port 8080 reachable.

### 1. Start the companion server

```bash
python3 -m pip install -r server/requirements.txt
# or simply: pip install psutil
python3 server/server.py
```

The banner prints the LAN server URL, e.g. `http://192.168.1.50:8080`.
If the phone cannot reach it, allow the port through the PC firewall:

```bash
sudo ufw allow 8080/tcp                                    # Ubuntu / Debian
sudo firewall-cmd --add-port=8080/tcp --permanent          # Fedora
```

```powershell
New-NetFirewallRule -DisplayName "F90M Deck" -Direction Inbound -LocalPort 8080 -Protocol TCP -Action Allow
```

### 2. Install the app on the phone

```bash
bash scripts/package.sh
```

Copy **`dist/f90m-deck-gerdapkg.zip`** to the phone and open it in
GerdaPKG / the GerdaOS file manager. Do not use the plain
`dist/f90m-deck.zip` there — those installers reject it with a
**missing metadata file** error because it has no `metadata.json`.
The plain zip is for WebIDE sideloading instead.

### 3. Point the phone at the server

Launch **F90M Deck**, press **SoftLeft**, enter the LAN URL from the
server banner, and save. Then open `http://127.0.0.1:8080/` on the PC,
drop a GIF, and watch it land on the phone.

## Key map

| Key | Action |
| --- | --- |
| `ArrowLeft` / `ArrowRight` | Previous / next tab (also switches fullscreen views) |
| `ArrowUp` / `ArrowDown` | Move focus (stats cards, todos) |
| `Enter` | Contextual: refresh, add/toggle todo, reload GIF |
| SoftLeft | Server URL dialog |
| SoftRight | Sync the active tab now |
| `#` | Toggle landscape fullscreen |
| `Escape` | Exit fullscreen / close dialog (desktop) |

Desktop preview fallbacks: `F1`/`F2` or `[`/`]` for soft keys, `F` for
fullscreen, mouse clicks everywhere. The manifest sets
`"cursor": false` so the D-pad is not swallowed by KaiOS's emulated
cursor.

## API reference

| Route | What it does |
| --- | --- |
| `GET /` | PC page: GIF upload, shared todo, deck display controls |
| `POST /upload` | Save a GIF (multipart or raw `image/gif`, max 8 MB default) |
| `GET /latest.gif` | Current GIF, `Cache-Control: no-store` |
| `GET /api/latest` | GIF metadata JSON for polling (token busts the cache) |
| `GET /api/stats` | `{cpu, ram, disk, uptime}` via psutil |
| `GET /api/todos` | Shared todo list |
| `POST /api/todos` | Add a todo |
| `POST /api/todos/toggle` | Tick / untick a todo |
| `POST /api/todos/edit` | Rename a todo (PC page) |
| `POST /api/todos/delete` | Delete a todo (PC page) |
| `GET /api/display` | Current normal/fullscreen state + revision |
| `POST /api/display` | Switch the phone's display remotely |

Quick checks from the PC:

```bash
curl http://127.0.0.1:8080/api/stats
curl http://127.0.0.1:8080/api/todos
curl http://127.0.0.1:8080/api/latest
```

Server state lives beside `server.py` by default (`uploads/latest.gif`,
`uploads/latest.json`, `todos.json`, `display.json`) and survives
restarts; use `--data-dir` to move it, `--port` / `--host` /
`--max-upload-mb` to tune it.

## Packaging details

`bash scripts/package.sh` builds both archives from `f90m-deck/` and
verifies their layouts. The manual equivalent:

```bash
# 1) plain WebIDE package (manifest.webapp at the ZIP root)
cd f90m-deck
zip -r ../dist/f90m-deck.zip manifest.webapp index.html css js icons
cd ..

# 2) GerdaPKG / OmniSD wrapper around that package
mkdir -p /tmp/f90m-pack
cp dist/f90m-deck.zip /tmp/f90m-pack/application.zip
: > /tmp/f90m-pack/update.webapp
printf '{"version": 1, "manifestURL": "app://f90mdeck.local/manifest.webapp"}\n' > /tmp/f90m-pack/metadata.json
( cd /tmp/f90m-pack && zip -r /tmp/f90m-deck-gerdapkg.zip application.zip update.webapp metadata.json )
```

The wrapper's `metadata.json` declares the app origin
`app://f90mdeck.local/manifest.webapp`; keep using the same wrapper for
later builds so the installed app keeps its saved server URL. The
manifest uses `"type": "web"` — unprivileged, CORS-based, no
`systemXHR` — and the name `F90MDeck` fits JioStore's 8-character limit.

## Porting GerdaOS to the F90M

This app exists because GerdaOS got ported to the F90M first. The full
guide — EDL mode, sector offsets, keylayout patching, ADB, the
Bluetooth first-boot quirk, and the `wlan.ko` vermagic lesson from the
Nokia 8110 port — is in **[docs/PORTING.md](docs/PORTING.md)**.
BananaHackers' resources made the port far easier than starting from
scratch; credit where due below.

## Security model

Trusted LAN only. There is no authentication, no TLS, and
`Access-Control-Allow-Origin: *` — anyone who can reach the port can
upload GIFs, read stats/todos, edit todos and switch the phone's
display. Do not expose it to the internet or run it on untrusted Wi-Fi.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

65 tests (server/API/persistence/CORS, packaging layouts, ES5 and
Gecko-48 static safety checks), plus an optional real-browser walkthrough
in `tests/e2e_browser.py` (Playwright, 117 checks at 240×320).

### Manual checklist

- [ ] Server banner prints the LAN URL; `curl http://127.0.0.1:8080/api/stats` answers
- [ ] `dist/f90m-deck-gerdapkg.zip` installs via GerdaPKG without a missing metadata file error
- [ ] Phone HUD shows `ONLINE` after saving the server URL
- [ ] A GIF dropped on the PC appears on the phone within ~3 s
- [ ] Stats update while the tab is open; todos sync both ways
- [ ] `#` toggles fullscreen; the PC display panel flips the phone remotely

## Folder tree

```
.
├── README.md
├── LICENSE                        # MIT
├── llms.txt                       # machine-readable project summary
├── dist/
│   ├── f90m-deck.zip              # plain WebIDE package (manifest.webapp at ZIP root)
│   └── f90m-deck-gerdapkg.zip     # GerdaPKG / OmniSD wrapper for the phone
├── docs/
│   ├── PORTING.md                 # GerdaOS-on-F90M flashing/porting guide
│   └── screenshots/               # README preview images (browser captures)
├── f90m-deck/                     # everything in here is packaged into the ZIP
│   ├── manifest.webapp
│   ├── index.html
│   ├── css/
│   │   └── app.css
│   ├── js/
│   │   └── app.js
│   └── icons/
│       ├── icon-56.png
│       ├── icon-84.png
│       └── icon-112.png
├── scripts/
│   └── package.sh
├── server/
│   ├── server.py                  # LAN companion server (stdlib + psutil)
│   ├── requirements.txt           # psutil>=5.9
│   ├── uploads/                   # created at runtime: latest.gif + latest.json
│   ├── todos.json                 # created at runtime: shared todo list
│   └── display.json               # created at runtime: fullscreen state + rev
└── tests/
    ├── test_server.py             # server/API/persistence/CORS/display tests
    ├── test_package.py            # manifest, static checks, ZIP layout
    └── e2e_browser.py             # optional Playwright browser walkthrough
```

## Credits

- Built by [Darshan](https://github.com/darshan-technophile)
  ([@darsh.ml](https://www.instagram.com/darsh.ml/)) — GerdaOS port,
  app, companion server.
- [BananaHackers](https://wiki.bananahackers.net/) — GerdaOS, GerdaPKG,
  OmniSD packaging docs and the KaiOS community knowledge that made the
  port possible.
- KaiOS developer docs for manifest, soft keys and D-pad navigation
  conventions.

## License

[MIT](LICENSE) © 2026 Darshan.

Keywords: JioPhone F90M, Jio F90M, KaiOS, GerdaOS, Greda OS,
BananaHackers, GerdaPKG, OmniSD, KaiOS app, keypad phone, desk deck,
GIF display, PC stats monitor, LAN companion server, sideloading.
