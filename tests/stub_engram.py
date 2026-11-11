"""A small stand-in for engram, on loopback, for the tests.

It speaks the same wire protocol as engram's MCP server (MCP over SSE: GET /sse
gives an `endpoint` event, JSON-RPC requests are POSTed to /messages/?session_id=,
responses come back on the event stream) and engram's ingest endpoint (POST /,
bearer token). The memory itself is a list in RAM.

Options:
  token          require `Authorization: Bearer <token>` on MCP requests
  old_engram     ignore exclude_ids, like engram < 0.6.0
  structured     answer with structuredContent (newer MCP SDKs) instead of text items
  evil_endpoint  advertise a POST endpoint on another origin (must be refused)
"""
import json
import queue
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse


class StubEngram:
    def __init__(self, token="", old_engram=False, structured=False, evil_endpoint=False,
                 ingest_token="ingest-token-for-tests-0123456789"):
        self.token, self.old, self.structured, self.evil = token, old_engram, structured, evil_endpoint
        self.ingest_token = ingest_token
        self.memories = []        # dicts: id, subject, body, project, evidence, evidence_why
        self.superseded = []      # (old, new)
        self.calls = []           # (tool, arguments)
        self.ingested = []
        self.auth_seen = []
        self._sessions = {}
        self._lock = threading.Lock()
        self.mcp = ThreadingHTTPServer(("127.0.0.1", 0), self._mcp_handler())
        self.ingest = ThreadingHTTPServer(("127.0.0.1", 0), self._ingest_handler())
        for srv in (self.mcp, self.ingest):
            srv.block_on_close = False   # do not wait for idle event streams at close
            threading.Thread(target=srv.serve_forever, daemon=True).start()

    @property
    def sse_url(self):
        return f"http://127.0.0.1:{self.mcp.server_address[1]}/sse"

    @property
    def ingest_url(self):
        return f"http://127.0.0.1:{self.ingest.server_address[1]}/"

    def close(self):
        for srv in (self.mcp, self.ingest):
            srv.shutdown()
            srv.server_close()

    def add(self, subject, body, project="hermes", evidence="seen", why="first-hand note, no source link"):
        with self._lock:
            mid = len(self.memories) + 1
            self.memories.append({"id": mid, "subject": subject, "body": body, "project": project,
                                  "evidence": evidence, "evidence_why": why})
            return mid

    # ---- the tools ----------------------------------------------------------------

    def _tool(self, name, a):
        self.calls.append((name, a))
        if name == "remember":
            return {"id": self.add(a["subject"], a["body"], a.get("project") or "")}
        if name == "recall":
            excl = set() if self.old else set(a.get("exclude_ids") or [])
            rows = [dict(m, score=1.0, full_body=m["body"]) for m in self.memories
                    if (not a.get("project") or m["project"] == a["project"]) and m["id"] not in excl
                    and m["id"] not in {o for o, _ in self.superseded}]
            return rows[: int(a.get("limit") or 5)]
        if name == "supersede":
            self.superseded.append((a["old_id"], a["new_id"]))
            return {"ok": True, "superseded": a["old_id"], "by": a["new_id"]}
        raise KeyError(name)

    def _answer(self, req):
        method, rid = req.get("method"), req.get("id")
        if rid is None:
            return None
        if method == "initialize":
            return {"jsonrpc": "2.0", "id": rid, "result": {
                "protocolVersion": "2024-11-05", "capabilities": {"tools": {}},
                "serverInfo": {"name": "engram", "version": "stub"}}}
        if method == "tools/call":
            p = req["params"]
            try:
                out = self._tool(p["name"], p.get("arguments") or {})
            except Exception as e:
                return {"jsonrpc": "2.0", "id": rid, "result": {
                    "content": [{"type": "text", "text": f"Error executing tool {p['name']}: {e}"}],
                    "isError": True}}
            if self.structured:
                res = {"content": [{"type": "text", "text": json.dumps(out)}],
                       "structuredContent": {"result": out}, "isError": False}
            elif isinstance(out, list):
                res = {"content": [{"type": "text", "text": json.dumps(x)} for x in out], "isError": False}
            else:
                res = {"content": [{"type": "text", "text": json.dumps(out)}], "isError": False}
            return {"jsonrpc": "2.0", "id": rid, "result": res}
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "no such method"}}

    # ---- HTTP -----------------------------------------------------------------------

    def _mcp_handler(stub):
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _authed(self):
                got = self.headers.get("Authorization", "")
                stub.auth_seen.append(got)
                return not stub.token or got == f"Bearer {stub.token}"

            def do_GET(self):
                if urlparse(self.path).path != "/sse":
                    self.send_response(404); self.end_headers(); return
                if not self._authed():
                    self.send_response(401); self.end_headers(); return
                sid = uuid.uuid4().hex
                q = queue.Queue()
                stub._sessions[sid] = q
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                ep = (f"http://127.0.0.2:{stub.mcp.server_address[1]}/messages/?session_id={sid}"
                      if stub.evil else f"/messages/?session_id={sid}")
                try:
                    self.wfile.write(f": ping\n\nevent: endpoint\ndata: {ep}\n\n".encode())
                    self.wfile.flush()
                    while True:
                        try:
                            msg = q.get(timeout=5)
                        except queue.Empty:
                            return
                        self.wfile.write(f"event: message\ndata: {json.dumps(msg)}\n\n".encode())
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    return
                finally:
                    stub._sessions.pop(sid, None)

            def do_POST(self):
                u = urlparse(self.path)
                if u.path != "/messages/":
                    self.send_response(404); self.end_headers(); return
                if not self._authed():
                    self.send_response(401); self.end_headers(); return
                sid = parse_qs(u.query).get("session_id", [""])[0]
                q = stub._sessions.get(sid)
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
                if q is None:
                    self.send_response(404); self.end_headers(); return
                ans = stub._answer(body)
                if ans is not None:
                    q.put(ans)
                self.send_response(202)
                self.end_headers()
                self.wfile.write(b"Accepted")
        return H

    def _ingest_handler(stub):
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                if self.headers.get("Authorization", "") != f"Bearer {stub.ingest_token}":
                    self.send_response(401); self.end_headers(); return
                payload = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
                stub.ingested.append(payload)
                body = json.dumps({"ok": True, "accepted": True, "exchange_id": payload.get("exchange_id")}).encode()
                self.send_response(202)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        return H
