"""Tests for the F90M Desk Deck companion server (stdlib unittest only).

Run from the project root:
    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import base64
import json
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))

import server as deck  # noqa: E402


class _NoRedirect(HTTPRedirectHandler):
    """Turn 3xx responses into HTTPError so tests can inspect Location."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


_NO_REDIRECT_OPENER = build_opener(_NoRedirect)

# 1x1 transparent GIF89a
TINY_GIF = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")
BOUNDARY = "----f90mdecktestboundary"


def multipart_body(filename: str = "party.gif", data: bytes = TINY_GIF, field: str = "gif") -> bytes:
    head = (
        f"--{BOUNDARY}\r\n"
        f'Content-Disposition: form-data; name="{field}"; filename="{filename}"\r\n'
        "Content-Type: image/gif\r\n\r\n"
    ).encode("utf-8")
    return head + data + f"\r\n--{BOUNDARY}--\r\n".encode("utf-8")


class ServerTestCase(unittest.TestCase):
    max_upload_mb = 0.01  # ~10 KB keeps oversize tests tiny

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="f90mdeck-test-"))
        self.max_bytes = int(self.max_upload_mb * 1024 * 1024)
        self.store = deck.DeckStore(self.tmp, self.max_bytes)
        self.httpd = deck.DeckServer(("127.0.0.1", 0), self.store, quiet=True)
        self.port = self.httpd.server_address[1]
        self.httpd.lan_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ----- helpers -----

    def request(self, method: str, path: str, body: bytes | None = None, headers: dict | None = None, follow: bool = True):
        req = Request(f"http://127.0.0.1:{self.port}{path}", data=body, method=method)
        for key, value in (headers or {}).items():
            req.add_header(key, value)
        opener = urlopen if follow else _NO_REDIRECT_OPENER.open
        try:
            with opener(req, timeout=5) as resp:
                return resp.status, dict(resp.headers.items()), resp.read()
        except HTTPError as exc:
            return exc.code, dict(exc.headers.items()), exc.read()

    def upload(self, data: bytes = TINY_GIF, filename: str = "party.gif", headers: dict | None = None, field: str = "gif", follow: bool = True):
        hdrs = {"Content-Type": f"multipart/form-data; boundary={BOUNDARY}"}
        hdrs.update(headers or {})
        return self.request("POST", "/upload", multipart_body(filename, data, field), hdrs, follow=follow)

    def get_json(self, path: str):
        status, headers, body = self.request("GET", path)
        return status, headers, json.loads(body.decode("utf-8"))

    def post_json(self, path: str, payload: dict):
        status, headers, body = self.request(
            "POST", path, json.dumps(payload).encode("utf-8"), {"Content-Type": "application/json"}
        )
        return status, headers, json.loads(body.decode("utf-8"))

    def post_form(self, path: str, fields: dict, accept_html: bool = True, follow: bool = True):
        from urllib.parse import urlencode

        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        if accept_html:
            headers["Accept"] = "text/html,application/xhtml+xml"
        body = urlencode(fields).encode("utf-8")
        return self.request("POST", path, body, headers, follow=follow)

    def get_page(self, path: str = "/"):
        status, headers, body = self.request("GET", path)
        return status, headers, body.decode("utf-8")


class UploadTests(ServerTestCase):
    def test_upload_page(self):
        status, headers, body = self.request("GET", "/")
        text = body.decode("utf-8")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["Content-Type"])
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), "*")
        self.assertIn("Drop a GIF onto the deck", text)
        self.assertIn('action="/upload"', text)
        self.assertIn('name="gif"', text)
        self.assertIn("/api/latest", text)
        self.assertNotIn("http://", text.replace(self.httpd.lan_url, ""))  # no external assets

    def test_initial_state_is_empty(self):
        status, headers, data = self.get_json("/api/latest")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertFalse(data["exists"])
        self.assertIsNone(data["token"])

        status, headers, body = self.request("GET", "/latest.gif")
        self.assertEqual(status, 404)
        self.assertIn("no-store", headers.get("Cache-Control", ""))

    def test_multipart_upload_roundtrip(self):
        status, headers, body = self.upload()
        self.assertEqual(status, 201, body)
        payload = json.loads(body.decode("utf-8"))
        self.assertTrue(payload["ok"])
        meta = payload["gif"]
        self.assertEqual(meta["name"], "party.gif")
        self.assertEqual(meta["size"], len(TINY_GIF))
        self.assertEqual(meta["url"], f"/latest.gif?v={meta['token']}")
        self.assertTrue(meta["exists"])

        # /latest.gif serves the exact bytes and is never cached
        status, headers, gif = self.request("GET", meta["url"])
        self.assertEqual(status, 200)
        self.assertEqual(gif, TINY_GIF)
        self.assertEqual(headers["Content-Type"], "image/gif")
        self.assertIn("no-store", headers["Cache-Control"])

        # /api/latest exposes the metadata the app polls
        status, _, latest = self.get_json("/api/latest")
        self.assertEqual(status, 200)
        self.assertTrue(latest["exists"])
        self.assertEqual(latest["token"], meta["token"])
        self.assertEqual(latest["name"], "party.gif")

        # Files land in uploads/ with the documented names
        self.assertEqual((self.tmp / "uploads" / "latest.gif").read_bytes(), TINY_GIF)
        self.assertTrue((self.tmp / "uploads" / "latest.json").is_file())
        stored = json.loads((self.tmp / "uploads" / "latest.json").read_text("utf-8"))
        self.assertEqual(stored["token"], meta["token"])

    def test_second_upload_changes_token(self):
        _, _, first = self.upload()
        token1 = json.loads(first)["gif"]["token"]
        _, _, second = self.upload(data=TINY_GIF + b"\x00", filename="second.gif")
        payload = json.loads(second)
        token2 = payload["gif"]["token"]
        self.assertNotEqual(token1, token2)
        self.assertEqual(payload["gif"]["name"], "second.gif")
        self.assertEqual(self.store.latest_gif(), TINY_GIF + b"\x00")

    def test_browser_form_upload_redirects(self):
        status, headers, body = self.upload(
            headers={"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"},
            follow=False,
        )
        self.assertEqual(status, 303)
        self.assertEqual(headers["Location"], "/?uploaded=1")
        self.assertEqual(body, b"")

        status, _, page = self.request("GET", "/?uploaded=1")
        text = page.decode("utf-8")
        self.assertEqual(status, 200)
        self.assertIn("GIF saved.", text)
        self.assertIn("/latest.gif?v=", text)
        self.assertIn("party.gif", text)

    def test_post_to_root_also_accepts_form(self):
        status, headers, _ = self.request(
            "POST",
            "/",
            multipart_body("root.gif"),
            {"Content-Type": f"multipart/form-data; boundary={BOUNDARY}", "Accept": "text/html"},
            follow=False,
        )
        self.assertEqual(status, 303)
        self.assertEqual(headers["Location"], "/?uploaded=1")
        self.assertTrue(self.store.latest_meta()["exists"])

    def test_rejects_non_gif(self):
        status, _, body = self.upload(data=b"not a gif at all", filename="fake.png")
        self.assertEqual(status, 400)
        self.assertIn("not a GIF", json.loads(body)["error"])
        self.assertFalse(self.store.latest_meta()["exists"])

    def test_rejects_non_gif_browser_with_page(self):
        status, headers, body = self.upload(data=b"nope", headers={"Accept": "text/html"})
        self.assertEqual(status, 400)
        self.assertIn("text/html", headers["Content-Type"])
        self.assertIn("Upload failed.", body.decode("utf-8"))

    def test_rejects_oversize(self):
        big = TINY_GIF + b"\x00" * (self.max_bytes + 10)
        status, _, body = self.upload(data=big)
        self.assertEqual(status, 413)
        self.assertIn("too large", json.loads(body)["error"].lower())

    def test_rejects_oversize_before_reading(self):
        huge_declared = b"x" * 5
        status, _, body = self.request(
            "POST",
            "/upload",
            huge_declared,
            {"Content-Type": "image/gif", "Content-Length": str(self.max_bytes + deck.MULTIPART_OVERHEAD_BYTES + 1)},
        )
        self.assertEqual(status, 413)
        self.assertFalse(self.store.latest_meta()["exists"])

    def test_rejects_missing_file_and_empty(self):
        status, _, body = self.request(
            "POST",
            "/upload",
            f"--{BOUNDARY}\r\nContent-Disposition: form-data; name=\"note\"\r\n\r\nhello\r\n--{BOUNDARY}--\r\n".encode(),
            {"Content-Type": f"multipart/form-data; boundary={BOUNDARY}"},
        )
        self.assertEqual(status, 400)
        self.assertIn("No GIF file", json.loads(body)["error"])

        status, _, _ = self.upload(data=b"")
        self.assertEqual(status, 400)

    def test_rejects_empty_raw_body(self):
        # urllib always sends Content-Length for bytes bodies; empty GIF data is a 400, not a hang.
        status, _, body = self.request("POST", "/upload", b"", {"Content-Type": "image/gif"})
        self.assertEqual(status, 400)
        self.assertFalse(json.loads(body)["ok"])

    def test_raw_gif_upload_with_name_query(self):
        status, _, body = self.request(
            "POST", "/upload?name=raw.gif", TINY_GIF, {"Content-Type": "image/gif"}
        )
        self.assertEqual(status, 201)
        meta = json.loads(body)["gif"]
        self.assertEqual(meta["name"], "raw.gif")
        self.assertEqual(meta["size"], len(TINY_GIF))

    def test_filename_is_sanitized(self):
        status, _, body = self.upload(filename="../../evil/<b>.gif")
        self.assertEqual(status, 201)
        name = json.loads(body)["gif"]["name"]
        self.assertNotIn("/", name)
        self.assertNotIn("..", name)
        self.assertNotIn("<", name)

    def test_metadata_survives_restart(self):
        _, _, body = self.upload(filename="keep.gif")
        token = json.loads(body)["gif"]["token"]
        # New store on the same folder, as after a server restart
        store2 = deck.DeckStore(self.tmp, self.max_bytes)
        meta = store2.latest_meta()
        self.assertTrue(meta["exists"])
        self.assertEqual(meta["token"], token)
        self.assertEqual(meta["name"], "keep.gif")
        self.assertEqual(store2.latest_gif(), TINY_GIF)

    def test_missing_meta_file_recovers_from_gif(self):
        self.upload()
        (self.tmp / "uploads" / "latest.json").unlink()
        store2 = deck.DeckStore(self.tmp, self.max_bytes)
        meta = store2.latest_meta()
        self.assertTrue(meta["exists"])
        self.assertEqual(meta["name"], "latest.gif")
        self.assertTrue((self.tmp / "uploads" / "latest.json").is_file())

    def test_unknown_route_404_has_cors(self):
        status, headers, body = self.request("GET", "/nope")
        self.assertEqual(status, 404)
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), "*")
        self.assertFalse(json.loads(body)["ok"])


class CorsTests(ServerTestCase):
    def test_preflight(self):
        status, headers, body = self.request(
            "OPTIONS",
            "/api/todos",
            headers={
                "Origin": "app://f90mdeck",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )
        self.assertEqual(status, 204)
        self.assertEqual(body, b"")
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), "*")
        self.assertIn("POST", headers["Access-Control-Allow-Methods"])
        self.assertIn("Content-Type", headers["Access-Control-Allow-Headers"])
        self.assertIn("Access-Control-Max-Age", headers)

    def test_private_network_header_echo(self):
        status, headers, _ = self.request(
            "OPTIONS",
            "/api/stats",
            headers={
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Private-Network": "true",
            },
        )
        self.assertEqual(status, 204)
        self.assertEqual(headers.get("Access-Control-Allow-Private-Network"), "true")

    def test_cors_present_on_errors_and_gets(self):
        for path in ("/api/stats", "/api/todos", "/api/latest", "/"):
            status, headers, _ = self.request("GET", path)
            self.assertEqual(status, 200, path)
            self.assertEqual(headers.get("Access-Control-Allow-Origin"), "*", path)
        status, headers, _ = self.request("POST", "/api/todos", b"{bad", {"Content-Type": "application/json"})
        self.assertEqual(status, 400)
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), "*")


class StatsTests(ServerTestCase):
    @unittest.skipIf(deck.psutil is None, "psutil not installed")
    def test_stats_shape(self):
        status, headers, data = self.get_json("/api/stats")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        for key in ("cpu", "ram", "disk", "uptime"):
            self.assertIn(key, data)
            self.assertIsInstance(data[key], (int, float))
        for key in ("cpu", "ram", "disk"):
            self.assertGreaterEqual(data[key], 0)
            self.assertLessEqual(data[key], 100)
        self.assertGreaterEqual(data["uptime"], 0)
        self.assertIsInstance(data["hostname"], str)
        self.assertIsInstance(data["time"], int)
        json.dumps(data)

    @unittest.skipIf(deck.psutil is not None, "only for environments without psutil")
    def test_stats_without_psutil_is_503(self):
        status, headers, data = self.get_json("/api/stats")
        self.assertEqual(status, 503)
        self.assertIn("psutil", data["error"])


class TodoTests(ServerTestCase):
    def test_empty_list(self):
        status, _, data = self.get_json("/api/todos")
        self.assertEqual(status, 200)
        self.assertEqual(data, {"items": [], "count": 0})

    def test_add_list_toggle(self):
        status, _, payload = self.post_json("/api/todos", {"text": "  Buy milk  "})
        self.assertEqual(status, 201)
        self.assertTrue(payload["ok"])
        item = payload["item"]
        self.assertEqual(item["text"], "Buy milk")
        self.assertFalse(item["done"])
        self.assertTrue(item["id"])
        self.assertTrue(item["created_at"].endswith("Z"))
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["items"], [item])

        status, _, payload2 = self.post_json("/api/todos", {"text": "Ship app"})
        self.assertEqual(status, 201)
        self.assertEqual(payload2["count"], 2)
        # newest first
        self.assertEqual([i["text"] for i in payload2["items"]], ["Ship app", "Buy milk"])

        status, _, listed = self.get_json("/api/todos")
        self.assertEqual(status, 200)
        self.assertEqual(listed["count"], 2)
        self.assertEqual(listed["items"], payload2["items"])

        status, _, toggled = self.post_json("/api/todos/toggle", {"id": item["id"]})
        self.assertEqual(status, 200)
        self.assertTrue(toggled["item"]["done"])
        self.assertEqual([i["text"] for i in toggled["items"]], ["Ship app", "Buy milk"])
        self.assertTrue(toggled["items"][1]["done"])

        status, _, toggled_back = self.post_json("/api/todos/toggle", {"id": item["id"]})
        self.assertEqual(status, 200)
        self.assertFalse(toggled_back["item"]["done"])

    def test_todo_validation(self):
        for bad in ({"text": ""}, {"text": "   "}, {}, {"text": None}):
            status, _, payload = self.post_json("/api/todos", bad)
            self.assertEqual(status, 400, bad)
            self.assertFalse(payload["ok"])
        status, _, payload = self.post_json("/api/todos", {"text": "x" * (deck.MAX_TODO_TEXT + 1)})
        self.assertEqual(status, 400)
        self.assertIn("too long", payload["error"])
        status, _, _ = self.request("POST", "/api/todos", b"{not json", {"Content-Type": "application/json"})
        self.assertEqual(status, 400)

    def test_toggle_unknown_and_invalid(self):
        status, _, payload = self.post_json("/api/todos/toggle", {"id": "missing"})
        self.assertEqual(status, 404)
        self.assertIn("not found", payload["error"].lower())
        status, _, _ = self.post_json("/api/todos/toggle", {})
        self.assertEqual(status, 400)

    def test_markup_is_stored_verbatim_and_returned_as_json(self):
        tricky = '<img src=x onerror="alert(1)"> & "quotes"'
        status, _, payload = self.post_json("/api/todos", {"text": tricky})
        self.assertEqual(status, 201)
        self.assertEqual(payload["item"]["text"], tricky)
        self.assertIn("onerror", self.get_json("/api/todos")[2]["items"][0]["text"])

    def test_todos_survive_restart(self):
        _, _, payload = self.post_json("/api/todos", {"text": "persist me"})
        self.post_json("/api/todos/toggle", {"id": payload["item"]["id"]})
        store2 = deck.DeckStore(self.tmp, self.max_bytes)
        items = store2.list_todos()["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["text"], "persist me")
        self.assertTrue(items[0]["done"])

    def test_corrupt_todos_file_does_not_crash(self):
        (self.tmp / "todos.json").write_text("{broken", "utf-8")
        store2 = deck.DeckStore(self.tmp, self.max_bytes)
        self.assertEqual(store2.list_todos(), {"items": [], "count": 0})

    def test_form_encoded_add_works_for_curl_convenience(self):
        status, _, body = self.request(
            "POST",
            "/api/todos",
            b"text=from+curl",
            {"Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(status, 201)
        self.assertEqual(json.loads(body)["item"]["text"], "from curl")

    def test_todo_cap(self):
        for i in range(deck.MAX_TODOS):
            self.store.add_todo("task %d" % i)
        with self.assertRaises(deck.TodoLimitReached):
            self.store.add_todo("one too many")
        status, _, payload = self.post_json("/api/todos", {"text": "one too many"})
        self.assertEqual(status, 409)
        self.assertIn("full", payload["error"].lower())

    def test_edit_todo_roundtrip_and_persistence(self):
        _, _, first = self.post_json("/api/todos", {"text": "Buy milk"})
        _, _, second = self.post_json("/api/todos", {"text": "Ship app"})
        milk_id = first["item"]["id"]
        self.post_json("/api/todos/toggle", {"id": milk_id})

        status, headers, payload = self.post_json("/api/todos/edit", {"id": milk_id, "text": "  Buy oat milk  "})
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), "*")
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["item"]["text"], "Buy oat milk")
        self.assertEqual(payload["item"]["id"], milk_id)
        self.assertTrue(payload["item"]["done"], "editing text must preserve done state")
        self.assertEqual([i["text"] for i in payload["items"]], ["Ship app", "Buy oat milk"])
        self.assertEqual(payload["count"], 2)
        self.assertEqual(second["item"]["text"], "Ship app")

        # Saved to todos.json and reloaded identically by a fresh store.
        raw = json.loads((self.tmp / "todos.json").read_text("utf-8"))
        self.assertEqual([i["text"] for i in raw["items"]], ["Ship app", "Buy oat milk"])
        store2 = deck.DeckStore(self.tmp, self.max_bytes)
        reloaded = store2.list_todos()["items"]
        self.assertEqual([i["text"] for i in reloaded], ["Ship app", "Buy oat milk"])
        self.assertTrue(reloaded[1]["done"])

        # Editing to the same text is a harmless no-op.
        status, _, same = self.post_json("/api/todos/edit", {"id": milk_id, "text": "Buy oat milk"})
        self.assertEqual(status, 200)
        self.assertEqual(same["items"], reloaded)

    def test_edit_todo_validation(self):
        _, _, first = self.post_json("/api/todos", {"text": "Keep me"})
        todo_id = first["item"]["id"]
        for bad in ({"id": todo_id, "text": ""}, {"id": todo_id, "text": "   "}, {"id": todo_id}, {"text": "x"}):
            status, _, payload = self.post_json("/api/todos/edit", bad)
            self.assertEqual(status, 400, bad)
            self.assertFalse(payload["ok"])
        status, _, payload = self.post_json("/api/todos/edit", {"id": todo_id, "text": "x" * (deck.MAX_TODO_TEXT + 1)})
        self.assertEqual(status, 400)
        self.assertIn("too long", payload["error"])
        status, _, payload = self.post_json("/api/todos/edit", {"id": "missing-id", "text": "New"})
        self.assertEqual(status, 404)
        self.assertIn("not found", payload["error"].lower())
        self.assertEqual(self.get_json("/api/todos")[2]["items"][0]["text"], "Keep me")

    def test_delete_todo_roundtrip(self):
        _, _, a = self.post_json("/api/todos", {"text": "Delete me"})
        _, _, b = self.post_json("/api/todos", {"text": "Keep me"})
        status, headers, payload = self.post_json("/api/todos/delete", {"id": a["item"]["id"]})
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), "*")
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["item"]["text"], "Delete me")
        self.assertEqual([i["text"] for i in payload["items"]], ["Keep me"])
        self.assertEqual(payload["count"], 1)
        self.assertEqual(self.get_json("/api/todos")[2]["items"], [b["item"]])
        self.assertEqual([i["text"] for i in json.loads((self.tmp / "todos.json").read_text("utf-8"))["items"]], ["Keep me"])

        status, _, missing = self.post_json("/api/todos/delete", {"id": a["item"]["id"]})
        self.assertEqual(status, 404)
        self.assertIn("not found", missing["error"].lower())
        status, _, _ = self.post_json("/api/todos/delete", {})
        self.assertEqual(status, 400)
        # Deleting the last todo leaves a valid empty list.
        self.post_json("/api/todos/delete", {"id": b["item"]["id"]})
        self.assertEqual(self.get_json("/api/todos")[2], {"items": [], "count": 0})

    def test_form_encoded_edit_and_delete_for_curl(self):
        _, _, first = self.post_json("/api/todos", {"text": "curl me"})
        todo_id = first["item"]["id"]
        status, _, body = self.request(
            "POST", "/api/todos/edit", f"id={todo_id}&text=edited+by+curl".encode(),
            {"Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["item"]["text"], "edited by curl")
        status, _, body = self.request(
            "POST", "/api/todos/delete", f"id={todo_id}".encode(),
            {"Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["count"], 0)

    def test_browser_forms_redirect_and_page_reflects_changes(self):
        # Add via the page's form
        status, headers, body = self.post_form("/api/todos", {"text": "Water plants"}, follow=False)
        self.assertEqual(status, 303)
        self.assertEqual(headers["Location"], "/?todo=added#todos")
        self.assertEqual(body, b"")
        page = self.get_page("/?todo=added#todos")[2]
        self.assertIn("Task added.", page)
        self.assertIn("1 open / 1 total", page)
        self.assertIn("Water plants", page)
        todo_id = self.get_json("/api/todos")[2]["items"][0]["id"]

        # Toggle via a form post
        status, headers, _ = self.post_form("/api/todos/toggle", {"id": todo_id}, follow=False)
        self.assertEqual(status, 303)
        self.assertEqual(headers["Location"], "/?todo=toggled#todos")
        page = self.get_page("/?todo=toggled#todos")[2]
        self.assertIn("Task updated.", page)
        self.assertIn("0 open / 1 total", page)

        # Edit text via a form post
        status, headers, _ = self.post_form("/api/todos/edit", {"id": todo_id, "text": "Water the ferns"}, follow=False)
        self.assertEqual(status, 303)
        self.assertEqual(headers["Location"], "/?todo=edited#todos")
        page = self.get_page("/?todo=edited#todos")[2]
        self.assertIn("Task text saved.", page)
        self.assertIn('value="Water the ferns"', page)
        self.assertNotIn("Water plants", page)

        # Missing id gives a page-level error redirect, not a JSON blob.
        status, headers, _ = self.post_form("/api/todos/edit", {"id": "nope", "text": "x"}, follow=False)
        self.assertEqual(status, 303)
        self.assertTrue(headers["Location"].startswith("/?todo_error="))
        page = self.get_page(headers["Location"])[2]
        self.assertIn("Todo failed.", page)

        # Delete via a form post
        status, headers, _ = self.post_form("/api/todos/delete", {"id": todo_id}, follow=False)
        self.assertEqual(status, 303)
        self.assertEqual(headers["Location"], "/?todo=deleted#todos")
        page = self.get_page("/?todo=deleted#todos")[2]
        self.assertIn("Task deleted.", page)
        self.assertIn("0 open / 0 total", page)
        self.assertNotIn("Water the ferns", page)
        self.assertEqual(self.get_json("/api/todos")[2]["count"], 0)

    def test_page_has_shared_todo_editor_and_escapes_markup(self):
        tricky = '<img src=x onerror="window.__x=1"> & "q"'
        self.post_json("/api/todos", {"text": tricky})
        todo_id = self.get_json("/api/todos")[2]["items"][0]["id"]
        status, _, html = self.get_page("/")
        self.assertEqual(status, 200)
        self.assertIn('action="/api/todos/edit"', html)
        self.assertIn('action="/api/todos/delete"', html)
        self.assertIn('action="/api/todos/toggle"', html)
        self.assertIn('action="/api/todos"', html)
        self.assertIn("SHARED TODO", html)
        self.assertNotIn("<img src=x onerror", html)
        self.assertIn("&lt;img src=x onerror=", html)
        self.assertIn(f'name="id" value="{todo_id}"', html)


class DisplayTests(ServerTestCase):
    def test_default_is_normal(self):
        status, headers, data = self.get_json("/api/display")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), "*")
        self.assertEqual(data["mode"], "normal")
        self.assertIsNone(data["view"])
        self.assertIsNone(data["stat"])
        self.assertEqual(data["rev"], 0)

    def test_explicit_fullscreen_and_rev_bump_only_on_change(self):
        status, _, payload = self.post_json(
            "/api/display", {"mode": "fullscreen", "view": "stats", "stat": "cpu"}
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        state = payload["display"]
        self.assertEqual((state["mode"], state["view"], state["stat"]), ("fullscreen", "stats", "cpu"))
        self.assertEqual(state["rev"], 1)
        self.assertTrue(state["updated_at"].endswith("Z"))
        self.assertEqual(self.get_json("/api/display")[2], state)

        # Re-posting the same state must not bump rev.
        same = self.post_json("/api/display", {"mode": "fullscreen", "view": "stats", "stat": "CPU"})[2]["display"]
        self.assertEqual(same["rev"], 1)

        # Switching metric bumps rev.
        ram = self.post_json("/api/display", {"mode": "fullscreen", "view": "stats", "stat": "ram"})[2]["display"]
        self.assertEqual((ram["stat"], ram["rev"]), ("ram", 2))

        # All-4 stats: stat is cleared.
        all4 = self.post_json("/api/display", {"mode": "fullscreen", "view": "stats"})[2]["display"]
        self.assertEqual((all4["view"], all4["stat"], all4["rev"]), ("stats", None, 3))

        # Non-stats views ignore any stat field.
        gif = self.post_json("/api/display", {"mode": "fullscreen", "view": "gif", "stat": "cpu"})[2]["display"]
        self.assertEqual((gif["view"], gif["stat"], gif["rev"]), ("gif", None, 4))
        todo = self.post_json("/api/display", {"mode": "fullscreen", "view": "todo"})[2]["display"]
        self.assertEqual((todo["view"], todo["stat"], todo["rev"]), ("todo", None, 5))

        # Normal mode clears view and stat.
        normal = self.post_json("/api/display", {"mode": "normal", "view": "gif", "stat": "ram"})[2]["display"]
        self.assertEqual((normal["mode"], normal["view"], normal["stat"], normal["rev"]), ("normal", None, None, 6))
        # And repeating normal is a no-op.
        self.assertEqual(self.post_json("/api/display", {"mode": "normal"})[2]["display"]["rev"], 6)

    def test_target_toggles(self):
        def post(target):
            return self.post_json("/api/display", {"target": target})[2]["display"]

        gif = post("gif")
        self.assertEqual((gif["mode"], gif["view"], gif["stat"], gif["rev"]), ("fullscreen", "gif", None, 1))
        off = post("gif")
        self.assertEqual((off["mode"], off["rev"]), ("normal", 2))

        cpu = post("cpu")
        self.assertEqual((cpu["mode"], cpu["view"], cpu["stat"], cpu["rev"]), ("fullscreen", "stats", "cpu", 3))
        # Toggling a different stat switches to it instead of exiting.
        ram = post("ram")
        self.assertEqual((ram["view"], ram["stat"], ram["rev"]), ("stats", "ram", 4))
        up = post("uptime")
        self.assertEqual((up["view"], up["stat"], up["rev"]), ("stats", "uptime", 5))
        # Toggling the active stat exits to normal.
        self.assertEqual(post("uptime")["mode"], "normal")

        stats = post("stats")
        self.assertEqual((stats["view"], stats["stat"], stats["rev"]), ("stats", None, 7))
        self.assertEqual(post("stats")["mode"], "normal")

        todo = post("todo")
        self.assertEqual((todo["view"], todo["stat"], todo["rev"]), ("todo", None, 9))
        self.assertEqual(post("todo")["mode"], "normal")
        self.assertEqual(post("normal")["rev"], 10)

    def test_validation_errors_leave_state_untouched(self):
        bad_payloads = [
            {},
            {"foo": "bar"},
            {"mode": "weird", "view": "gif"},
            {"mode": "fullscreen"},
            {"mode": "fullscreen", "view": "nope"},
            {"mode": "fullscreen", "view": "stats", "stat": "bogus"},
            {"target": "bogus"},
            {"target": ""},
        ]
        for payload in bad_payloads:
            status, headers, data = self.post_json("/api/display", payload)
            self.assertEqual(status, 400, payload)
            self.assertFalse(data["ok"], payload)
            self.assertEqual(headers.get("Access-Control-Allow-Origin"), "*")
        status, _, body = self.request("POST", "/api/display", b"[1,2]", {"Content-Type": "application/json"})
        self.assertEqual(status, 400)
        self.assertFalse(json.loads(body)["ok"])
        status, headers, _ = self.request("POST", "/api/display", b"", {"Content-Type": "application/json"})
        self.assertEqual(status, 400)
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), "*")
        state = self.get_json("/api/display")[2]
        self.assertEqual((state["mode"], state["rev"]), ("normal", 0))

    def test_display_persists_across_restart_and_recovers_from_corruption(self):
        self.post_json("/api/display", {"target": "disk"})
        raw = json.loads((self.tmp / "display.json").read_text("utf-8"))
        self.assertEqual((raw["mode"], raw["view"], raw["stat"], raw["rev"]), ("fullscreen", "stats", "disk", 1))
        store2 = deck.DeckStore(self.tmp, self.max_bytes)
        self.assertEqual(store2.get_display(), raw)
        # A fresh store continues the revision counter from disk.
        self.assertEqual(store2.set_display({"target": "disk"})["mode"], "normal")
        self.assertEqual(store2.get_display()["rev"], 2)

        (self.tmp / "display.json").write_text("{broken", "utf-8")
        store3 = deck.DeckStore(self.tmp, self.max_bytes)
        self.assertEqual(store3.get_display()["mode"], "normal")
        (self.tmp / "display.json").write_text(json.dumps({"mode": "fullscreen", "view": "bogus"}), "utf-8")
        store4 = deck.DeckStore(self.tmp, self.max_bytes)
        self.assertEqual(store4.get_display()["mode"], "normal")

    def test_page_display_panel_and_browser_forms(self):
        self.post_json("/api/todos", {"text": "Visible while remote controlled"})
        page = self.get_page("/")[2]
        self.assertIn("DECK DISPLAY", page)
        for target in ("normal", "stats", "cpu", "ram", "disk", "uptime", "todo", "gif"):
            self.assertIn(f'data-display-target="{target}"', page)
            self.assertIn(f'name="target" value="{target}"', page)
        self.assertIn("NORMAL (PORTRAIT, HUD VISIBLE)", page)
        self.assertIn('id="display-status-text"', page)

        status, headers, _ = self.post_form("/api/display", {"target": "ram"}, follow=False)
        self.assertEqual(status, 303)
        self.assertEqual(headers["Location"], "/?displayed=1#display")
        page = self.get_page("/?displayed=1#display")[2]
        self.assertIn("Display updated.", page)
        self.assertIn("FULLSCREEN / STATS / RAM", page)
        self.assertRegex(page, r'class="toggle-btn active" type="submit" data-display-target="ram" aria-pressed="true"')
        self.assertRegex(page, r'class="toggle-btn exit" type="submit" data-display-target="normal" aria-pressed="false"')

        status, headers, _ = self.post_form("/api/display", {"target": "ram"}, follow=False)
        self.assertEqual(status, 303)
        page = self.get_page("/?displayed=1#display")[2]
        self.assertIn("NORMAL (PORTRAIT, HUD VISIBLE)", page)
        self.assertRegex(page, r'class="toggle-btn exit active" type="submit" data-display-target="normal" aria-pressed="true"')

        # Invalid form input redirects back with a visible error.
        status, headers, _ = self.post_form("/api/display", {"mode": "fullscreen", "view": "nope"}, follow=False)
        self.assertEqual(status, 303)
        self.assertTrue(headers["Location"].startswith("/?display_error="))
        page = self.get_page(headers["Location"])[2]
        self.assertIn("Display change failed.", page)
        self.assertEqual(self.get_json("/api/display")[2]["mode"], "normal")

    def test_display_cors_preflight(self):
        status, headers, _ = self.request(
            "OPTIONS",
            "/api/display",
            headers={
                "Origin": "app://f90mdeck.local",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )
        self.assertEqual(status, 204)
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), "*")
        self.assertIn("POST", headers["Access-Control-Allow-Methods"])
        status, headers, body = self.post_json("/api/display", {"target": "gif"})
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), "*")
        self.assertEqual(body["display"]["view"], "gif")


class MultipartParserTests(unittest.TestCase):
    def test_parses_file_and_fields(self):
        body = (
            f"--{BOUNDARY}\r\n"
            'Content-Disposition: form-data; name="note"\r\n\r\n'
            "hello\r\n"
            f"--{BOUNDARY}\r\n"
            'Content-Disposition: form-data; name="gif"; filename="a b.gif"\r\n'
            "Content-Type: image/gif\r\n\r\n"
        ).encode() + TINY_GIF + f"\r\n--{BOUNDARY}--\r\n".encode()
        fields, files = deck.parse_multipart(body, BOUNDARY)
        self.assertEqual(fields, {"note": "hello"})
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0]["field"], "gif")
        self.assertEqual(files[0]["filename"], "a b.gif")
        self.assertEqual(files[0]["content_type"], "image/gif")
        self.assertEqual(files[0]["data"], TINY_GIF)

    def test_binary_data_with_crlf_bytes_survives(self):
        payload = b"\x00\xff\r\nGIF\r\n--not-the-boundary\r\n\x01"
        body = (
            f"--{BOUNDARY}\r\n"
            'Content-Disposition: form-data; name="gif"; filename="x.gif"\r\n\r\n'
        ).encode() + payload + f"\r\n--{BOUNDARY}--\r\n".encode()
        _, files = deck.parse_multipart(body, BOUNDARY)
        self.assertEqual(files[0]["data"], payload)

    def test_invalid_boundary_raises(self):
        with self.assertRaises(ValueError):
            deck.parse_multipart(b"anything", "")


if __name__ == "__main__":
    unittest.main()
