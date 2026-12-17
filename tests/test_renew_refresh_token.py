"""Unit tests for renew_refresh_token.py, with one small HTTP server standing in for both the Hermes
dashboard and Open WebUI:

    python3 -m unittest discover -s tests
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import renew_refresh_token as rrt  # noqa: E402

API_KEY = "sk-test"


class Fake:
    """Dashboard + Open WebUI. Each login hands out a new token."""

    def __init__(self):
        self.valves = {"dashboard_url": "http://hermes:9119", "refresh_token": "old"}
        self.logins = 0
        self.login_status = 200
        self.keep_token = True


def handler_for(fake):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, status, body=None, headers=()):
            self.send_response(status)
            for k, v in headers:
                self.send_header(k, v)
            self.end_headers()
            if body is not None:
                self.wfile.write(json.dumps(body).encode())

        def body(self):
            return json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")

        def authorized(self):
            return self.headers.get("Authorization") == f"Bearer {API_KEY}"

        def do_POST(self):
            data = self.body()
            if self.path == "/auth/password-login":
                if fake.login_status != 200:
                    return self.reply(fake.login_status, {})
                if (data.get("username"), data.get("password")) != ("admin", "pw"):
                    return self.reply(401, {})
                fake.logins += 1
                return self.reply(200, {}, [("Set-Cookie", f"hermes_session_rt=cookie{fake.logins}; HttpOnly")])
            if self.path == "/auth/native/refresh":
                return self.reply(200, {"access_token": "a", "refresh_token": "new-" + data["refresh_token"]})
            if self.path == "/api/v1/functions/id/hermes_media/valves/update":
                if not self.authorized():
                    return self.reply(401, {})
                if fake.keep_token:
                    fake.valves = data
                return self.reply(200, fake.valves)
            self.reply(404, {})

        def do_GET(self):
            if self.path == "/api/v1/functions/id/hermes_media/valves":
                return self.reply(200, fake.valves) if self.authorized() else self.reply(401, {})
            self.reply(404, {})

    return Handler


class RenewTests(unittest.TestCase):
    def setUp(self):
        self.fake = Fake()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(self.fake))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{self.server.server_port}"
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = {
            "HERMES_DASHBOARD_URL": url, "OPENWEBUI_URL": url, "OPENWEBUI_API_KEY": API_KEY,
            "HERMES_DASHBOARD_BASIC_AUTH_USERNAME": "admin", "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD": "pw",
            "RENEW_STATE_FILE": os.path.join(self.tmp.name, "last"),
        }

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def run_main(self, settings):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = rrt.main(settings, retry_wait=0)
        return code, out.getvalue()

    def test_success_saves_new_token_and_prints_nothing(self):
        code, out = self.run_main(self.settings)
        self.assertEqual((code, out), (0, ""))
        self.assertEqual(self.fake.valves["refresh_token"], "new-cookie1")
        self.assertEqual(self.fake.valves["dashboard_url"], "http://hermes:9119")  # other settings kept
        self.assertTrue(os.path.exists(self.settings["RENEW_STATE_FILE"]))

    def test_works_when_saved_token_already_expired(self):
        self.fake.valves["refresh_token"] = "expired"
        self.assertEqual(self.run_main(self.settings)[0], 0)
        self.assertEqual(self.fake.valves["refresh_token"], "new-cookie1")

    def test_wrong_password_one_line_after_retry(self):
        code, out = self.run_main({**self.settings, "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD": "bad"})
        self.assertEqual(code, 1)
        self.assertEqual(out.count("\n"), 1)
        self.assertIn("rejected the username or password", out)
        self.assertEqual(self.fake.valves["refresh_token"], "old")

    def test_bad_api_key(self):
        code, out = self.run_main({**self.settings, "OPENWEBUI_API_KEY": "sk-wrong"})
        self.assertEqual(code, 1)
        self.assertIn("Open WebUI rejected the API key", out)
        self.assertEqual(self.fake.logins, 2)  # one retry

    def test_save_not_kept_is_a_failure(self):
        self.fake.keep_token = False
        code, out = self.run_main(self.settings)
        self.assertEqual(code, 1)
        self.assertIn("did not keep the new token", out)

    def test_failure_message_dates_the_lapse_from_last_success(self):
        with open(self.settings["RENEW_STATE_FILE"], "w") as f:
            f.write("0")  # 1970-01-01 + 30 days
        self.fake.login_status = 429
        out = self.run_main(self.settings)[1]
        self.assertIn("rate-limited", out)
        self.assertIn("Jan 31", out)

    def test_missing_settings(self):
        code, out = self.run_main({"RENEW_STATE_FILE": self.settings["RENEW_STATE_FILE"]})
        self.assertEqual(code, 1)
        self.assertIn("set HERMES_DASHBOARD_URL and OPENWEBUI_URL", out)

    def test_config_file_and_environment(self):
        path = os.path.join(self.tmp.name, "renew.env")
        with open(path, "w") as f:
            f.write("# comment\nOPENWEBUI_URL=http://from-file\nHERMES_DASHBOARD_URL='http://dash'\n")
        settings = rrt.load_settings({"RENEW_CONFIG": path, "OPENWEBUI_URL": "http://from-env"})
        self.assertEqual(settings["OPENWEBUI_URL"], "http://from-env")
        self.assertEqual(settings["HERMES_DASHBOARD_URL"], "http://dash")


if __name__ == "__main__":
    unittest.main()
