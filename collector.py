"""Independent localhost evidence receiver and HTTP client."""
import argparse
import json
import re
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from delivery import EvidenceStore


class CollectorUnavailable(OSError):
    pass


class HttpEvidenceStore:
    def __init__(self, url):
        self.url = url.rstrip("/")
        self.destination = self.url

    def request(self, path, payload=None):
        body = json.dumps(payload).encode() if payload is not None else None
        request = Request(self.url + path, body, {"Content-Type": "application/json"})
        try:
            with urlopen(request, timeout=2) as response:
                return json.load(response)
        except (URLError, TimeoutError, OSError, ValueError) as error:
            raise CollectorUnavailable(str(error)) from error

    def receive(self, event):
        self.request("/events", list(event))

    def incidents(self):
        return self.request("/incidents")

    def inspect(self, key):
        return self.request("/incidents/" + quote(key, safe=""))


def handler_for(store, drop_first_ack=False):
    from threading import Lock

    lock = Lock()
    drop_pending = drop_first_ack

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, status, payload):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/incidents":
                self.reply(200, store.incidents())
            elif self.path.startswith("/incidents/"):
                self.reply(200, store.inspect(self.path.rsplit("/", 1)[-1]))
            else:
                self.reply(404, {"error": "Unknown route"})

        def do_POST(self):
            nonlocal drop_pending
            if self.path != "/events":
                self.reply(404, {"error": "Unknown route"})
                return
            try:
                count = int(self.headers.get("Content-Length", 0))
                if not 0 < count <= 4096:
                    raise ValueError
                event = json.loads(self.rfile.read(count))
                if (not isinstance(event, list) or len(event) != 4 or type(event[0]) is not int
                        or event[0] < 1 or not isinstance(event[1], str)
                        or not re.fullmatch(r"[a-zA-Z0-9-]{1,80}", event[1])
                        or not all(isinstance(item, str) for item in event[2:])):
                    raise ValueError
            except (ValueError, TypeError):
                self.reply(400, {"error": "Invalid event"})
                return
            store.receive(event)
            with lock:
                drop = drop_pending
                drop_pending = False
            if drop:
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            self.reply(200, {"accepted": True})

    return Handler


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--db", default="evidence.sqlite3")
    parser.add_argument("--port", type=int, default=8767)
    parser.add_argument("--drop-first-ack", action="store_true", help="Fault injection for local tests")
    args = parser.parse_args()
    with ThreadingHTTPServer((args.host, args.port),
                             handler_for(EvidenceStore(args.db), args.drop_first_ack)) as server:
        print(server.server_port, flush=True)
        server.serve_forever()
