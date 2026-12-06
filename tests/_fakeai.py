"""A fake model server for the AI backend tests: a real HTTP server on an
ephemeral loopback port that records every request and answers from a queue.

    with FakeAI() as ai:
        ai.push("/chat/completions", 200, openai_answer({...}))
        ...
        ai.requests[0]["headers"]["Authorization"]

Never a real provider: the suite's socket guard refuses everything else.
"""
import http.server
import json
import socketserver
import threading


def openai_answer(obj, *, raw=None):
    text = raw if raw is not None else json.dumps(obj)
    return {"choices": [{"message": {"content": text}}]}


def anthropic_answer(obj, *, raw=None):
    text = raw if raw is not None else json.dumps(obj)
    return {"content": [{"type": "text", "text": text}]}


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        try:
            body = json.loads(raw.decode("utf-8"))
        except ValueError:
            body = None
        srv = self.server
        srv.requests.append({"path": self.path, "headers": self.headers, "body": body})
        queue = srv.queues.get(self.path)
        status, payload = queue.pop(0) if queue else srv.default
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class _Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name = "localhost"


class FakeAI:
    def __init__(self):
        self._srv = _Server(("127.0.0.1", 0), _Handler)
        self._srv.requests = []
        self._srv.queues = {}
        self._srv.default = (500, {"error": "no answer queued"})
        self.requests = self._srv.requests
        self.url = "http://127.0.0.1:%d" % self._srv.server_address[1]
        self._t = threading.Thread(target=self._srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)

    def push(self, path, status, payload):
        self._srv.queues.setdefault(path, []).append((status, payload))

    def __enter__(self):
        self._t.start()
        return self

    def __exit__(self, *exc):
        self._srv.shutdown()
        self._srv.server_close()
        self._t.join(5)
        return False
