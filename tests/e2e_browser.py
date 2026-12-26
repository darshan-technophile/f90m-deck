#!/usr/bin/env python3
"""Optional end-to-end browser check for F90M Deck (Playwright + headless browser).

The required test suite is stdlib-only (`python3 -m unittest discover -s tests -v`).
This script is an extra developer tool that drives the real app in a real browser
against the real companion server on ports 8080 (server) and 18090 (static app).

Setup:
    python3 -m pip install playwright pillow requests
    python3 -m playwright install chromium        # or firefox

Run from anywhere:
    python3 tests/e2e_browser.py
    E2E_BROWSER=firefox python3 tests/e2e_browser.py

Environment:
    E2E_BROWSER   chromium (default) | firefox | webkit
    F90M_E2E_DIR  scratch folder for data, screenshots and logs
                  (default: <system temp>/f90mdeck-e2e)

Ports 8080 and 18090 must be free. Screenshots are written to <scratch>/shots/.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

import requests
from PIL import Image, ImageDraw
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
E2E = Path(os.environ.get("F90M_E2E_DIR", str(Path(tempfile.gettempdir()) / "f90mdeck-e2e")))
SHOTS = E2E / "shots"
SHOTS.mkdir(parents=True, exist_ok=True)
APP_URL = "http://127.0.0.1:18090/index.html"
SRV = "http://127.0.0.1:8080"
VIEW = {"width": 240, "height": 320}
results = []
PAGE_ERRORS = []


def make_sample_gifs():
    """Create three small animated test GIFs (the app tests against these)."""
    def make(path, bg, fg, label, size=(240, 180)):
        frames = []
        for i in range(6):
            im = Image.new("RGB", size, bg)
            d = ImageDraw.Draw(im)
            x = 20 + i * 28
            y = 30 + (i % 3) * 25
            d.ellipse([x, y, x + 52, y + 52], fill=fg, outline=(255, 255, 255), width=3)
            d.rectangle([10, size[1] - 38, size[0] - 10, size[1] - 10], fill=(8, 17, 26))
            d.text((18, size[1] - 32), label, fill=(240, 250, 253))
            frames.append(im.convert("P", palette=Image.ADAPTIVE, colors=64))
        frames[0].save(path, save_all=True, append_images=frames[1:], duration=90, loop=0, optimize=False)

    make(E2E / "neon-orbit.gif", (12, 28, 44), (66, 245, 179), "NEON ORBIT")
    make(E2E / "sunset-grid.gif", (58, 16, 38), (255, 200, 87), "SUNSET GRID")
    make(E2E / "local-only.gif", (8, 40, 32), (90, 214, 255), "LOCAL ONLY")


def check(name, cond, detail=""):
    results.append((name, bool(cond), detail))
    print(("PASS " if cond else "FAIL ") + name + ((" :: " + str(detail)) if detail and not cond else ""), flush=True)
    if not cond:
        raise AssertionError(name + (" :: " + str(detail) if detail else ""))


class P:
    def __init__(self, page, log_path):
        self.page = page
        self.log_path = log_path

    def js(self, body, arg=None):
        return self.page.evaluate("(arg) => { " + body + " }", arg)

    def loc(self, sel):
        return self.page.locator(sel)

    def text(self, sel):
        return self.loc(sel).inner_text()

    def attr(self, sel, name):
        return self.loc(sel).get_attribute(name)

    def wait(self, fn, timeout=8, msg="condition"):
        end = time.time() + timeout
        last = None
        while time.time() < end:
            try:
                last = fn()
                if last:
                    return last
            except Exception as exc:
                last = exc
            time.sleep(0.05)
        raise AssertionError(f"timeout waiting for {msg} (last={last!r})")

    def wait_text(self, sel, expected, timeout=8):
        return self.wait(lambda: self.text(sel) == expected, timeout, f"{sel} text == {expected!r} (got {self._safe_text(sel)!r})")

    def _safe_text(self, sel):
        try:
            return self.text(sel)
        except Exception as exc:
            return f"<{exc!r}>"

    def wait_visible(self, sel, timeout=8):
        self.loc(sel).wait_for(state="visible", timeout=timeout * 1000)

    def press(self, *keys):
        for key in keys:
            self.page.keyboard.press(key)

    def type(self, text):
        self.page.keyboard.type(text)

    def active(self):
        return self.js("var a=document.activeElement; return a ? {id:a.id, cls:(typeof a.className==='string'?a.className:''), tag:a.tagName, text:a.textContent, value:(a.value===undefined?null:a.value)} : null;")

    def tab(self):
        return self.attr("#app", "data-tab")

    def shot(self, name):
        self.page.screenshot(path=str(SHOTS / name))

    def log_text(self):
        try:
            return self.log_path.read_text("utf-8", errors="replace")
        except OSError:
            return ""

    def count_log(self, needle):
        return self.log_text().count(needle)

    def rect(self, sel):
        return self.js("var r=document.querySelector(arg).getBoundingClientRect(); return {x:r.left,y:r.top,w:r.width,h:r.height,right:r.right,bottom:r.bottom};", sel)


def main():
    make_sample_gifs()
    data_dir = E2E / "server-data"
    shutil.rmtree(data_dir, ignore_errors=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    log_path = E2E / "server.log"
    if log_path.exists():
        log_path.unlink()
    log_fh = open(log_path, "wb")
    srv = subprocess.Popen(
        [sys.executable, str(ROOT / "server" / "server.py"), "--port", "8080", "--data-dir", str(data_dir)],
        stdout=log_fh, stderr=subprocess.STDOUT,
    )
    static = subprocess.Popen(
        [sys.executable, "-m", "http.server", "18090", "--bind", "127.0.0.1", "--directory", str(ROOT / "f90m-deck")],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    pw = None
    browser = None
    try:
        for _ in range(100):
            try:
                if requests.get(SRV + "/api/health", timeout=0.5).ok and requests.get(APP_URL, timeout=0.5).ok:
                    break
            except Exception:
                time.sleep(0.1)
        log_fh.flush()
        banner = log_path.read_text("utf-8", errors="replace")
        check("server banner prints LAN URL and upload page", "Server URL (LAN)" in banner and "Upload page (PC)" in banner, banner)
        check("server banner prints detected LAN IPv4 (non-loopback or warn)", any(x in banner for x in ("192.168.", "10.", "172.", "No LAN IPv4")))
        check("banner includes curl smoke-test hint", "curl http://" in banner and "/api/stats" in banner)

        pw = sync_playwright().start()
        engine = os.environ.get("E2E_BROWSER", "chromium")
        browser = getattr(pw, engine).launch()
        context = browser.new_context(viewport=VIEW, device_scale_factor=1, locale="en-US")
        page = context.new_page()
        page.on("pageerror", lambda e: PAGE_ERRORS.append(str(e)))
        page.on("console", lambda m: PAGE_ERRORS.append("console.error: " + m.text) if m.type == "error" and "net::ERR" not in m.text and "Failed to load resource" not in m.text else None)
        page.goto(APP_URL, wait_until="load")
        app = P(page, log_path)

        inner = app.js("return {w:window.innerWidth,h:window.innerHeight,dpr:window.devicePixelRatio};")
        print("viewport:", inner)
        check("viewport is exact QVGA 240x320", inner["w"] == 240 and inner["h"] == 320, inner)

        # ---------- 1. initial GIF tab, default server URL, empty state ----------
        check("initial tab is GIF", app.tab() == "gif", app.tab())
        app.wait_text("#server-url", "http://127.0.0.1:8080")
        check("default server URL shown in HUD (localhost -> 127.0.0.1:8080)", app.text("#server-url") == "http://127.0.0.1:8080")
        check("server URL persisted to localStorage on first launch", app.js("return localStorage.getItem('f90mdeck.serverUrl')") == "http://127.0.0.1:8080")
        check("drop link points at the server", app.text("#drop-link") == "http://127.0.0.1:8080/" and app.attr("#drop-link", "href") == "http://127.0.0.1:8080/")
        app.wait_text("#gif-status", "WAITING", 6)
        check("empty GIF state shows placeholder and hides img", app.loc("#gif-empty").is_visible() and not app.loc("#gif-view").is_visible())
        check("HUD reports ONLINE after api/latest succeeds", app.text("#conn-text") == "ONLINE")
        check("softkeys on GIF tab", (app.text("#key-left"), app.text("#key-center"), app.text("#key-right")) == ("URL", "RELOAD", "SYNC"), (app.text("#key-left"), app.text("#key-center"), app.text("#key-right")))
        app.shot("01-gif-empty.png")
        check("no horizontal overflow (gif empty)", app.js("var a=document.getElementById('app'); return a.scrollWidth<=a.clientWidth;"))
        check("HUD + softbar fit exactly in 320px", abs(app.rect("#softbar")["bottom"] - 320) <= 0.6 and app.rect("#hud")["y"] <= 0.6, (app.rect("#hud"), app.rect("#softbar")))
        print("HUD height:", app.rect("#hud")["h"], "stage height:", app.rect("#stage")["h"], "gif stage:", app.rect("#gif-stage")["h"])

        # ---------- 2. PC upload page in a second tab ----------
        up_page = context.new_page()
        up_page.set_viewport_size({"width": 1100, "height": 820})
        up_page.on("pageerror", lambda e: PAGE_ERRORS.append("upload: " + str(e)))
        up_page.goto(SRV + "/", wait_until="load")
        up = P(up_page, log_path)
        up.shot("10-upload-page-empty.png")
        check("upload page headline", "Drop a GIF onto the deck." in up_page.content())
        check("upload page has file input accepting GIF", up.attr("#gif-input", "accept").startswith("image/gif"))
        check("upload page says same Wi-Fi + phone server URL", "same Wi-Fi" in up_page.content() and "Server URL for the phone:" in up_page.content() and ":8080</code>" in up_page.content())
        up.loc("#gif-input").set_input_files(str(E2E / "neon-orbit.gif"))
        check("upload page JS validates and labels the file", "neon-orbit.gif" in up.text("#file-label") and "Ready" in up.text("#form-note"), up.text("#file-label"))
        up.loc("#send-btn").click()
        up_page.wait_for_url("**/?uploaded=1", timeout=8000)
        up.wait_visible(".alert.ok")
        check("browser upload redirects cleanly to /?uploaded=1 with success alert", "uploaded=1" in up_page.url and "GIF saved." in up.text(".alert"), up_page.url)
        check("upload page preview points at tokenized latest.gif", "/latest.gif?v=" in (up.attr(".preview-frame img", "src") or ""), up.attr(".preview-frame img", "src"))
        up.wait(lambda: up.js("var i=document.querySelector('.preview-frame img'); return !!i && i.complete && i.naturalWidth>0;"), 5, "upload page preview decoded")
        up.shot("11-upload-page-saved.png")

        # back to app tab: GIF should arrive via 3s poll
        page.bring_to_front()
        app.wait(lambda: app.loc("#gif-view").is_visible() and app.text("#gif-status") == "LIVE", 7, "GIF appears on deck")
        check("GIF tab shows uploaded GIF (LIVE)", app.text("#gif-status") == "LIVE")
        src1 = app.attr("#gif-view", "src")
        check("GIF img uses cache-busting token query", src1.startswith("http://127.0.0.1:8080/latest.gif?token="), src1)
        check("GIF decoded with natural size", app.js("var i=document.getElementById('gif-view'); return i.naturalWidth>0 && i.naturalHeight>0 && i.complete;"))
        check("GIF filename shown in footer", app.text("#gif-name") == "neon-orbit.gif", app.text("#gif-name"))
        # image fits stage without distortion/overflow
        img_rect, stage_rect = app.rect("#gif-view"), app.rect("#gif-stage")
        check("gif image rendered inside stage", img_rect["w"] > 100 and img_rect["h"] > 100 and abs(img_rect["w"] - stage_rect["w"]) <= 2.5 and abs(img_rect["h"] - stage_rect["h"]) <= 2.5, (img_rect, stage_rect))
        app.shot("02-gif-live.png")

        # ---------- 3. SoftRight manual sync picks up a new drop immediately ----------
        r = requests.post(SRV + "/upload?name=sunset-grid.gif", data=(E2E / "sunset-grid.gif").read_bytes(), headers={"Content-Type": "image/gif"}, timeout=5)
        check("raw GIF upload via API returns 201", r.status_code == 201, r.text)
        t0 = time.time()
        app.press("F2")
        app.wait(lambda: app.attr("#gif-view", "src") != src1 and app.text("#gif-status") == "LIVE", 2.0, "SoftRight immediate GIF reload")
        elapsed = time.time() - t0
        check("SoftRight (F2) forced GIF reload faster than poll interval", elapsed < 2.0, elapsed)
        src2 = app.attr("#gif-view", "src")
        check("new GIF token and name after sync", src2 != src1 and app.text("#gif-name") == "sunset-grid.gif", (src1, src2, app.text("#gif-name")))

        # ---------- 4. GIF tab focus: ArrowDown -> LOCAL GIF, ArrowUp -> back ----------
        app.press("ArrowDown")
        check("ArrowDown focuses LOCAL GIF button on GIF tab", (app.active() or {}).get("id") == "local-pick-btn", app.active())
        check("soft center becomes PICK when local button focused", app.text("#key-center") == "PICK", app.text("#key-center"))
        app.shot("03-gif-local-focused.png")
        app.press("ArrowUp")
        check("ArrowUp leaves LOCAL GIF button", (app.active() or {}).get("id") != "local-pick-btn", app.active())
        check("soft center returns to RELOAD", app.text("#key-center") == "RELOAD", app.text("#key-center"))

        # ---------- 5. local GIF fallback preview ----------
        app.loc("#local-gif").set_input_files(str(E2E / "local-only.gif"))
        app.wait(lambda: app.text("#gif-status") == "LOCAL" and app.attr("#gif-view", "src").startswith("blob:"), 5, "local preview")
        check("local GIF preview uses blob: URL and shows LOCAL", app.attr("#gif-view", "src").startswith("blob:") and app.text("#gif-name") == "local-only.gif", (app.attr("#gif-view", "src"), app.text("#gif-name")))
        check("local preview decoded", app.js("var i=document.getElementById('gif-view'); return i.naturalWidth>0 && i.complete;"))
        app.shot("04-gif-local-preview.png")

        # A new server drop must not yank the local preview away; it shows NEW ON PC
        r = requests.post(SRV + "/upload?name=neon-orbit.gif", data=(E2E / "neon-orbit.gif").read_bytes(), headers={"Content-Type": "image/gif"}, timeout=5)
        check("third upload accepted", r.status_code == 201)
        app.wait_text("#gif-status", "NEW ON PC", 7)
        check("local preview preserved when new server token arrives", app.attr("#gif-view", "src").startswith("blob:"), app.attr("#gif-view", "src"))
        # Enter on GIF tab (focus is body) forces reload -> latest server GIF replaces local preview
        app.press("Enter")
        app.wait(lambda: app.text("#gif-status") == "LIVE" and app.attr("#gif-view", "src").startswith("http://127.0.0.1:8080/latest.gif?token="), 5, "Enter reloads server GIF")
        check("loadServerGif clears local preview and shows server token", app.attr("#gif-view", "src") != src2 and app.text("#gif-name") == "neon-orbit.gif", (app.attr("#gif-view", "src"), app.text("#gif-name")))

        # ---------- 6. Stats tab ----------
        app.press("ArrowRight")
        check("ArrowRight from GIF wraps to STATS", app.tab() == "stats", app.tab())
        app.wait(lambda: app.text("#stat-cpu") not in ("--", "") and app.text("#conn-text") == "ONLINE", 6, "stats populate")
        vals = {k: app.text("#stat-" + k) for k in ("cpu", "ram", "disk", "uptime")}
        print("stats:", vals, "host:", app.text("#stats-host"))
        check("stats values are numeric", all(v and v != "--" for v in vals.values()), vals)
        check("uptime formatted like 3h 12m / 45m", len(vals["uptime"]) >= 2 and vals["uptime"][-1] in "mh", vals["uptime"])
        check("stats cards show LIVE tag and host", app.text("#stats-state") == "LIVE" and app.text("#stats-host") not in ("waiting for server", ""))
        check("softkeys on STATS tab", (app.text("#key-left"), app.text("#key-center"), app.text("#key-right")) == ("URL", "REFRESH", "SYNC"), (app.text("#key-left"), app.text("#key-center"), app.text("#key-right")))
        check("four stat cards present (CPU RAM DISK UPTIME)", all(app.loc("#stat-" + k).is_visible() for k in ("cpu", "ram", "disk", "uptime")))
        check("three tab buttons exist", [t.strip().upper() for t in app.loc("#tabs .tab").all_inner_texts()] == ["STATS", "TODO", "GIF"], app.loc("#tabs .tab").all_inner_texts())

        # polling only while active: on stats, /api/stats polls but /api/latest does not
        time.sleep(0.6)
        c_stats, c_latest = app.count_log('"GET /api/stats'), app.count_log('"GET /api/latest')
        time.sleep(4.9)
        d_stats, d_latest = app.count_log('"GET /api/stats') - c_stats, app.count_log('"GET /api/latest') - c_latest
        check("Stats tab polls /api/stats (~4s) while active", d_stats >= 1, d_stats)
        check("Stats tab does NOT poll /api/latest", d_latest == 0, d_latest)
        foot_before = app.text("#stats-foot")
        time.sleep(1.05)
        app.press("Enter")
        app.wait(lambda: app.text("#stats-foot") != foot_before, 3, "Enter refresh updates stats timestamp")
        check("Enter on Stats refreshes immediately (new clock time)", app.text("#stats-foot") != foot_before, (foot_before, app.text("#stats-foot")))
        time.sleep(0.3)
        app.shot("05-stats.png")
        check("no overflow on Stats", app.js("var a=document.getElementById('app'); return a.scrollWidth<=a.clientWidth;"))
        check("stats cards inside stage bounds", app.js(
            "var s=document.getElementById('stage').getBoundingClientRect();"
            "return ['#card-cpu','#card-ram','#card-disk','#card-uptime'].every(function(q){var r=document.querySelector(q).getBoundingClientRect(); return r.top>=s.top-0.5 && r.bottom<=s.bottom+0.5 && r.left>=s.left-0.5 && r.right<=s.right+0.5 && r.width>60 && r.height>30;});"
        ))

        # ---------- 7. GIF polling & Todo tab ----------
        app.press("ArrowLeft")
        check("ArrowLeft from STATS wraps to GIF", app.tab() == "gif", app.tab())
        app.wait(lambda: app.text("#gif-status") == "LIVE" and app.loc("#gif-view").is_visible(), 5, "gif reloaded on return")
        time.sleep(0.6)
        c_stats, c_latest = app.count_log('"GET /api/stats'), app.count_log('"GET /api/latest')
        time.sleep(5.2)
        d_stats, d_latest = app.count_log('"GET /api/stats') - c_stats, app.count_log('"GET /api/latest') - c_latest
        check("GIF tab polls /api/latest (~3s) while active", d_latest >= 1, d_latest)
        check("GIF tab does NOT poll /api/stats", d_stats == 0, d_stats)

        app.press("ArrowLeft")
        check("ArrowLeft from GIF goes to TODO", app.tab() == "todo", app.tab())
        app.wait(lambda: app.text("#todo-state").startswith("SYNCED"), 6, "todos synced")
        check("todo empty state shown", app.loc(".todo-empty").is_visible() and "ALL CLEAR" in app.text(".todo-empty"))
        check("soft center says ADD before input focus", app.text("#key-center") == "ADD", app.text("#key-center"))
        app.press("Enter")
        check("Enter on empty Todo focuses the input", (app.active() or {}).get("id") == "todo-input", app.active())
        check("center softkey is ADD while typing", app.text("#key-center") == "ADD")
        app.type("Buy milk")
        check("typed text lands in todo input", app.loc("#todo-input").input_value() == "Buy milk", app.loc("#todo-input").input_value())
        app.press("Enter")
        app.wait(lambda: app.loc(".todo-row").count() == 1 and app.text("#todo-state").startswith("ADDED"), 5, "first todo added")
        row0 = app.active()
        print("after add active:", {k: row0[k] for k in ("id", "cls", "tag", "text")})
        check("add clears input and focuses the new row", app.loc("#todo-input").input_value() == "" and "todo-row" in (row0 or {}).get("cls", ""), row0)
        check("soft center becomes TOGGLE on row focus", app.text("#key-center") == "TOGGLE", app.text("#key-center"))
        check("todo count reads 1 OPEN / 1 TOTAL", app.text("#todo-count") == "1 OPEN / 1 TOTAL", app.text("#todo-count"))

        # ArrowUp from first row returns to input without trapping
        app.press("ArrowUp")
        check("ArrowUp from first todo returns to input", (app.active() or {}).get("id") == "todo-input", app.active())
        app.type("Ship the deck")
        app.press("Enter")
        app.wait(lambda: app.loc(".todo-row").count() == 2 and app.text("#todo-state").startswith("ADDED"), 5, "second todo added")
        rows = app.loc(".todo-row .txt").all_inner_texts()
        check("newest todo is first", rows == ["Ship the deck", "Buy milk"], rows)
        check("focus on newly added row", app.js("var a=document.activeElement; return a.classList.contains('todo-row') && a.querySelector('.txt').textContent==='Ship the deck';"))
        app.press("ArrowDown")
        check("ArrowDown moves focus to next todo", app.js("var a=document.activeElement; return a.classList.contains('todo-row') && a.querySelector('.txt').textContent==='Buy milk';"), app.active())
        app.press("Enter")
        app.wait(lambda: app.text("#todo-state").startswith("UPDATED"), 5, "toggle done")
        check("Enter on a todo toggles it done", app.js("var a=document.activeElement; return a.classList.contains('done') && a.querySelector('.txt').textContent==='Buy milk';"), app.active())
        check("count updates to 1 OPEN / 2 TOTAL", app.text("#todo-count") == "1 OPEN / 2 TOTAL", app.text("#todo-count"))
        server_todos = requests.get(SRV + "/api/todos", timeout=3).json()
        check("todos persisted on server (order/done)", [(i["text"], i["done"]) for i in server_todos["items"]] == [("Ship the deck", False), ("Buy milk", True)], server_todos)

        # Full D-pad navigation on todo list, including softkey chars inside the input
        app.press("ArrowUp")
        check("ArrowUp from second row goes to first row", app.js("var a=document.activeElement; return a.classList.contains('todo-row') && a.querySelector('.txt').textContent==='Ship the deck';"), app.active())
        app.press("ArrowUp")
        check("ArrowUp from first row goes to input", (app.active() or {}).get("id") == "todo-input", app.active())
        app.type("a]b[c [x]")
        check("SoftRight/SoftLeft chars type normally inside input (no sync/modal)", app.loc("#todo-input").input_value() == "a]b[c [x]" and app.tab() == "todo" and not app.loc("#url-modal").is_visible(), app.loc("#todo-input").input_value())
        app.press("ArrowLeft", "ArrowLeft")
        check("ArrowLeft moves caret inside input instead of switching tabs", app.tab() == "todo" and app.js("var i=document.getElementById('todo-input'); return i.selectionStart===7 && i.selectionEnd===7;"), app.js("var i=document.getElementById('todo-input'); return [i.selectionStart,i.selectionEnd];"))
        app.press("ArrowDown")
        check("ArrowDown from input moves focus onto first todo", app.js("var a=document.activeElement; return a.classList.contains('todo-row') && a.querySelector('.txt').textContent==='Ship the deck';"), app.active())
        app.press("ArrowDown")
        check("ArrowDown again moves to second todo", app.js("var a=document.activeElement; return a.classList.contains('todo-row') && a.querySelector('.txt').textContent==='Buy milk';"), app.active())
        app.press("ArrowDown")
        check("ArrowDown wraps to first todo", app.js("var a=document.activeElement; return a.classList.contains('todo-row') && a.querySelector('.txt').textContent==='Ship the deck';"), app.active())
        app.press("ArrowUp")
        check("ArrowUp from first row goes back to input", (app.active() or {}).get("id") == "todo-input", app.active())
        app.press("Control+a", "Backspace")
        check("input cleared", app.loc("#todo-input").input_value() == "", app.loc("#todo-input").input_value())
        app.press("Escape")
        check("Escape blurs input and returns focus to list", app.js("var a=document.activeElement; return a.classList.contains('todo-row');") and app.text("#key-center") == "TOGGLE", (app.active(), app.text("#key-center")))

        # XSS: markup is stored verbatim but rendered as text
        tricky = '<img src=x onerror="window.__xss=1"> <b>bold?</b>'
        r = requests.post(SRV + "/api/todos", json={"text": tricky}, timeout=3)
        check("API accepts markup text", r.status_code == 201, r.text)
        app.press("F2")  # SoftRight manual sync on todo tab
        app.wait(lambda: app.loc(".todo-row").count() == 3, 5, "manual todo sync")
        first_txt = app.loc(".todo-row .txt").first.inner_text()
        check("todo markup rendered literally (textContent, no injected elements)", first_txt == tricky and app.js("return window.__xss===undefined && document.querySelectorAll('#todo-list img, #todo-list b').length===0;"), first_txt)
        check("todos are newest first after sync", app.loc(".todo-row .txt").first.inner_text() == tricky)
        app.js("document.getElementById('todo-list').scrollTop=0;")
        app.loc(".todo-row").first.click()
        app.wait(lambda: app.text("#todo-state").startswith("UPDATED"), 4, "row click toggles")
        app.loc(".todo-row").first.click()
        app.wait(lambda: app.text("#todo-state").startswith("UPDATED"), 4, "row click toggles back")
        check("mouse click on todo toggles roundtrip on server", requests.get(SRV + "/api/todos", timeout=3).json()["items"][0]["done"] is False)
        app.js("document.activeElement && document.activeElement.blur && document.activeElement.blur(); document.getElementById('todo-list').scrollTop=0;")
        app.shot("06-todo.png")
        check("no overflow on Todo", app.js("var a=document.getElementById('app'); return a.scrollWidth<=a.clientWidth;"))
        check("todo list has usable height at QVGA", app.rect("#todo-list")["h"] >= 70, app.rect("#todo-list"))
        print("todo list height:", app.rect("#todo-list")["h"], "input rect:", app.rect("#todo-input"))

        # ---------- 8. Server URL modal: SoftLeft (F1), validation, save, offline ----------
        app.press("F1")
        check("SoftLeft (F1) opens server URL modal", app.loc("#url-modal").is_visible())
        app.wait(lambda: (app.active() or {}).get("id") == "url-input", 2, "modal input focused")
        check("modal input focused and prefilled", app.loc("#url-input").input_value() == "http://127.0.0.1:8080", (app.active(), app.loc("#url-input").input_value()))
        check("modal softkeys CANCEL/SAVE, right disabled", (app.text("#key-left"), app.text("#key-center"), app.loc("#key-right").is_disabled()) == ("CANCEL", "SAVE", True), (app.text("#key-left"), app.text("#key-center"), app.loc("#key-right").is_disabled()))
        app.shot("07-url-modal.png")
        app.type("ftp://bad")
        app.press("Enter")
        check("invalid URL keeps modal open with error", app.loc("#url-modal").is_visible() and "http://" in app.text("#url-error"), app.text("#url-error"))
        app.press("Control+a")
        app.type("192.168.1.50:8080")
        check("chars typed in modal go to the field", app.loc("#url-input").input_value() == "192.168.1.50:8080", app.loc("#url-input").input_value())
        app.press("Enter")
        check("valid URL saves and closes modal", not app.loc("#url-modal").is_visible() and app.text("#server-url") == "http://192.168.1.50:8080", app.text("#server-url"))
        check("scheme added and saved to localStorage", app.js("return localStorage.getItem('f90mdeck.serverUrl')") == "http://192.168.1.50:8080")
        check("toast confirms server saved", app.loc("#toast").is_visible() and "SERVER SAVED" in app.text("#toast"), app.text("#toast"))
        app.wait(lambda: app.text("#todo-state") == "OFFLINE" and app.text("#conn-text") == "OFFLINE", 7, "offline state after bad server")
        check("unreachable server marks todo OFFLINE", app.text("#todo-state") == "OFFLINE")
        check("switching server clears stale rows and shows SERVER OFFLINE placeholder", app.loc(".todo-row").count() == 0 and "SERVER OFFLINE" in app.text(".todo-empty"), app.text(".todo-empty"))
        app.shot("08-todo-offline.png")

        # Escape/cancel + persistence across reload
        app.press("F1")
        check("modal reopens with saved URL", app.loc("#url-modal").is_visible() and app.loc("#url-input").input_value() == "http://192.168.1.50:8080")
        app.press("Escape")
        check("Escape cancels modal without changing URL", not app.loc("#url-modal").is_visible() and app.text("#server-url") == "http://192.168.1.50:8080")
        page.reload(wait_until="load")
        app.wait(lambda: app.js("return document.getElementById('server-url').textContent==='http://192.168.1.50:8080';"), 4, "persisted server URL after reload")
        check("server URL and active tab persist across reload", app.text("#server-url") == "http://192.168.1.50:8080" and app.tab() == "todo", (app.text("#server-url"), app.tab()))
        app.wait(lambda: app.text("#todo-state") == "OFFLINE", 7, "offline after reload")

        # Desktop fallback: '[' opens modal, set normalized URL back to test server (trailing slash ignored)
        app.press("[")
        check("'[' desktop fallback opens URL modal (not editing)", app.loc("#url-modal").is_visible(), app.active())
        check("focus is on URL input after '['", (app.active() or {}).get("id") == "url-input", app.active())
        app.press("Control+a")
        app.type("http://127.0.0.1:8080/")
        app.press("Enter")
        check("trailing slash normalized away", app.text("#server-url") == "http://127.0.0.1:8080" and app.js("return localStorage.getItem('f90mdeck.serverUrl')") == "http://127.0.0.1:8080", app.text("#server-url"))
        app.wait(lambda: app.text("#todo-state").startswith("SYNCED") and app.loc(".todo-row").count() == 3, 6, "todo resync after fixing URL")
        check("todo list resyncs after server URL restored", app.loc(".todo-row").count() == 3)
        check("HUD connection back to ONLINE", app.text("#conn-text") == "ONLINE")
        check("server still has all todos", [i["text"] for i in requests.get(SRV + "/api/todos", timeout=3).json()["items"]][1:] == ["Ship the deck", "Buy milk"])

        # ---------- 9. Tab cycling with Arrow keys ----------
        app.js("document.activeElement && document.activeElement.blur && document.activeElement.blur();")
        app.press("ArrowLeft")
        check("ArrowLeft from TODO goes to STATS (wrap)", app.tab() == "stats", (app.tab(), app.active()))
        app.wait(lambda: app.text("#stats-state") == "LIVE", 6, "stats reload after URL restore")
        app.shot("09-stats-final.png")
        app.press("ArrowRight", "ArrowRight")
        check("ArrowRight twice from STATS goes STATS -> TODO -> GIF", app.tab() == "gif", (app.tab(), app.active()))
        app.wait(lambda: app.text("#gif-status") == "LIVE" and app.loc("#gif-view").is_visible(), 6, "gif final")
        check("GIF reloaded from restored server with token", app.attr("#gif-view", "src").startswith("http://127.0.0.1:8080/latest.gif?token="), app.attr("#gif-view", "src"))
        app.press("ArrowRight")
        check("ArrowRight from GIF wraps to STATS", app.tab() == "stats", app.tab())
        app.press("ArrowLeft")
        check("ArrowLeft from STATS wraps to GIF", app.tab() == "gif", app.tab())
        app.wait(lambda: app.text("#gif-status") == "LIVE" and app.loc("#gif-view").is_visible(), 5, "gif shown")
        app.shot("12-gif-final.png")

        # ---------- 10. Desktop frame layout check ----------
        page.set_viewport_size({"width": 900, "height": 640})
        time.sleep(0.35)
        bounds = app.rect("#app")
        print("desktop app rect:", bounds)
        check("desktop shows centered 240x320 app shell", abs(bounds["w"] - 240) <= 1 and abs(bounds["h"] - 320) <= 1 and abs((bounds["x"] + bounds["w"] / 2) - 450) <= 1.5 and abs((bounds["y"] + bounds["h"] / 2) - 320) <= 1.5, bounds)
        app.shot("13-desktop-gif-frame.png")
        page.set_viewport_size({"width": 900, "height": 640})
        app.press("ArrowRight")
        app.wait(lambda: app.text("#stats-state") == "LIVE", 6, "stats desktop")
        app.shot("14-desktop-stats-frame.png")
        page.set_viewport_size(VIEW)
        time.sleep(0.2)
        app.press("ArrowLeft")
        app.wait(lambda: app.tab() == "gif" and app.loc("#gif-view").is_visible(), 5, "gif back")
        app.press("ArrowRight", "ArrowRight")
        check("ArrowRight wrap from GIF -> STATS -> TODO (cycle intact)", app.tab() == "todo", app.tab())
        app.wait(lambda: app.text("#todo-state").startswith("SYNCED"), 5, "todo shown again")
        app.press("ArrowLeft")
        check("ArrowLeft from TODO -> STATS", app.tab() == "stats", app.tab())
        app.press("ArrowLeft")
        check("ArrowLeft from STATS -> GIF", app.tab() == "gif", app.tab())

        # upload page final screenshot with saved GIF, wide
        up_page.bring_to_front()
        up_page.set_viewport_size({"width": 1100, "height": 820})
        up_page.goto(SRV + "/", wait_until="load")
        up.wait(lambda: up.js("var i=document.querySelector('.preview-frame img'); return !!i && i.complete && i.naturalWidth>0;"), 5, "final upload preview")
        up.shot("15-upload-page-final.png")
        check("upload page responsive at 390px (no horizontal scroll)", (up_page.set_viewport_size({"width": 390, "height": 844}), up.wait(lambda: up.js("return document.documentElement.scrollWidth <= window.innerWidth + 1;"), 3, "upload page mobile width"))[1])

        # ---------- 11. Stats selection + single-stat landscape fullscreen ----------
        page.bring_to_front()
        page.set_viewport_size(VIEW)
        time.sleep(0.2)

        def display_api():
            return requests.get(SRV + "/api/display", timeout=3).json()

        app.press("ArrowRight")
        app.wait(lambda: app.tab() == "stats" and app.text("#stats-state") == "LIVE", 6, "stats for fullscreen")
        app.press("ArrowDown")
        check("ArrowDown on Stats selects CPU card", app.attr("#app", "data-selected-stat") == "cpu" and "selected" in (app.attr("#card-cpu", "class") or "") and "selected" not in (app.attr("#card-ram", "class") or ""), (app.attr("#app", "data-selected-stat"), app.attr("#card-cpu", "class")))
        check("stats selection changes center softkey to OPEN", app.text("#key-center") == "OPEN", app.text("#key-center"))
        app.press("ArrowDown")
        check("ArrowDown again moves selection to RAM", app.attr("#app", "data-selected-stat") == "ram" and "selected" in (app.attr("#card-ram", "class") or ""), app.attr("#app", "data-selected-stat"))
        app.press("ArrowUp")
        check("ArrowUp moves selection back to CPU", app.attr("#app", "data-selected-stat") == "cpu")
        app.shot("16-stats-selected-portrait.png")
        app.press("Enter")
        app.wait(lambda: "fullscreen-single" in (app.attr("#app", "class") or "") and app.attr("#app", "data-full-stat") == "cpu", 4, "single CPU fullscreen")
        check("Enter opens selected CPU stat fullscreen", "fullscreen fullscreen-stats fullscreen-single fullscreen-stat-cpu" == app.attr("#app", "class") and app.attr("#app", "data-fullscreen") == "true", app.attr("#app", "class"))
        check("fullscreen hides HUD and softkey bar", not app.loc("#hud").is_visible() and not app.loc("#softbar").is_visible())
        check("single-stat fullscreen shows only the selected card", app.loc("#card-cpu").is_visible() and not app.loc("#card-ram").is_visible() and not app.loc("#card-disk").is_visible() and not app.loc("#card-uptime").is_visible())
        check("single-stat fullscreen shows large value + updated sub line", app.text("#stat-cpu") not in ("", "--") and app.text("#sub-cpu").startswith("updated "), (app.text("#stat-cpu"), app.text("#sub-cpu")))
        fs_geom = app.js("var a=document.getElementById('app'); return [a.offsetWidth,a.offsetHeight,getComputedStyle(a).transform];")
        check("portrait viewport displays fullscreen canvas rotated as 240x320 landscape", abs(app.rect("#app")["w"] - 240) <= 1 and abs(app.rect("#app")["h"] - 320) <= 1 and fs_geom[0] == 320 and fs_geom[1] == 240 and fs_geom[2] != "none", (app.rect("#app"), fs_geom))
        app.wait(lambda: display_api()["mode"] == "fullscreen" and display_api()["view"] == "stats" and display_api()["stat"] == "cpu", 3, "server display state cpu")
        check("local fullscreen POSTs state to server /api/display", display_api()["rev"] >= 1, display_api())
        app.wait(lambda: not app.loc("#toast").is_visible() or "#" in app.text("#toast"), 1, "toast settled")
        app.shot("17-fullscreen-single-cpu-portrait.png")
        app.press("#")
        app.wait(lambda: display_api()["mode"] == "normal" and app.attr("#app", "data-fullscreen") == "false", 3, "server display normal after #")
        check("# exits fullscreen, restores HUD/softbar and syncs normal state", "fullscreen" not in (app.attr("#app", "class") or "") and app.loc("#hud").is_visible() and app.loc("#softbar").is_visible(), app.attr("#app", "class"))
        app.press("#")
        app.wait(lambda: "fullscreen-single" in (app.attr("#app", "class") or "") and app.attr("#app", "data-full-stat") == "cpu", 4, "# re-enters selected stat fullscreen")
        check("# re-enters fullscreen on the selected stat", app.attr("#app", "data-full-stat") == "cpu")
        app.press("ArrowDown")
        app.wait(lambda: app.attr("#app", "data-full-stat") == "ram" and display_api().get("stat") == "ram", 3, "cycle fullscreen stat")
        check("ArrowDown in single-stat fullscreen cycles CPU -> RAM and syncs", "fullscreen-stat-ram" in (app.attr("#app", "class") or "") and app.text("#sub-ram").startswith("updated "), (app.attr("#app", "class"), display_api()))
        app.press("Escape")
        app.wait(lambda: app.attr("#app", "data-fullscreen") == "false" and display_api()["mode"] == "normal", 3, "Escape exits fullscreen")
        check("Escape exits fullscreen and returns to normal Stats", "fullscreen" not in (app.attr("#app", "class") or "") and app.loc("#hud").is_visible() and app.tab() == "stats", app.attr("#app", "class"))

        # ---------- 12. Remote fullscreen control from the PC web page ----------
        up_page.bring_to_front()
        up_page.set_viewport_size({"width": 1100, "height": 900})
        up_page.goto(SRV + "/", wait_until="load")
        up = P(up_page, log_path)
        check("web page shows Deck Display panel with 8 targets", up.loc("[data-display-target]").count() == 8 and "NORMAL (PORTRAIT, HUD VISIBLE)" in up.text("#display-status-text"), (up.loc("[data-display-target]").count(), up.text("#display-status-text")))
        check("web page marks Normal active by default", up.attr('[data-display-target="normal"]', "aria-pressed") == "true" and up.attr('[data-display-target="cpu"]', "aria-pressed") == "false")
        up.loc('[data-display-target="gif"]').click()
        up_page.wait_for_url("**/?displayed=1#display", timeout=8000)
        up = P(up_page, log_path)
        check("clicking GIF fullscreen toggle posts form and redirects with alert", "displayed=1" in up_page.url and "Display updated." in up.text(".alert") and "FULLSCREEN / GIF" in up.text("#display-status-text"), (up_page.url, up.text(".alert"), up.text("#display-status-text")))
        check("web toggle button reflects active state", up.attr('[data-display-target="gif"]', "aria-pressed") == "true" and up.attr('[data-display-target="normal"]', "aria-pressed") == "false" and "active" in (up.attr('[data-display-target="gif"]', "class") or ""))
        page.bring_to_front()
        app.wait(lambda: "fullscreen-gif" in (app.attr("#app", "class") or "") and app.tab() == "gif", 5, "app remote fullscreen gif")
        app.wait(lambda: app.loc("#gif-view").is_visible() and app.text("#gif-status") == "LIVE", 5, "gif loaded in remote fullscreen")
        check("app follows web toggle into fullscreen GIF", app.attr("#app", "data-fullscreen") == "true" and not app.loc("#hud").is_visible() and not app.loc("#softbar").is_visible() and "REMOTE" in app.text("#toast"), (app.attr("#app", "class"), app.text("#toast")))
        check("remote fullscreen switches the app to the requested tab", app.tab() == "gif", app.tab())
        gif_stage, gif_img = app.rect("#gif-stage"), app.rect("#gif-view")
        gif_geom = app.js("var i=document.getElementById('gif-view'); return [i.offsetWidth,i.offsetHeight,getComputedStyle(i).objectFit];")
        check("fullscreen GIF uses the whole rotated canvas", abs(gif_stage["w"] - 240) <= 1.5 and abs(gif_stage["h"] - 320) <= 1.5 and abs(gif_img["w"] - 240) <= 1.5 and abs(gif_img["h"] - 320) <= 1.5 and gif_geom[0] == 320 and gif_geom[1] == 240 and gif_geom[2] == "contain", (gif_stage, gif_img, gif_geom))
        app.wait(lambda: not app.loc("#toast").is_visible(), 4, "fullscreen GIF toast gone")
        app.shot("18-fullscreen-gif-portrait.png")

        r = requests.post(SRV + "/api/display", json={"target": "todo"}, timeout=3)
        check("API target=todo enters fullscreen todo", r.status_code == 200 and r.json()["display"]["view"] == "todo", r.text)
        app.wait(lambda: "fullscreen-todo" in (app.attr("#app", "class") or "") and app.tab() == "todo", 5, "app remote fullscreen todo")
        check("app follows API change to fullscreen Todo", app.attr("#app", "data-fullscreen") == "true" and app.text("#toast").startswith("REMOTE: FULLSCREEN TODO"), app.text("#toast"))
        todo_fs_geom = app.js("var i=document.getElementById('todo-input'), l=document.getElementById('todo-list'); return [i.offsetWidth,i.offsetHeight,l.offsetWidth,l.offsetHeight];")
        check("fullscreen Todo keeps input and list inside the canvas", app.loc("#todo-input").is_visible() and todo_fs_geom[1] <= 32 and todo_fs_geom[3] >= 120 and todo_fs_geom[0] >= 260 and todo_fs_geom[2] >= 280, todo_fs_geom)
        up_page.bring_to_front()
        up.wait(lambda: "FULLSCREEN / TODO" in up.text("#display-status-text") and up.attr('[data-display-target="todo"]', "aria-pressed") == "true", 5, "web page polls display state")
        check("web page polls /api/display and highlights Todo toggle", up.attr('[data-display-target="gif"]', "aria-pressed") == "false" and "active" in (up.attr('[data-display-target="todo"]', "class") or ""), (up.text("#display-status-text"), up.attr('[data-display-target="gif"]', "aria-pressed")))
        up.loc("#display").scroll_into_view_if_needed()
        time.sleep(0.3)
        up.shot("19-web-display-controls.png")

        r = requests.post(SRV + "/api/display", json={"target": "cpu"}, timeout=3)
        check("API target=cpu enters single-stat fullscreen", r.status_code == 200 and (r.json()["display"]["view"], r.json()["display"]["stat"]) == ("stats", "cpu"), r.text)
        page.bring_to_front()
        app.wait(lambda: "fullscreen-single" in (app.attr("#app", "class") or "") and app.attr("#app", "data-full-stat") == "cpu" and app.tab() == "stats", 5, "app remote single CPU")
        check("app follows API change to single CPU fullscreen", "fullscreen-stat-cpu" in (app.attr("#app", "class") or "") and app.loc("#card-cpu").is_visible() and not app.loc("#card-ram").is_visible() and app.text("#sub-cpu").startswith("updated "), app.attr("#app", "class"))
        up_page.bring_to_front()
        up.wait(lambda: "FULLSCREEN / STATS / CPU" in up.text("#display-status-text"), 5, "web shows CPU fullscreen")
        up.loc('[data-display-target="cpu"]').click()
        up_page.wait_for_url("**/?displayed=1#display", timeout=8000)
        up = P(up_page, log_path)
        check("clicking the active CPU toggle again exits to Normal", "NORMAL (PORTRAIT, HUD VISIBLE)" in up.text("#display-status-text") and up.attr('[data-display-target="normal"]', "aria-pressed") == "true" and display_api()["mode"] == "normal", up.text("#display-status-text"))
        page.bring_to_front()
        app.wait(lambda: app.attr("#app", "data-fullscreen") == "false" and app.loc("#hud").is_visible(), 5, "app returns to normal")
        check("app exits fullscreen when web toggles the active stat off", app.tab() == "stats" and app.loc("#softbar").is_visible() and "fullscreen" not in (app.attr("#app", "class") or ""), (app.tab(), app.attr("#app", "class")))

        # ---------- 13. Server-side todo editing syncs to the phone ----------
        app.press("ArrowLeft", "ArrowLeft")
        check("ArrowLeft twice from Stats reaches Todo for sync checks", app.tab() == "todo", app.tab())
        app.wait(lambda: app.text("#todo-state").startswith("SYNCED") and app.loc(".todo-row").count() == 3, 6, "todo initial sync")
        up_page.bring_to_front()
        up_page.goto(SRV + "/#todos", wait_until="load")
        up = P(up_page, log_path)
        up.loc('#todos .todo-form input[name="text"]').fill("Water the plants")
        up.loc("#todos .todo-form button").click()
        up_page.wait_for_url("**/?todo=added#todos", timeout=8000)
        up = P(up_page, log_path)
        check("web Todo panel adds a task via form with success alert", "Task added." in up.text(".alert") and "Water the plants" in up_page.content(), up.text(".alert"))
        page.bring_to_front()
        app.wait(lambda: app.loc(".todo-row").count() == 4 and "Water the plants" in app.loc(".todo-row .txt").all_inner_texts(), 6, "phone picks up web-added todo")
        check("phone Todo tab picks up web-added task via polling (no manual sync)", app.loc(".todo-row .txt").first.inner_text() == "Water the plants" and app.text("#todo-state").startswith("SYNCED"), app.loc(".todo-row .txt").all_inner_texts())

        # Draft protection: poll updates arriving while typing must not stomp the input.
        app.press("ArrowUp")
        check("ArrowUp from a non-first row moves focus up one row", (app.active() or {}).get("cls", "").endswith("todo-row focused") and app.text(".todo-row.focused .txt") == "Water the plants", app.active())
        app.press("ArrowUp")
        check("ArrowUp from first row focuses todo input for draft test", (app.active() or {}).get("id") == "todo-input", app.active())
        app.type("Draft stays")
        r = requests.post(SRV + "/api/todos", json={"text": "Second from web"}, timeout=3)
        check("API adds another task while phone is typing a draft", r.status_code == 201, r.text)
        app.wait(lambda: app.loc(".todo-row").count() == 5 and "Second from web" in app.loc(".todo-row .txt").all_inner_texts(), 6, "phone picks up second web todo")
        check("todo polling preserves in-progress draft text and input focus", app.loc("#todo-input").input_value() == "Draft stays" and (app.active() or {}).get("id") == "todo-input", (app.loc("#todo-input").input_value(), app.active()))
        app.press("Control+a", "Backspace", "Escape")

        items = requests.get(SRV + "/api/todos", timeout=3).json()["items"]
        water_id = next(i["id"] for i in items if i["text"] == "Water the plants")
        up_page.bring_to_front()
        up_page.goto(SRV + "/#todos", wait_until="load")
        up_row = up_page.locator(f'.todo-item:has(input[name="id"][value="{water_id}"])')
        check("web Todo row exposes inline edit and delete controls", up_row.locator(".todo-edit-input").count() == 1 and up_row.locator(".todo-save").count() == 1 and up_row.locator(".todo-del").count() == 1)
        up_row.locator(".todo-edit-input").fill("Water the ferns")
        up_row.locator(".todo-save").click()
        up_page.wait_for_url("**/?todo=edited#todos", timeout=8000)
        up = P(up_page, log_path)
        check("web Todo edit saves text and shows success alert", "Task text saved." in up.text(".alert") and 'value="Water the ferns"' in up_page.content(), up.text(".alert"))
        page.bring_to_front()
        app.wait(lambda: "Water the ferns" in app.loc(".todo-row .txt").all_inner_texts() and "Water the plants" not in app.loc(".todo-row .txt").all_inner_texts(), 6, "phone picks up edited todo")
        check("phone Todo tab picks up renamed task via polling", app.loc(".todo-row").count() == 5 and app.text("#todo-state").startswith("SYNCED"), app.loc(".todo-row .txt").all_inner_texts())

        up_page.bring_to_front()
        up_page.goto(SRV + "/#todos", wait_until="load")
        up_row = up_page.locator(f'.todo-item:has(input[name="id"][value="{water_id}"])')
        up_row.locator(".todo-check").click()
        up_page.wait_for_url("**/?todo=toggled#todos", timeout=8000)
        up = P(up_page, log_path)
        check("web Todo check button toggles done with success alert", "Task updated." in up.text(".alert") and " done" in (up_page.locator(".todo-item:has(input[name=\"id\"][value=\"%s\"])" % water_id).get_attribute("class") or ""), up.text(".alert"))
        page.bring_to_front()
        app.wait(lambda: app.js("var rows=document.querySelectorAll('#todo-list .todo-row');for(var i=0;i<rows.length;i++){var t=rows[i].querySelector('.txt');if(t&&t.textContent==='Water the ferns')return rows[i].className.indexOf('done')!==-1;}return false;"), 6, "phone picks up toggled todo")
        check("phone Todo tab picks up web toggle via polling", app.loc(".todo-row").count() == 5 and app.text("#todo-state").startswith("SYNCED"), app.loc(".todo-row .txt").all_inner_texts())

        up_page.bring_to_front()
        up_page.goto(SRV + "/#todos", wait_until="load")
        up_row = up_page.locator(f'.todo-item:has(input[name="id"][value="{water_id}"])')
        up_row.locator(".todo-del").click()
        up_page.wait_for_url("**/?todo=deleted#todos", timeout=8000)
        up = P(up_page, log_path)
        check("web Todo delete button removes task with success alert", "Task deleted." in up.text(".alert") and "Water the ferns" not in up_page.content(), up.text(".alert"))
        page.bring_to_front()
        app.wait(lambda: app.loc(".todo-row").count() == 4 and "Water the ferns" not in app.loc(".todo-row .txt").all_inner_texts(), 6, "phone picks up deleted todo")
        check("phone Todo tab picks up web deletion via polling", app.text("#todo-state").startswith("SYNCED") and requests.get(SRV + "/api/todos", timeout=3).json()["count"] == 4, app.loc(".todo-row .txt").all_inner_texts())

        # ---------- 14. Desktop landscape canvas + boot-time display sync ----------
        r = requests.post(SRV + "/api/display", json={"mode": "fullscreen", "view": "stats"}, timeout=3)
        check("API opens all-4 Stats fullscreen", r.status_code == 200 and r.json()["display"]["view"] == "stats" and r.json()["display"]["stat"] is None, r.text)
        app.wait(lambda: "fullscreen-all" in (app.attr("#app", "class") or "") and app.tab() == "stats", 5, "all-4 stats fullscreen")
        page.set_viewport_size({"width": 900, "height": 640})
        time.sleep(0.3)
        bounds = app.rect("#app")
        check("desktop landscape viewport shows unrotated 320x240 fullscreen canvas", abs(bounds["w"] - 320) <= 1 and abs(bounds["h"] - 240) <= 1 and abs((bounds["x"] + bounds["w"] / 2) - 450) <= 1.5 and abs((bounds["y"] + bounds["h"] / 2) - 320) <= 1.5, bounds)
        cards = [app.rect(q) for q in ("#card-cpu", "#card-ram", "#card-disk", "#card-uptime")]
        check("all-4 Stats fullscreen shows four cards inside the landscape canvas", all(app.loc(q).is_visible() for q in ("#card-cpu", "#card-ram", "#card-disk", "#card-uptime")) and all(c["x"] >= bounds["x"] - 0.5 and c["right"] <= bounds["right"] + 0.5 and c["y"] >= bounds["y"] - 0.5 and c["bottom"] <= bounds["bottom"] + 0.5 and c["w"] > 100 and c["h"] > 80 for c in cards), cards)
        app.shot("20-fullscreen-stats-all-landscape.png")
        app.press("ArrowDown")
        sel = app.attr("#app", "data-selected-stat")
        app.press("Enter")
        app.wait(lambda: "fullscreen-single" in (app.attr("#app", "class") or "") and app.attr("#app", "data-full-stat") == sel, 4, "select + open single stat fullscreen")
        check("ArrowDown selects a stat and Enter opens it fullscreen from all-4 view", "fullscreen-stat-" + sel in (app.attr("#app", "class") or "") and app.rect("#card-" + ("uptime" if sel == "uptime" else sel))["h"] >= 239, (sel, app.attr("#app", "class"), app.rect("#card-" + sel)))
        app.press("Escape")
        app.wait(lambda: app.attr("#app", "data-fullscreen") == "false" and display_api()["mode"] == "normal", 3, "normal after desktop single")
        app.press("ArrowLeft")
        check("ArrowLeft from Stats goes to GIF", app.tab() == "gif", app.tab())
        app.wait(lambda: app.text("#gif-status") == "LIVE" and app.loc("#gif-view").is_visible(), 5, "gif live before fullscreen")
        app.press("#")
        app.wait(lambda: "fullscreen-gif" in (app.attr("#app", "class") or "") and display_api().get("view") == "gif", 4, "fullscreen gif desktop")
        img_r, stage_r = app.rect("#gif-view"), app.rect("#gif-stage")
        check("desktop fullscreen GIF fills the 320x240 canvas (object-fit contain)", abs(img_r["w"] - 320) <= 1.5 and abs(img_r["h"] - 240) <= 1.5 and abs(stage_r["w"] - 320) <= 1.5 and abs(stage_r["h"] - 240) <= 1.5 and app.js("var i=document.getElementById('gif-view'); return getComputedStyle(i).objectFit==='contain' && i.naturalWidth>0;"), (img_r, stage_r))
        app.shot("21-fullscreen-gif-landscape.png")
        app.press("ArrowLeft")  # gif -> todo within fullscreen
        app.wait(lambda: "fullscreen-todo" in (app.attr("#app", "class") or "") and app.tab() == "todo" and display_api().get("view") == "todo", 4, "fullscreen todo desktop")
        check("ArrowLeft inside fullscreen switches to fullscreen Todo and syncs", app.attr("#app", "data-fullscreen") == "true" and app.loc("#todo-input").is_visible() and app.loc("#todo-list").is_visible() and app.loc("#hud").is_visible() is False and app.loc("#softbar").is_visible() is False, (app.attr("#app", "class"), app.loc("#hud").is_visible()))
        check("fullscreen Todo canvas fits 320x240 with input and list inside", abs(app.rect("#app")["w"] - 320) <= 1 and abs(app.rect("#app")["h"] - 240) <= 1 and app.rect("#todo-list")["h"] >= 120 and app.rect("#todo-input")["h"] <= 32, (app.rect("#app"), app.rect("#todo-list")))
        app.shot("22-fullscreen-todo-landscape.png")
        app.press("ArrowLeft")  # todo -> stats within fullscreen
        app.wait(lambda: "fullscreen-all" in (app.attr("#app", "class") or "") and app.tab() == "stats" and display_api().get("view") == "stats", 4, "fullscreen stats all desktop")
        check("ArrowLeft from fullscreen Todo opens fullscreen Stats", app.attr("#app", "data-fullscreen") == "true" and app.loc("#card-cpu").is_visible() and app.loc("#card-uptime").is_visible() and app.attr("#app", "data-full-stat") == "", (app.attr("#app", "class"), app.attr("#app", "data-full-stat")))
        app.press("Escape")
        app.wait(lambda: app.attr("#app", "data-fullscreen") == "false" and display_api()["mode"] == "normal", 3, "normal after desktop tour")
        check("Escape returns to normal portrait-ready app on desktop", app.loc("#hud").is_visible() and abs(app.rect("#app")["w"] - 240) <= 1 and abs(app.rect("#app")["h"] - 320) <= 1, app.rect("#app"))

        # Boot-time sync: server holds fullscreen gif; reload the phone page in portrait.
        page.set_viewport_size(VIEW)
        time.sleep(0.2)
        requests.post(SRV + "/api/display", json={"target": "gif"}, timeout=3)
        check("server display state set to fullscreen GIF before reload", display_api()["view"] == "gif", display_api())
        page.reload(wait_until="load")
        app.wait(lambda: "fullscreen-gif" in (app.attr("#app", "class") or "") and app.tab() == "gif" and app.attr("#app", "data-fullscreen") == "true", 5, "boot applies server fullscreen state")
        check("app boots directly into server-controlled fullscreen GIF", not app.loc("#hud").is_visible() and app.text("#toast").startswith("REMOTE: FULLSCREEN GIF"), (app.attr("#app", "class"), app.text("#toast")))
        requests.post(SRV + "/api/display", json={"mode": "normal"}, timeout=3)
        app.wait(lambda: app.attr("#app", "data-fullscreen") == "false" and app.loc("#hud").is_visible(), 5, "remote normal after reload")
        check("remote normal restores portrait HUD after reload", "fullscreen" not in (app.attr("#app", "class") or "") and app.tab() == "gif", (app.tab(), app.attr("#app", "class")))

        # ---------- server-side artifacts ----------
        meta = requests.get(SRV + "/api/latest", timeout=3).json()
        check("uploads/latest.gif + latest.json exist on disk", (data_dir / "uploads" / "latest.gif").is_file() and (data_dir / "uploads" / "latest.json").is_file())
        check("latest.json persists token/name", json.loads((data_dir / "uploads" / "latest.json").read_text())["token"] == meta["token"] and meta["name"] == "neon-orbit.gif")
        check("uploads/latest.gif equals last uploaded bytes", (data_dir / "uploads" / "latest.gif").read_bytes() == (E2E / "neon-orbit.gif").read_bytes())
        check("todos.json exists on disk", (data_dir / "todos.json").is_file())
        check("display.json exists on disk and records normal display state", (data_dir / "display.json").is_file() and json.loads((data_dir / "display.json").read_text())["mode"] == "normal", (data_dir / "display.json").read_text() if (data_dir / "display.json").is_file() else "missing")
        check("no page errors or console errors (cross-origin CORS ok)", not PAGE_ERRORS, PAGE_ERRORS)

        print("\nALL %d CHECKS PASSED" % len(results))
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
        if pw is not None:
            try:
                pw.stop()
            except Exception:
                pass
        for proc in (srv, static):
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except Exception:
                proc.kill()
        log_fh.close()


if __name__ == "__main__":
    try:
        main()
    except AssertionError as exc:
        print("\nE2E FAILURE:", exc)
        traceback.print_exc()
        sys.exit(1)
