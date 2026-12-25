"""Browser consent and local OAuth credential rotation."""

import base64
import hashlib
import json
import os
import secrets
import sys
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import keyring
from filelock import FileLock
from platformdirs import user_cache_dir

SITE = "https://www.machgen.ai"
RESOURCE = SITE + "/api"
SERVICE = "machgen-cli"
ACCOUNT = SITE


def _lock() -> FileLock:
    root = Path(user_cache_dir(SERVICE))
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return FileLock(root / "auth.lock", timeout=30)


def _callback(state: str) -> tuple[HTTPServer, list[str]]:
    result: list[str] = []

    class Callback(BaseHTTPRequestHandler):
        timeout = 3

        def log_message(self, format, *args):
            # Browser requests contain the single-use authorization code.
            pass

        def do_GET(self):
            url = urlsplit(self.path)
            args = parse_qs(url.query)
            if url.path != "/callback" or args.get("state") != [state]:
                self.send_error(400)
                return
            code = args.get("code", [])
            ok = len(code) == 1 and "error" not in args
            result.append(code[0] if ok else "")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(
                b"Return to your terminal to finish signing in."
                if ok
                else b"Authorization declined."
            )

    return HTTPServer(("127.0.0.1", 0), Callback), result


def _exchange(client: httpx.Client, client_id: str, **grant: str) -> dict:
    response = client.post(
        "/api/v0/oauth/token",
        data={
            "client_id": client_id,
            "resource": RESOURCE,
            **grant,
        },
    )
    response.raise_for_status()
    data = response.json()
    if data.get("scope") != "regular" or data.get("token_type", "").lower() != "bearer":
        raise ValueError("The server did not grant regular API access.")
    return {
        "client_id": client_id,
        "access": data["access_token"],
        "refresh": data["refresh_token"],
        "expires": time.time() + int(data["expires_in"]),
    }


def login(client: httpx.Client) -> None:
    if os.getenv("MACHGEN_API_KEY"):
        raise ValueError("Unset MACHGEN_API_KEY before browser login.")
    metadata = (
        client.get("/.well-known/oauth-authorization-server").raise_for_status().json()
    )
    if "regular" not in metadata.get("scopes_supported", []):
        raise ValueError(
            "This server does not yet support regular OAuth. Use MACHGEN_API_KEY."
        )
    keyring.get_password(SERVICE, ACCOUNT)
    verifier = secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    state = secrets.token_urlsafe(32)
    listener, result = _callback(state)
    with listener:
        redirect = f"http://127.0.0.1:{listener.server_port}/callback"
        registered = (
            client.post(
                "/api/v0/oauth/register",
                json={
                    "client_name": "MachGen CLI",
                    "redirect_uris": [redirect],
                    "scope": "regular",
                },
            )
            .raise_for_status()
            .json()
        )
        client_id = registered["client_id"]
        url = (
            SITE
            + "/oauth/authorize?"
            + urlencode(
                {
                    "client_id": client_id,
                    "response_type": "code",
                    "redirect_uri": redirect,
                    "code_challenge_method": "S256",
                    "code_challenge": challenge,
                    "scope": "regular",
                    "resource": RESOURCE,
                    "state": state,
                }
            )
        )
        print("Complete sign-in in your browser.", file=sys.stderr)
        if not webbrowser.open(url):
            print("Open on this computer: " + url, file=sys.stderr)
        deadline = time.monotonic() + 180
        while not result:
            listener.timeout = deadline - time.monotonic()
            if listener.timeout <= 0:
                raise TimeoutError("Browser sign-in timed out.")
            listener.handle_request()
    if not result[0]:
        raise ValueError("Authorization declined.")
    session = _exchange(
        client,
        client_id,
        grant_type="authorization_code",
        code=result[0],
        redirect_uri=redirect,
        code_verifier=verifier,
    )
    with _lock():
        keyring.set_password(SERVICE, ACCOUNT, json.dumps(session))


def token(client: httpx.Client) -> str:
    api_key = os.getenv("MACHGEN_API_KEY")
    if api_key:
        return api_key
    # Re-read after acquiring the lock. Replaying a rotated refresh token
    # revokes the grant for every process sharing it.
    with _lock():
        raw = keyring.get_password(SERVICE, ACCOUNT)
        if not raw:
            raise ValueError("Run machgen auth login or set MACHGEN_API_KEY.")
        session = json.loads(raw)
        if session["expires"] <= time.time() + 90:
            session = _exchange(
                client,
                session["client_id"],
                grant_type="refresh_token",
                refresh_token=session["refresh"],
            )
            keyring.set_password(SERVICE, ACCOUNT, json.dumps(session))
        return session["access"]


def logout() -> None:
    if os.getenv("MACHGEN_API_KEY"):
        raise ValueError(
            "Unset MACHGEN_API_KEY to stop using the environment credential."
        )
    with _lock():
        if keyring.get_password(SERVICE, ACCOUNT):
            keyring.delete_password(SERVICE, ACCOUNT)
