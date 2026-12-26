"""Static checks for the packaged web app and the dist zip (stdlib only)."""

from __future__ import annotations

import io
import json
import re
import shutil
import struct
import subprocess
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "f90m-deck"
ZIP_PATH = ROOT / "dist" / "f90m-deck.zip"
WRAP_PATH = ROOT / "dist" / "f90m-deck-gerdapkg.zip"
APP_ORIGIN = "app://f90mdeck.local/manifest.webapp"


def png_size(path: Path):
    data = path.read_bytes()[:24]
    assert data[:8] == b"\x89PNG\r\n\x1a\n", f"{path} is not a PNG"
    width, height = struct.unpack(">II", data[16:24])
    return width, height


class SourceTreeTests(unittest.TestCase):
    def test_required_files_exist(self):
        for rel in (
            "manifest.webapp",
            "index.html",
            "css/app.css",
            "js/app.js",
            "icons/icon-56.png",
            "icons/icon-84.png",
            "icons/icon-112.png",
        ):
            self.assertTrue((APP / rel).is_file(), rel)
        self.assertTrue((ROOT / "server" / "server.py").is_file())
        self.assertTrue((ROOT / "server" / "requirements.txt").is_file())
        self.assertTrue((ROOT / "scripts" / "package.sh").is_file())
        self.assertTrue((ROOT / "README.md").is_file())
        self.assertTrue((ROOT / "tests" / "e2e_browser.py").is_file())
        for rel in ("test_server.py", "test_package.py"):
            self.assertTrue((ROOT / "tests" / rel).is_file(), rel)

    def test_no_junk_files_in_app(self):
        names = [p.name for p in APP.rglob("*")]
        for junk in (".DS_Store", "Thumbs.db", "desktop.ini"):
            self.assertNotIn(junk, names)
        self.assertFalse([n for n in names if n.endswith("~")])

    def test_manifest(self):
        raw = (APP / "manifest.webapp").read_text("utf-8")
        manifest = json.loads(raw)
        self.assertEqual(manifest["name"], "F90MDeck")
        self.assertLessEqual(len(manifest["name"]), 8, "JioStore name limit is 8 characters")
        self.assertEqual(manifest["version"], "1.0.0")
        self.assertIsInstance(manifest["description"], str)
        self.assertGreater(len(manifest["description"]), 10)
        self.assertEqual(manifest["type"], "web")
        self.assertEqual(manifest["launch_path"], "/index.html")
        self.assertIsInstance(manifest["developer"], dict)
        self.assertTrue(manifest["developer"].get("name"))
        self.assertIs(manifest.get("cursor"), False, "cursor:false keeps the D-pad out of emulated-cursor mode")
        icons = manifest["icons"]
        for size in ("56", "84", "112"):
            self.assertIn(size, icons)
            icon_path = APP / icons[size].lstrip("/")
            self.assertTrue(icon_path.is_file(), icons[size])
            self.assertEqual(png_size(icon_path), (int(size), int(size)), icons[size])
        self.assertIn("locales", manifest)

    def test_manifest_has_no_privileged_permissions(self):
        manifest = json.loads((APP / "manifest.webapp").read_text("utf-8"))
        for key in ("permissions", "systemXHR"):
            self.assertNotIn(key, manifest)
        required = set(manifest.get("permissions") or {})
        self.assertNotIn("systemXHR", required)
        self.assertNotIn("tcp-socket", required)

    def test_index_html(self):
        html = (APP / "index.html").read_text("utf-8")
        self.assertIn('href="css/app.css"', html)
        self.assertIn('src="js/app.js"', html)
        self.assertIn('<meta name="viewport"', html)
        self.assertIn('id="gif-view"', html)
        self.assertIn('type="file"', html)
        self.assertIn('accept="image/gif"', html)
        self.assertIn('id="server-url"', html)
        for tab in ("stats", "todo", "gif"):
            self.assertRegex(html, r'data-tab="%s"' % tab)
        # Every stat card is individually selectable (data-stat) and carries a
        # fullscreen-only sub line.
        for stat in ("cpu", "ram", "disk", "uptime"):
            self.assertRegex(html, r'data-stat="%s"' % stat)
        for stat in ("cpu", "ram", "disk"):
            self.assertIn(f'id="sub-{stat}"', html)
        # Self-contained: no external scripts/styles/fonts/images.
        self.assertNotRegex(html, r'(?:src|href)="https?://')
        self.assertNotIn("//cdn", html)
        self.assertNotIn("@import", html)

    def test_every_cached_element_id_exists_in_html(self):
        js = (APP / "js" / "app.js").read_text("utf-8")
        html = (APP / "index.html").read_text("utf-8")
        html_ids = set(re.findall(r'\bid="([^"]+)"', html))
        used_ids = set(re.findall(r"\bid\('([^']+)'\)", js))
        self.assertTrue(used_ids, "expected id('...') cache lookups in app.js")
        missing = sorted(used_ids - html_ids)
        self.assertEqual(missing, [], f"app.js looks up ids missing from index.html: {missing}")

    def test_js_is_es5_safe(self):
        js = (APP / "js" / "app.js").read_text("utf-8")
        # Strip comments and string literals before checking for modern syntax tokens.
        no_block = re.sub(r"/\*.*?\*/", "", js, flags=re.S)
        no_line = re.sub(r"(^|[^:])//[^\n]*", r"\1", no_block)
        code = re.sub(r"'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"", "''", no_line)
        forbidden = {
            "let": r"\blet\s+[A-Za-z_$]",
            "const": r"\bconst\s+[A-Za-z_$]",
            "arrow function": r"=>",
            "template literal": r"`",
            "class keyword": r"\bclass\s+[A-Za-z_$]",
            "async": r"\basync\b",
            "await": r"\bawait\b",
            "fetch": r"\bfetch\s*\(",
            "Promise": r"\bPromise\b",
            "default parameter": r"function\s*[A-Za-z0-9_]*\s*\([^)]*=",
            "spread/rest": r"\.\.\.",
            "optional chaining": r"\?\.",
            "nullish coalescing": r"\?\?",
            "Object.assign": r"\bObject\.assign\b",
            "Array.from": r"\bArray\.from\b",
            "for..of": r"\bfor\s*\([^)]*\bof\b",
            "includes": r"\.includes\s*\(",
            "startsWith": r"\.startsWith\s*\(",
            "padStart": r"\.padStart\s*\(",
        }
        for label, pattern in forbidden.items():
            self.assertIsNone(re.search(pattern, code), f"ES5-unsafe construct found in app.js: {label}")
        self.assertIn("XMLHttpRequest", js, "app.js should use XHR for Gecko 48")
        self.assertIn("'SoftLeft'", js)
        self.assertIn("'SoftRight'", js)
        # Landscape fullscreen + remote control + synced todo polling hooks.
        for needle in (
            "/api/display",
            "TODO_INTERVAL_MS",
            "startTodoPolling",
            "startDisplayPolling",
            "toggleFullscreenLocal",
            "fullscreen-single",
            "data-stat",
            "key === '#'",
        ):
            self.assertIn(needle, js, f"app.js should implement: {needle}")

    def test_js_uses_textcontent_not_innerhtml_for_data(self):
        js = (APP / "js" / "app.js").read_text("utf-8")
        self.assertNotIn("innerHTML", js)
        self.assertNotIn("document.write", js)
        self.assertNotIn("eval(", js)

    def test_css_is_gecko48_safe(self):
        css = (APP / "css" / "app.css").read_text("utf-8")
        stripped = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
        self.assertNotRegex(stripped, r"display\s*:\s*grid")
        self.assertNotRegex(stripped, r"(^|[;{\s])gap\s*:")
        self.assertNotRegex(stripped, r"(^|[;{\s])inset\s*:")
        self.assertNotRegex(stripped, r"\bclamp\s*\(")
        self.assertNotIn("var(--", stripped)
        self.assertNotIn("@import", stripped)
        self.assertNotRegex(stripped, r"url\(\s*['\"]?https?://")
        self.assertIn("max-width: 240px", stripped)
        self.assertIn("max-height: 320px", stripped)
        # Flexbox should carry the -webkit- fallback prefix for Gecko 48.
        self.assertIn("-webkit-flex", stripped)
        # Landscape fullscreen stage (CSS rotation on portrait viewports because
        # a packaged app cannot force device orientation).
        for needle in (
            "#app.fullscreen",
            "width: 320px",
            "height: 240px",
            "rotate(90deg)",
            "-webkit-transform: rotate(90deg)",
            "#app.fullscreen #hud",
            "#app.fullscreen #softbar",
            "fullscreen-stats",
            "fullscreen-single",
            "fullscreen-todo",
            "fullscreen-gif",
        ):
            self.assertIn(needle, stripped, f"app.css should implement fullscreen rule: {needle}")

    def test_node_syntax_check(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        result = subprocess.run([node, "--check", str(APP / "js" / "app.js")], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_readme_covers_required_workflows(self):
        readme = (ROOT / "README.md").read_text("utf-8")
        required = [
            "manifest.webapp",  # packaging at zip root
            "zip -r ../dist/f90m-deck.zip manifest.webapp index.html css js icons",
            "f90m-deck-gerdapkg.zip",  # GerdaPKG / OmniSD wrapper
            "zip -r /tmp/f90m-deck-gerdapkg.zip application.zip update.webapp metadata.json",
            "application.zip",
            "update.webapp",
            "metadata.json",
            "missing metadata file",
            "app://f90mdeck.local/manifest.webapp",
            "bash scripts/package.sh",
            "pip install psutil",
            "python3 -m pip install -r server/requirements.txt",
            "python3 server/server.py",
            "ufw allow 8080/tcp",
            "firewall-cmd --add-port=8080/tcp",
            "New-NetFirewallRule",
            "Greda OS",
            "GerdaPKG",
            "WebIDE",
            "sideloading",
            "cursor",
            "http://127.0.0.1:8080/api/stats",
            "http://127.0.0.1:8080/api/todos",
            "/api/latest",
            "/latest.gif",
            "/api/display",
            "/api/todos/edit",
            "/api/todos/delete",
            "display.json",
            "fullscreen-stats.svg",
            "fullscreen-gif.svg",
            "fullscreen-todo.svg",
            "pc-display-controls.svg",
            "Manual checklist",
            "- [ ]",
            "tests/e2e_browser.py",
            "python3 -m unittest discover -s tests -v",
            "psutil",
            "Cache-Control: no-store",
            "Access-Control-Allow-Origin: *",
            '"type": "web"',
        ]
        for needle in required:
            self.assertIn(needle, readme, f"README.md should mention: {needle!r}")
        # Folder tree must name every deliverable.
        tree_block = readme.split("## Folder tree", 1)[1].split("```", 2)[1]
        for name in (
            "manifest.webapp", "index.html", "css/", "app.css", "js/", "app.js",
            "icon-56.png", "icon-84.png", "icon-112.png", "package.sh", "server.py",
            "requirements.txt", "latest.gif", "latest.json", "todos.json", "display.json",
            "test_server.py", "test_package.py", "e2e_browser.py", "f90m-deck.zip",
            "f90m-deck-gerdapkg.zip",
        ):
            self.assertIn(name, tree_block, f"folder tree is missing {name}")
        # Screenshots referenced by the README must exist.
        for name in (
            "gif-tab.svg", "stats-tab.svg", "todo-tab.svg", "server-url-dialog.svg",
            "pc-upload-page.svg", "pc-display-controls.svg", "fullscreen-stats.svg",
            "fullscreen-gif.svg", "fullscreen-todo.svg",
        ):
            self.assertIn(f"docs/screenshots/{name}", readme)
            self.assertTrue((ROOT / "docs" / "screenshots" / name).is_file(), name)

    def test_max_line_length_sane(self):
        # Guard against accidentally truncated/garbled giant lines in the docs.
        readme = (ROOT / "README.md").read_text("utf-8")
        self.assertGreater(len(readme.splitlines()), 200)
        self.assertLess(max(len(line) for line in readme.splitlines()), 1400)

    def test_cleanup_upload_page_script_has_no_arrow_functions(self):
        # The PC upload page may use modern browsers, but keep its inline JS simple and safe too.
        text = (ROOT / "server" / "server.py").read_text("utf-8")
        start = text.index('UPLOAD_PAGE_JS = """')
        end = text.index('"""', start + len('UPLOAD_PAGE_JS = """'))
        page_js = text[start:end]
        self.assertNotIn("=>", page_js)
        self.assertNotIn("`", page_js)


class PackageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        script = ROOT / "scripts" / "package.sh"
        cls.result = subprocess.run(["bash", str(script)], capture_output=True, text=True, cwd=str(ROOT))
        if cls.result.returncode != 0:
            raise AssertionError(f"package.sh failed:\n{cls.result.stdout}\n{cls.result.stderr}")

    def test_zip_created_and_manifest_at_root(self):
        self.assertTrue(ZIP_PATH.is_file())
        with zipfile.ZipFile(ZIP_PATH) as zf:
            names = zf.namelist()
            self.assertIn("manifest.webapp", names)
            self.assertFalse(any(n.startswith("f90m-deck/") for n in names), "archive must not wrap files in a folder")
            self.assertTrue(all(not n.startswith("/") for n in names))
            expected = {
                "manifest.webapp",
                "index.html",
                "css/app.css",
                "js/app.js",
                "icons/icon-56.png",
                "icons/icon-84.png",
                "icons/icon-112.png",
            }
            self.assertTrue(expected.issubset(set(names)), expected - set(names))
            # No junk, no hidden temp files, no server code in the phone package.
            for n in names:
                self.assertNotIn(".DS_Store", n)
                self.assertFalse(n.startswith("__MACOSX"))
                self.assertNotIn("server", n.split("/"))
                self.assertNotIn(".tmp", n)
            manifest = json.loads(zf.read("manifest.webapp").decode("utf-8"))
            self.assertEqual(manifest["launch_path"], "/index.html")
            for icon in manifest["icons"].values():
                self.assertIn(icon.lstrip("/"), names)
            # The zip payload must match the current source files.
            for rel in expected:
                self.assertEqual(zf.read(rel), (APP / rel).read_bytes(), rel)

    def test_zip_is_fresh_after_rebuild(self):
        # Running the packager twice must replace (not append to) the archive.
        with zipfile.ZipFile(ZIP_PATH) as zf:
            first_count = len(zf.namelist())
        again = subprocess.run(["bash", str(ROOT / "scripts" / "package.sh")], capture_output=True, text=True, cwd=str(ROOT))
        self.assertEqual(again.returncode, 0, again.stderr)
        with zipfile.ZipFile(ZIP_PATH) as zf:
            self.assertEqual(len(zf.namelist()), first_count)
            self.assertEqual(len(set(zf.namelist())), first_count)

    def test_zip_integrity(self):
        with zipfile.ZipFile(ZIP_PATH) as zf:
            self.assertIsNone(zf.testzip())

    def test_gerdapkg_wrapper_is_omnisd_layout(self):
        """GerdaPKG / GAB / OmniSD / Wallace need application.zip + metadata.json (+ update.webapp)."""
        self.assertTrue(WRAP_PATH.is_file(), "run scripts/package.sh")
        with zipfile.ZipFile(WRAP_PATH) as zw:
            self.assertIsNone(zw.testzip())
            names = zw.namelist()
            self.assertEqual(sorted(names), ["application.zip", "metadata.json", "update.webapp"])
            self.assertFalse(any(n.endswith("/") for n in names), "wrapper entries must be plain root files")
            meta = json.loads(zw.read("metadata.json").decode("utf-8"))
            self.assertEqual(meta["version"], 1)
            self.assertEqual(meta["manifestURL"], APP_ORIGIN)
            self.assertTrue(meta["manifestURL"].startswith("app://"))
            self.assertTrue(meta["manifestURL"].endswith("/manifest.webapp"))
            # Present as documented by OmniSD (an empty file is allowed).
            self.assertEqual(zw.read("update.webapp"), b"")
            # application.zip must be byte-identical to the plain WebIDE package.
            self.assertEqual(zw.read("application.zip"), ZIP_PATH.read_bytes())
            app_bytes = zw.read("application.zip")
        with zipfile.ZipFile(io.BytesIO(app_bytes)) as za:
            self.assertIsNone(za.testzip())
            inner = za.namelist()
            self.assertIn("manifest.webapp", inner, "application.zip needs manifest.webapp at its root")
            self.assertFalse(any(n.startswith("f90m-deck/") for n in inner))
            manifest = json.loads(za.read("manifest.webapp").decode("utf-8"))
            self.assertEqual(manifest["launch_path"], "/index.html")
            self.assertEqual(manifest["type"], "web")
            for rel in (
                "manifest.webapp",
                "index.html",
                "css/app.css",
                "js/app.js",
                "icons/icon-56.png",
                "icons/icon-84.png",
                "icons/icon-112.png",
            ):
                self.assertIn(rel, inner)
                self.assertEqual(za.read(rel), (APP / rel).read_bytes(), rel)
            for forbidden in ("metadata.json", "update.webapp", "application.zip", "todos.json", "server.py"):
                self.assertNotIn(forbidden, inner, f"{forbidden} must not be nested inside application.zip")

    def test_gerdapkg_wrapper_is_fresh_after_rebuild(self):
        with zipfile.ZipFile(WRAP_PATH) as zw:
            first = zw.namelist()
        again = subprocess.run(
            ["bash", str(ROOT / "scripts" / "package.sh")], capture_output=True, text=True, cwd=str(ROOT)
        )
        self.assertEqual(again.returncode, 0, again.stderr)
        with zipfile.ZipFile(WRAP_PATH) as zw:
            self.assertEqual(zw.namelist(), first)
            self.assertEqual(zw.read("application.zip"), ZIP_PATH.read_bytes())
        # No staging leftovers next to the built archives.
        leftovers = [p.name for p in (ROOT / "dist").iterdir() if p.name.startswith(".") or p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])


if __name__ == "__main__":
    unittest.main()
