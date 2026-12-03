#!/usr/bin/env python3
"""One-time TION login helper.

The TION cloud requires a Yandex SmartCaptcha token for password login, and the
backend only accepts tokens issued for the origin ``https://localhost`` (port
443). That is why this helper runs a tiny HTTPS server on the user's own
machine, lets the user solve the captcha in a browser, performs the login and
prints a refresh token for the Home Assistant integration.

Usage:

    sudo python3 tion_login.py
    # or, if 443 is already in use:
    sudo python3 tion_login.py --port 443

The helper only uses the Python standard library. The self-signed certificate
is generated with ``openssl`` on first run.
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import http.server
import os
import queue
import secrets
import ssl
import string
import subprocess
import sys
import tempfile
import threading
import urllib.request
import webbrowser

BASE_URL = "https://api-v4.magicair.tion.ru:5000"
SERVICE = "api.v1.user.account.AccountService"
SITEKEY = "ysc1_1957yv82UnvMkTSRqfnjpTYhNHo8TUSsbhbHdZCrb4b4a76f"
LOGIN_TYPE = 5

HERE = os.path.dirname(os.path.abspath(__file__))
CERT = os.path.join(tempfile.gettempdir(), "tion_login_localhost.pem")
KEY = os.path.join(tempfile.gettempdir(), "tion_login_localhost.key")

CAPTCHA_HTML = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>TION: вход</title>
<style>
  body {{ font: 16px/1.5 -apple-system, sans-serif; margin: 28px; max-width: 640px; }}
  #captcha {{ margin: 16px 0; }}
  #status {{ color: #555; }}
  #diag {{ color: #a33; font-size: 13px; white-space: pre-wrap; }}
</style>
</head>
<body>
<h1>Вход в TION</h1>
<p>Пройдите проверку. Токен автоматически отправится в терминал, браузер можно закрыть.</p>
<div id="captcha"></div>
<p id="status">загрузка капчи…</p>
<p id="diag"></p>
<script>
const SITEKEY = "{sitekey}";
let widgetId = null;
let loaded = false;

function status(text) {{
  document.getElementById("status").textContent = text;
}}
function diag(text) {{
  document.getElementById("diag").textContent = text;
}}
async function onToken(token) {{
  status("готово, вернитесь в терминал");
  try {{
    await fetch("/token", {{ method: "POST", body: token }});
  }} catch (err) {{
    diag("Не удалось отправить токен: " + err);
  }}
}}
function boot() {{
  if (!window.smartCaptcha) return false;
  if (widgetId !== null) return true;
  loaded = true;
  widgetId = window.smartCaptcha.render(document.getElementById("captcha"), {{
    sitekey: SITEKEY, hl: "ru", webview: true, invisible: true,
    hideShield: true, shieldPosition: "bottom-right",
    callback: onToken,
  }});
  window.smartCaptcha.subscribe(widgetId, "token-expired", () => status("токен истёк, обновите страницу"));
  status("пройдите проверку");
  window.smartCaptcha.execute(widgetId);
  return true;
}}
function loadScript(src) {{
  const script = document.createElement("script");
  script.src = src;
  script.onload = () => {{
    if (boot()) return;
    setTimeout(() => {{ if (!boot()) diag("Скрипт капчи загрузился, но виджет не создался."); }}, 500);
  }};
  script.onerror = () => diag("Не удалось загрузить " + src);
  document.head.appendChild(script);
}}
function start() {{
  loadScript("https://smartcaptcha.cloud.yandex.ru/captcha.js?render=onload");
  let tries = 0;
  const timer = setInterval(() => {{
    tries += 1;
    if (boot() || loaded) {{ clearInterval(timer); return; }}
    if (tries === 10) {{
      diag("Капча не загрузилась за 5 секунд. Проверьте блокировщик рекламы, DNS " +
        "или откройте страницу в приватном окне. Запасной домен: smartcaptcha.yandexcloud.net");
      loadScript("https://smartcaptcha.yandexcloud.net/captcha.js?render=onload");
    }}
    if (tries > 20) clearInterval(timer);
  }}, 500);
}}
window.addEventListener("load", start);
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Minimal protobuf helpers (only what the login flow needs)
# ---------------------------------------------------------------------------

def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _tag(field: int, wire: int) -> bytes:
    return _varint((field << 3) | wire)


def pb_int(field: int, value: int) -> bytes:
    return _tag(field, 0) + _varint(value)


def pb_bytes(field: int, value: bytes) -> bytes:
    return _tag(field, 2) + _varint(len(value)) + value


def pb_str(field: int, value: str) -> bytes:
    return pb_bytes(field, value.encode())


def pb_parse(data: bytes):
    """Yield (field, wire, value) where value is int for varints, bytes otherwise."""
    index = 0
    while index < len(data):
        key, index = _read_varint(data, index)
        field, wire = key >> 3, key & 0x07
        if wire == 0:
            value, index = _read_varint(data, index)
        elif wire == 2:
            length, index = _read_varint(data, index)
            value = data[index:index + length]
            index += length
        elif wire == 5:
            value = data[index:index + 4]
            index += 4
        elif wire == 1:
            value = data[index:index + 8]
            index += 8
        else:
            raise ValueError(f"unsupported wire type {wire}")
        yield field, wire, value


def _read_varint(data: bytes, index: int) -> tuple[int, int]:
    shift = result = 0
    while True:
        byte = data[index]
        index += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, index
        shift += 7


def pb_field(data: bytes, number: int):
    for field, wire, value in pb_parse(data):
        if field == number:
            return value
    return None


class LoginError(Exception):
    """Raised when the cloud rejects the request."""


def rpc(method: str, body: bytes) -> bytes:
    payload = b"\x00" + len(body).to_bytes(4, "big") + body
    request = urllib.request.Request(
        f"{BASE_URL}/{SERVICE}/{method}",
        data=payload,
        headers={
            "Content-Type": "application/grpc-web+proto",
            "Accept": "application/grpc-web+proto",
            "X-Grpc-Web": "1",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        raw = response.read()
        status = response.headers.get("grpc-status", "0")
        message = response.headers.get("grpc-message")
    if status != "0":
        raise LoginError(message or f"grpc-status {status}")
    # Skip the 5 byte gRPC-web frame header; trailers arrive as a second frame.
    if len(raw) < 5:
        raise LoginError("empty response")
    length = int.from_bytes(raw[1:5], "big")
    return raw[5:5 + length]


def error_of(response: bytes) -> str | None:
    error = pb_field(response, 2)
    if error is None:
        return None
    message = pb_field(error, 2)
    code = pb_field(error, 1)
    return (message.decode() if isinstance(message, bytes) else "") or f"error code {code}"


def random_challenge() -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(20))


# ---------------------------------------------------------------------------
# Captcha server
# ---------------------------------------------------------------------------

class CaptchaServer(threading.Thread):
    def __init__(self, port: int) -> None:
        super().__init__(daemon=True)
        self.port = port
        self.tokens: queue.Queue[str] = queue.Queue(maxsize=1)
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:  # silence access log
                pass

            def do_GET(self) -> None:  # noqa: N802
                body = CAPTCHA_HTML.format(sitekey=SITEKEY).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", 0))
                token = self.rfile.read(length).decode().strip()
                self.send_response(204)
                self.end_headers()
                try:
                    outer.tokens.put_nowait(token)
                except queue.Full:
                    pass

        self.httpd = http.server.HTTPServer(("127.0.0.1", port), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(CERT, KEY)
        self.httpd.socket = context.wrap_socket(self.httpd.socket, server_side=True)

    def run(self) -> None:
        self.httpd.serve_forever()


def ensure_certificate() -> None:
    if os.path.exists(CERT) and os.path.exists(KEY):
        return
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", KEY, "-out", CERT, "-days", "365",
            "-subj", "/CN=localhost",
            "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", help="TION account email")
    parser.add_argument("--port", type=int, default=443)
    parser.add_argument(
        "--captcha-only",
        action="store_true",
        help="print a captcha token and exit (for the Home Assistant wizard)",
    )
    args = parser.parse_args()

    ensure_certificate()
    try:
        server = CaptchaServer(args.port)
    except PermissionError:
        print("Port 443 requires elevated rights. Run: sudo python3 tion_login.py")
        return 1
    except OSError as err:
        print(f"Cannot bind port {args.port}: {err}")
        return 1
    server.start()

    url = "https://localhost/" if args.port == 443 else f"https://localhost:{args.port}/"
    print(f"Open {url} and solve the captcha.")
    print("The certificate is self-signed: accept the browser warning.\n")
    try:
        webbrowser.open(url)
    except Exception:  # noqa: BLE001 - no browser available is fine
        pass

    token = server.tokens.get(timeout=600)

    if args.captcha_only:
        print("\nCaptcha token:\n")
        print(token)
        return 0

    email = args.email or input("TION email: ").strip()
    password = getpass.getpass("TION password: ")

    challenge = random_challenge()
    request = b"".join(
        [
            pb_str(2, email),
            pb_bytes(3, pb_str(1, password)),
            pb_str(4, token),
            pb_bytes(5, hashlib.sha256(challenge.encode()).digest()),
            pb_int(6, LOGIN_TYPE),
        ]
    )
    try:
        response = rpc("GetConfirmationCode", request)
    except LoginError as err:
        print("error:", err)
        return 1
    if error_of(response):
        print("error:", error_of(response))
        return 1
    email_token = pb_field(response, 1)
    prefix = (pb_field(email_token, 5) or b"").decode() if email_token else ""

    code = input(f"code from email{(' (' + prefix + ')') if prefix else ''}: ").strip()

    challenge2 = random_challenge()
    check = b"".join(
        [
            pb_int(1, int(code)),
            pb_bytes(2, email_token),
            pb_str(3, challenge),
            pb_bytes(4, hashlib.sha256(challenge2.encode()).digest()),
            pb_int(5, LOGIN_TYPE),
        ]
    )
    try:
        response = rpc("CheckConfirmationCode", check)
    except LoginError as err:
        print("error:", err)
        return 1
    if error_of(response):
        print("error:", error_of(response))
        return 1
    login_token = pb_field(response, 2)
    if login_token is None:
        print("error: unexpected response, password setup may be required")
        return 1

    try:
        response = rpc("GetToken", pb_bytes(1, login_token) + pb_str(2, challenge2))
    except LoginError as err:
        print("error:", err)
        return 1
    if error_of(response):
        print("error:", error_of(response))
        return 1
    token_message = pb_field(response, 1)
    refresh = pb_field(token_message, 2).decode()

    print("\nRefresh token for Home Assistant:\n")
    print(refresh)
    if args.email:
        path = os.path.join(HERE, "tion_refresh_token.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(refresh + "\n")
        os.chmod(path, 0o600)
        print(f"\nSaved to {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
