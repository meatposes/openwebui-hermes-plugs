"""Keep Hermes Media's dashboard login alive, so Open WebUI never gets logged out of Hermes.

Hermes Media (and Hermes Commands, which uses Hermes Media's settings) sign in to the Hermes
dashboard with a refresh token. The filter renews that token whenever a Hermes model answers, but a
token that goes unused for 30 days expires, and the filter shows "dashboard login expired".

Run this once a day. Each run signs in to the dashboard with its username and password, gets a new
refresh token, and saves it into Hermes Media's settings through Open WebUI's API. It works even if
the saved token has already expired. It prints nothing when it works, and one line when it fails,
so it suits a Hermes cron job (`--no-agent`: empty output sends nothing) or any other scheduler.

Settings, from the environment or from a KEY=value file (`renew_refresh_token.env` next to this
script, or the path in RENEW_CONFIG). The environment wins.

  HERMES_DASHBOARD_URL        dashboard address, e.g. http://127.0.0.1:9119 when run inside Hermes
  OPENWEBUI_URL               Open WebUI address, e.g. http://openwebui-host:3000
  OPENWEBUI_API_KEY_FILE      file holding an Open WebUI admin API key (or OPENWEBUI_API_KEY)
  HERMES_MEDIA_FUNCTION_ID    Hermes Media's function id in Open WebUI (default hermes_media)
  HERMES_DASHBOARD_BASIC_AUTH_USERNAME, HERMES_DASHBOARD_BASIC_AUTH_PASSWORD
                              the dashboard login. Inside the Hermes container these are already
                              set; Hermes cron hides them from scripts, so they are also read from
                              the container's environment (/run/s6/container_environment).

The API key only needs this one path; in Open WebUI you can limit API keys to it:
Admin Panel > Settings > General > API Keys > Endpoint Restrictions =
/api/v1/functions/id/hermes_media/valves
"""
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request

RT_COOKIE = "hermes_session_rt"
REFRESH_TTL_DAYS = 30  # Hermes dashboard (basic login): a refresh token lasts 30 days
S6_ENV = "/run/s6/container_environment"


class Fail(Exception):
    pass


def read(path):
    with open(path) as f:
        return f.read()


def load_settings(environ=os.environ, script_dir=os.path.dirname(os.path.abspath(__file__))):
    settings = {}
    path = environ.get("RENEW_CONFIG") or os.path.join(script_dir, "renew_refresh_token.env")
    try:
        for line in read(path).splitlines():
            key, sep, value = line.strip().partition("=")
            if sep and not key.startswith("#"):
                settings[key.strip()] = value.strip().strip('"').strip("'")
    except OSError:
        pass
    for key, value in environ.items():
        if value:
            settings[key] = value
    return settings


def setting(settings, name, default=""):
    if settings.get(name):
        return settings[name]
    try:
        return read(os.path.join(S6_ENV, name)).strip()
    except OSError:
        return default


def call(method, url, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json", **(headers or {})})
    return urllib.request.urlopen(req, timeout=30)


def new_refresh_token(dashboard, user, password):
    if not user or not password:
        raise Fail("dashboard username or password not found")
    try:
        resp = call("POST", f"{dashboard}/auth/password-login",
                    {"provider": "basic", "username": user, "password": password})
    except urllib.error.HTTPError as exc:
        raise Fail({401: "dashboard rejected the username or password",
                    404: "dashboard does not use username/password login",
                    429: "dashboard login rate-limited"}.get(exc.code, f"dashboard login HTTP {exc.code}"))
    cookie_rt = ""
    for header in resp.headers.get_all("Set-Cookie") or []:
        name, _, rest = header.partition("=")
        if name.strip().endswith(RT_COOKIE):
            cookie_rt = rest.split(";", 1)[0]
    if not cookie_rt:
        raise Fail("dashboard login returned no refresh token")
    try:
        data = json.load(call("POST", f"{dashboard}/auth/native/refresh", {"refresh_token": cookie_rt}))
    except urllib.error.HTTPError as exc:
        raise Fail(f"dashboard token exchange HTTP {exc.code}")
    token = data.get("refresh_token") or ""
    if not token:
        raise Fail("dashboard token exchange returned no refresh token")
    return token


def save(openwebui, function_id, api_key, token):
    valves_url = f"{openwebui}/api/v1/functions/id/{function_id}/valves"
    auth = {"Authorization": f"Bearer {api_key}"}
    try:
        valves = json.load(call("GET", valves_url, headers=auth)) or {}
        if not valves.get("dashboard_url"):
            raise Fail("Hermes Media has no Dashboard URL set in Open WebUI")
        valves["refresh_token"] = token
        call("POST", f"{valves_url}/update", valves, headers=auth)
        check = json.load(call("GET", valves_url, headers=auth)) or {}
    except urllib.error.HTTPError as exc:
        raise Fail({401: "Open WebUI rejected the API key",
                    403: "Open WebUI refused the API key for this path",
                    404: f"Open WebUI has no function {function_id}"}.get(exc.code, f"Open WebUI HTTP {exc.code}"))
    if hashlib.sha256((check.get("refresh_token") or "").encode()).digest() != hashlib.sha256(token.encode()).digest():
        raise Fail("Open WebUI did not keep the new token")


def renew(settings):
    dashboard = setting(settings, "HERMES_DASHBOARD_URL").rstrip("/")
    openwebui = setting(settings, "OPENWEBUI_URL").rstrip("/")
    if not dashboard or not openwebui:
        raise Fail("set HERMES_DASHBOARD_URL and OPENWEBUI_URL")
    api_key = setting(settings, "OPENWEBUI_API_KEY")
    key_file = setting(settings, "OPENWEBUI_API_KEY_FILE")
    if not api_key and key_file:
        try:
            api_key = read(key_file).strip()
        except OSError:
            raise Fail(f"cannot read the Open WebUI API key file {key_file}")
    if not api_key:
        raise Fail("set OPENWEBUI_API_KEY_FILE or OPENWEBUI_API_KEY")
    token = new_refresh_token(dashboard, setting(settings, "HERMES_DASHBOARD_BASIC_AUTH_USERNAME"),
                              setting(settings, "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD"))
    save(openwebui, setting(settings, "HERMES_MEDIA_FUNCTION_ID", "hermes_media"), api_key, token)


def main(settings=None, retry_wait=60):
    settings = load_settings() if settings is None else settings
    state = setting(settings, "RENEW_STATE_FILE",
                    os.path.join(os.path.dirname(os.path.abspath(__file__)), ".renew_refresh_token.last"))
    error = None
    for attempt in range(2):
        try:
            renew(settings)
            try:
                with open(state, "w") as f:
                    f.write(str(time.time()))
            except OSError:
                pass  # only used to date the failure message
            return 0
        except Fail as exc:
            error = str(exc)
        except urllib.error.URLError as exc:
            error = f"cannot reach {exc.reason}"
        except Exception as exc:  # never fail silently: this line is the only signal
            error = f"{type(exc).__name__}: {exc}"[:200]
        if attempt == 0 and retry_wait:
            time.sleep(retry_wait)
    try:
        lapse = time.strftime("%b %d", time.gmtime(float(read(state)) + REFRESH_TTL_DAYS * 86400))
    except (OSError, ValueError):
        lapse = "an unknown date"
    print(f"Hermes Media login renewal failed: {error}. Open WebUI loses the Hermes dashboard around {lapse}.")
    return 1


if __name__ == "__main__":
    main()
    sys.exit(0)  # a failure is reported by the printed line; exit 0 keeps the scheduler from sending a second notice
