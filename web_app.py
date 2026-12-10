"""Serve the single-user PulseMix web app on loopback."""

import argparse
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import connectors
import playlist
import publisher
from web_mix import build_chat

STATIC = Path(__file__).resolve().parent / "web"
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/icon.png": ("icon.png", "image/png"),
    "/icon-192.png": ("icon-192.png", "image/png"),
}


class Handler(BaseHTTPRequestHandler):
    timeout = 15

    def _origin(self):
        host = self.headers.get("Host")
        port = self.server.server_port
        if host in (f"localhost:{port}", f"127.0.0.1:{port}"):
            if not self.headers.get("Tailscale-User-Login"):
                return "http://" + host
        if self.server.tailnet_host and host == self.server.tailnet_host:
            if self.headers.get("Tailscale-User-Login") == self.server.tailnet_user:
                return "https://" + host
        return None

    def _respond(self, status, body, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status, value):
        self._respond(status, json.dumps(value).encode(), "application/json")

    def log_request(self, *args):
        pass

    def do_GET(self):
        if self._origin() is None:
            return self._json(403, {"error": "This host is not allowed."})
        asset = ASSETS.get(self.path)
        if asset is None:
            return self._json(404, {"error": "Page not found."})
        filename, content_type = asset
        self._respond(200, (STATIC / filename).read_bytes(), content_type)

    def do_POST(self):
        origin = self._origin()
        if origin is None or self.headers.get("Origin") != origin:
            return self._json(403, {"error": "This origin is not allowed."})
        if self.path != "/api/mix":
            return self._json(404, {"error": "Page not found."})
        if self.headers.get_content_type() != "application/json" or self.headers.get("Transfer-Encoding"):
            return self._json(415, {"error": "Send a JSON request."})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 4096:
                raise ValueError
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError
        except ValueError:
            return self._json(400, {"error": "Invalid playlist request."})
        try:
            env = playlist.runtime_env()
            response = build_chat(payload, db_path=playlist.default_db(env), env=env)
        except (connectors.ConnectorError, publisher.PublishError):
            return self._json(502, {"error": "YouTube Music is unavailable. Try again or check the host connection."})
        except ValueError as error:
            return self._json(400, {"error": str(error)})
        except Exception:
            return self._json(500, {"error": "PulseMix couldn't build the mix. Check the host setup."})
        self._json(200, response)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", default=8765, type=int)
    parser.add_argument("--tailnet-host", help="Tailscale Serve DNS name, including any non-default port")
    parser.add_argument("--tailnet-user", help="Allowed Tailscale login")
    args = parser.parse_args()
    if bool(args.tailnet_host) != bool(args.tailnet_user):
        parser.error("--tailnet-host and --tailnet-user must be provided together")
    with HTTPServer(("127.0.0.1", args.port), Handler) as server:
        server.tailnet_host = args.tailnet_host
        server.tailnet_user = args.tailnet_user
        print(f"PulseMix is running at http://127.0.0.1:{server.server_port}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
