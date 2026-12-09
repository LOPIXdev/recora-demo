"""Local stand-in for the Cloudflare Worker route: strips a public prefix and authenticates.

It mirrors the forwarding contract in the README: remove the prefix, drop client-supplied
forwarding and ``X-Recora-*`` headers, add the shared secret and the visitor address, and
stream request and response bodies without buffering whole files. Standard library only.

    set RECORA_DEMO_PROXY_SECRET=<same value as the backend>
    python tests/prefix_proxy.py --listen 8100 --upstream 127.0.0.1:8000 --prefix /live/recora-demo
"""

import argparse
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from threading import Thread

HOP_BY_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
              "transfer-encoding", "upgrade", "host", "content-length"}
STRIPPED = {"x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-forwarded-port", "forwarded",
            "x-real-ip", "x-recora-proxy-secret", "x-recora-client-ip", "cf-connecting-ip"}


class PrefixProxy(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, upstream, prefix, secret, listen=("127.0.0.1", 0), send_secret=True):
        super().__init__(listen, Handler)
        self.upstream, self.prefix, self.secret, self.send_secret = upstream, prefix, secret, send_secret
        self.seen = []  # (method, forwarded path) for assertions

    @property
    def origin(self):
        return f"http://127.0.0.1:{self.server_address[1]}"

    def start(self):
        Thread(target=self.serve_forever, daemon=True).start()
        return self

    def stop(self):
        self.shutdown()
        self.server_close()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        pass

    def forward(self):
        server = self.server
        path, _, query = self.path.partition("?")
        suffix = ("?" + query) if query else ""
        if path == server.prefix:
            return self.reply(308, {"Location": server.prefix + "/" + suffix})
        if not path.startswith(server.prefix + "/"):
            return self.reply(404, {})
        upstream_path = path[len(server.prefix):] + suffix
        server.seen.append((self.command, upstream_path))
        headers = [(name, value) for name, value in self.headers.items()
                   if name.lower() not in HOP_BY_HOP | STRIPPED]
        if server.send_secret and server.secret:
            headers.append(("X-Recora-Proxy-Secret", server.secret))
        headers.append(("X-Recora-Client-IP", self.client_address[0]))
        length = int(self.headers.get("Content-Length") or 0)
        connection = HTTPConnection(*server.upstream, timeout=130)
        try:
            connection.putrequest(self.command, upstream_path, skip_host=True, skip_accept_encoding=True)
            connection.putheader("Host", f"{server.upstream[0]}:{server.upstream[1]}")
            for name, value in headers:
                connection.putheader(name, value)
            if self.command not in {"GET", "HEAD"} or length:
                connection.putheader("Content-Length", str(length))
            connection.endheaders()
            remaining = length
            while remaining:  # Stream the body onward; never hold a whole upload.
                chunk = self.rfile.read(min(65536, remaining))
                if not chunk:
                    break
                connection.send(chunk)
                remaining -= len(chunk)
            response = connection.getresponse()
            self.send_response(response.status)
            for name, value in response.getheaders():
                if name.lower() not in HOP_BY_HOP:
                    self.send_header(name, value)
            if response.getheader("Content-Length") is not None:
                self.send_header("Content-Length", response.getheader("Content-Length"))
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                while chunk := response.read(65536):
                    self.wfile.write(chunk)
        finally:
            connection.close()
        self.close_connection = True

    def reply(self, status, headers):
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = forward


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--listen", type=int, default=8100)
    parser.add_argument("--upstream", default="127.0.0.1:8000")
    parser.add_argument("--prefix", default="/live/recora-demo")
    arguments = parser.parse_args()
    host, _, port = arguments.upstream.rpartition(":")
    proxy = PrefixProxy((host, int(port)), arguments.prefix.rstrip("/"), os.environ.get("RECORA_DEMO_PROXY_SECRET"),
                        ("127.0.0.1", arguments.listen))
    print(f"Prefix proxy: {proxy.origin}{proxy.prefix}/ -> {arguments.upstream}/")
    proxy.serve_forever()
