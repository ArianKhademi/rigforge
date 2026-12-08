"""Maintenance page for https://rigforge.khademi.tech while the k3s VM is off.

The host's cloudflared sends the host name to http://localhost:80, which is
Lima's forward of the cluster's ingress while the VM runs. With the VM
stopped, this server takes port 80 and answers every request with the page
next to it: status 503 with Retry-After, so clients and crawlers read it as
a temporary outage and nothing caches it. It needs nothing but the system
Python (3.9 or newer).

macOS lets a user process bind a port below 1024 only on the wildcard
address, and Lima holds that address while the VM runs, so the server keeps
retrying the bind until the port is free. Started before the VM stops, it
answers within a second of Lima letting go.

    python3 serve.py PAGE.html [PORT]

scripts/maintenance.sh installs and runs it as a LaunchAgent.
"""

import socket
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

RETRY_AFTER_S = 3600


class DualStackServer(ThreadingHTTPServer):
    # One socket on [::] with IPV6_V6ONLY off takes IPv4 too, the same way
    # Lima listens, so it does not matter which address "localhost" is.
    address_family = socket.AF_INET6
    daemon_threads = True

    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


def handler_for(page: bytes):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, body: bool) -> None:
            self.send_response(503)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.send_header("Retry-After", str(RETRY_AFTER_S))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if body:
                self.wfile.write(page)

        def do_GET(self):
            self._send(True)

        def do_HEAD(self):
            self._send(False)

        # Uploads and API calls get the same answer instead of a 501.
        do_POST = do_PUT = do_PATCH = do_DELETE = do_GET

        def log_message(self, fmt, *args):
            headers = getattr(self, "headers", None)  # absent on malformed requests
            host = headers.get("Host", "-") if headers else "-"
            sys.stderr.write(f"{self.log_date_time_string()} {host} {fmt % args}\n")

    return Handler


def main() -> None:
    page_path = sys.argv[1]
    port = int(sys.argv[2]) if len(sys.argv) > 2 else 80
    with open(page_path, "rb") as f:
        page = f.read()
    waited = False
    while True:
        try:
            server = DualStackServer(("::", port), handler_for(page))
            break
        except OSError as e:
            if not waited:
                sys.stderr.write(f"port {port} is busy ({e}); waiting for it\n")
                waited = True
            time.sleep(0.25)
    sys.stderr.write(f"{time.ctime()} serving the maintenance page on port {port}\n")
    sys.stderr.flush()
    server.serve_forever()


if __name__ == "__main__":
    main()
