"""engram memory provider for Hermes Agent.

Adds an engram brain (https://github.com/gsn2dd/engram) beside Hermes's built-in
MEMORY.md / USER.md. The built-in files stay on and unchanged; this provider is
additive, like every external Hermes memory provider.

What it does, mapped to the MemoryProvider hooks:

  prefetch            -> engram `recall` for the user's message; the result goes
                         into the turn's context, each line labelled seen /
                         inferred / thought. Ids already shown in this session are
                         passed as `exclude_ids`, so later turns get new memories
                         instead of repeats.
  sync_turn           -> engram `remember` (default) or engram's ingest endpoint
                         (raw transcript tier), or nothing (turn_capture=off).
  on_memory_write     -> mirrors built-in memory adds as engram memories; a
                         replace stores the new entry and marks the old one
                         superseded (when this provider stored it).
  on_session_end      -> one short engram memory recording what the session
                         asked about (the user prompts, trimmed).
  tools               -> engram_recall, engram_remember, engram_supersede.

Transport: engram's MCP endpoint (SSE, default http://127.0.0.1:8080/sse), with
an optional bearer token; for turn_capture=ingest, engram's ingest endpoint
(default http://127.0.0.1:8081/, bearer token required). Standard library only.
Plain http is allowed only to loopback; any other host must be https.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import os
import re
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional

from agent.memory_provider import MemoryProvider, spawn_context_thread
from agent.secret_scope import get_secret

logger = logging.getLogger(__name__)

PLUGIN_VERSION = "0.1.0"
PROVIDER_NAME = "engram"
CONFIG_FILE = "engram.json"
MAP_FILE = os.path.join("engram", "mirror_ids.json")

DEFAULTS: Dict[str, Any] = {
    "mcp_url": "http://127.0.0.1:8080/sse",
    "ingest_url": "http://127.0.0.1:8081/",
    "project": "",               # "" = hermes-<profile> (or "hermes" on the default profile)
    "recall_limit": 5,
    "turn_capture": "remember",  # remember | ingest | off
    "prefetch_timeout": 3.0,     # seconds; prefetch returns "" rather than wait longer
    "request_timeout": 10.0,
}
TURN_CAPTURE_CHOICES = ("remember", "ingest", "off")

# Prompts with no semantic signal: no recall, no capture. Same idea as Hermes's own
# TRIVIAL_PROMPT_RE; kept local so the plugin imports only documented surfaces.
_TRIVIAL = re.compile(
    r"^(yes|no|ok|okay|sure|thanks|thank you|y|n|yep|nope|yeah|nah|hi|hey|hello|yo|"
    r"continue|go ahead|do it|proceed|got it|cool|nice|great|done|next|lgtm|k)[\s\W]*$",
    re.IGNORECASE)


def _trivial(text: Optional[str]) -> bool:
    t = (text or "").strip()
    return not t or t.startswith("/") or bool(_TRIVIAL.match(t))


def _clip(text: str, n: int) -> str:
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    return t if len(t) <= n else t[: n - 1] + "…"


# --------------------------------------------------------------------------- transport

class EngramError(RuntimeError):
    pass


def check_url(url: str) -> str:
    """Return the URL if it is safe to send a token to, else raise EngramError.
    https anywhere; plain http only to loopback (localhost, 127.0.0.0/8, ::1)."""
    p = urllib.parse.urlparse(url or "")
    if p.scheme not in ("http", "https") or not p.hostname:
        raise EngramError(f"not an http(s) URL: {url!r}")
    if p.scheme == "http":
        host = p.hostname
        loopback = host == "localhost"
        if not loopback:
            try:
                loopback = ipaddress.ip_address(host).is_loopback
            except ValueError:
                loopback = False
        if not loopback:
            raise EngramError(f"plain http is only allowed to loopback, not {host!r}; use https")
    return url


class EngramMCP:
    """Minimal MCP client over engram's SSE transport (GET /sse, POST /messages/).

    One short session per call: open the event stream, read the endpoint event,
    initialize, call one tool, read its response, close. On loopback that is a
    few milliseconds and leaves no long-lived thread or socket behind."""

    def __init__(self, sse_url: str, token: str = "", timeout: float = 10.0):
        self.sse_url = check_url(sse_url)
        self.token = token or ""
        self.timeout = float(timeout)
        self._ids = 0

    def _headers(self, extra: Optional[dict] = None) -> dict:
        h = {"User-Agent": f"hermes-plugin-engram/{PLUGIN_VERSION}"}
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        h.update(extra or {})
        return h

    @staticmethod
    def _events(stream):
        """Yield (event, data) from an SSE stream."""
        event, data = "message", []
        while True:
            raw = stream.readline()
            if not raw:
                return
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if line == "":
                if data:
                    yield event, "\n".join(data)
                event, data = "message", []
            elif line.startswith(":"):
                continue
            elif line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data.append(line[5:].lstrip(" "))

    def _post(self, url: str, payload: dict) -> None:
        req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                     headers=self._headers({"Content-Type": "application/json"}))
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            r.read()

    def _next_id(self) -> int:
        self._ids += 1
        return self._ids

    # engram tools whose result is a list. Older MCP SDKs send a list as one text item
    # per element, so a one-element list is indistinguishable from a single object
    # unless the caller says which shape to expect.
    LIST_TOOLS = frozenset({"recall", "open_loops"})

    def call(self, tool: str, arguments: dict, timeout: Optional[float] = None) -> Any:
        """Call one engram tool; return its decoded result. Raises EngramError."""
        t = float(timeout or self.timeout)
        deadline = time.monotonic() + t
        req = urllib.request.Request(self.sse_url, headers=self._headers({"Accept": "text/event-stream"}))
        try:
            stream = urllib.request.urlopen(req, timeout=t)
        except urllib.error.HTTPError as e:
            raise EngramError(f"engram MCP refused the connection (HTTP {e.code})") from None
        except Exception as e:
            raise EngramError(f"engram MCP not reachable at {self.sse_url}: {e}") from None
        try:
            events = self._events(stream)
            post_url = None
            for ev, data in events:
                if ev == "endpoint":
                    post_url = urllib.parse.urljoin(self.sse_url, data.strip())
                    break
            if not post_url:
                raise EngramError("engram MCP sent no endpoint event")
            a, b = urllib.parse.urlparse(self.sse_url), urllib.parse.urlparse(post_url)
            if (a.scheme, a.hostname, a.port) != (b.scheme, b.hostname, b.port):
                # Never send the token anywhere but the server we were configured for.
                raise EngramError(f"engram MCP pointed to another origin: {post_url!r}")

            init_id = self._next_id()
            self._post(post_url, {"jsonrpc": "2.0", "id": init_id, "method": "initialize", "params": {
                "protocolVersion": "2024-11-05", "capabilities": {},
                "clientInfo": {"name": "hermes-plugin-engram", "version": PLUGIN_VERSION}}})
            self._await(events, init_id, deadline)
            self._post(post_url, {"jsonrpc": "2.0", "method": "notifications/initialized"})
            call_id = self._next_id()
            self._post(post_url, {"jsonrpc": "2.0", "id": call_id, "method": "tools/call",
                                  "params": {"name": tool, "arguments": arguments}})
            msg = self._await(events, call_id, deadline)
        except EngramError:
            raise
        except Exception as e:
            raise EngramError(f"engram MCP call {tool} failed: {e}") from None
        finally:
            try:
                stream.close()
            except Exception:
                pass
        out = self._decode(tool, msg)
        if tool in self.LIST_TOOLS and not isinstance(out, list):
            out = [out] if out not in (None, "", {}) else []
        return out

    @staticmethod
    def _await(events, want_id: int, deadline: float) -> dict:
        for ev, data in events:
            if time.monotonic() > deadline:
                break
            if ev != "message":
                continue
            try:
                msg = json.loads(data)
            except ValueError:
                continue
            if msg.get("id") == want_id:
                if "error" in msg:
                    raise EngramError(f"engram MCP error: {msg['error'].get('message', msg['error'])}")
                return msg
        raise EngramError("engram MCP timed out or closed the stream")

    @staticmethod
    def _decode(tool: str, msg: dict) -> Any:
        res = msg.get("result") or {}
        content = res.get("content") or []
        texts = [c.get("text", "") for c in content if c.get("type") == "text"]
        if res.get("isError"):
            raise EngramError(f"engram tool {tool} failed: {' '.join(texts)[:300]}")
        sc = res.get("structuredContent")
        if isinstance(sc, dict) and "result" in sc and len(sc) == 1:
            return sc["result"]
        if isinstance(sc, (dict, list)):
            return sc
        decoded = []
        for t in texts:
            try:
                decoded.append(json.loads(t))
            except ValueError:
                decoded.append(t)
        if len(decoded) == 1:
            return decoded[0]
        return decoded


def post_ingest(url: str, token: str, payload: dict, timeout: float = 10.0) -> dict:
    """POST one exchange to engram's ingest endpoint (stored in the transcript tier)."""
    check_url(url)
    if not token:
        raise EngramError("turn_capture=ingest needs ENGRAM_INGEST_TOKEN")
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST", headers={
        "Content-Type": "application/json", "Authorization": f"Bearer {token}",
        "User-Agent": f"hermes-plugin-engram/{PLUGIN_VERSION}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        raise EngramError(f"engram ingest refused the exchange (HTTP {e.code})") from None
    except Exception as e:
        raise EngramError(f"engram ingest not reachable at {url}: {e}") from None


# --------------------------------------------------------------------------- small files

def _read_json(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            v = json.load(f)
        return v if isinstance(v, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_json(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", prefix=".engram-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, sort_keys=True)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _content_key(text: str) -> str:
    return hashlib.sha256(re.sub(r"\s+", " ", text or "").strip().encode()).hexdigest()[:32]


# --------------------------------------------------------------------------- formatting

def format_recall(rows: List[dict]) -> str:
    """The context block prefetch injects. Labels say what kind of evidence each is."""
    lines = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        ev = r.get("evidence") or "unlabelled"
        why = r.get("evidence_why") or ""
        if "thought" in why:
            ev = "thought: unverified idea, not a fact"
        elif ev == "inferred":
            ev = "inferred: a summary, not a quote"
        body = _clip(r.get("body") or r.get("full_body") or "", 400)
        lines.append(f"- [{r.get('id')}] ({ev}) {_clip(r.get('subject') or '', 120)}: {body}")
    if not lines:
        return ""
    return ("# engram recall (long-term memory; check before relying on it)\n"
            + "\n".join(lines))


# --------------------------------------------------------------------------- provider

class EngramMemoryProvider(MemoryProvider):
    """engram brain beside the built-in memory files. One instance per profile."""

    def __init__(self):
        self._cfg: Dict[str, Any] = dict(DEFAULTS)
        self._home = ""
        self._session_id = ""
        self._project = ""
        self._mcp: Optional[EngramMCP] = None
        self._ingest_token = ""
        self._writes = True
        self._shown: Dict[str, set] = {}
        self._turns: Dict[str, List[str]] = {}
        self._lock = threading.Lock()
        self._threads: List[threading.Thread] = []
        self._last_count: Optional[int] = None

    # -- identity / availability ------------------------------------------------------

    @property
    def name(self) -> str:
        return PROVIDER_NAME

    def _load_config(self, hermes_home: str) -> Dict[str, Any]:
        cfg = dict(DEFAULTS)
        if hermes_home:
            for k, v in _read_json(os.path.join(hermes_home, CONFIG_FILE)).items():
                if k in DEFAULTS and v not in (None, ""):
                    cfg[k] = v
        return cfg

    def is_available(self) -> bool:
        # Config only, no network (the contract). The MCP URL must be one we would send to.
        try:
            check_url(self._load_config(self._home)["mcp_url"])
            return True
        except EngramError:
            return False

    def unavailable_reason(self) -> str:
        try:
            check_url(self._load_config(self._home)["mcp_url"])
            return ""
        except EngramError as e:
            return f"engram mcp_url rejected: {e}"

    def initialize(self, session_id: str, **kwargs) -> None:
        self._home = str(kwargs.get("hermes_home") or "")
        self._cfg = self._load_config(self._home)
        self._session_id = session_id or ""
        # Secrets are read here, once, under this profile's scope, and kept on the instance.
        token = get_secret("ENGRAM_MCP_TOKEN", "") or ""
        self._ingest_token = get_secret("ENGRAM_INGEST_TOKEN", "") or ""
        self._mcp = EngramMCP(self._cfg["mcp_url"], token, float(self._cfg["request_timeout"]))
        project = str(self._cfg.get("project") or "").strip()
        if not project:
            profile = os.path.basename(self._home.rstrip("/")) if self._home else ""
            project = f"hermes-{profile}" if profile and profile != ".hermes" else "hermes"
        self._project = project
        # Subagents, cron runs and flushes read but never write automatically.
        self._writes = (kwargs.get("agent_context") or "primary") == "primary"

    def system_prompt_block(self) -> str:
        return ("# engram memory\n"
                "An engram brain is attached beside the built-in memory files (project "
                f"{self._project}). Relevant memories arrive with each turn, labelled seen "
                "(observed / has a source), inferred (a summary) or thought (unverified idea). "
                "Tools: engram_recall to search, engram_remember to store a decision or fact, "
                "engram_supersede when a newer memory replaces an older one.")

    # -- recall ------------------------------------------------------------------------

    def _recall(self, query: str, limit: int, session_id: str) -> List[dict]:
        """Recall, leaving out what this session was already shown. engram >= 0.6.0
        takes exclude_ids and refills the freed slots itself; an older engram ignores
        the argument, so we also ask for `limit + len(shown)` and filter here."""
        with self._lock:
            shown = set(self._shown.get(session_id, set()))
        args = {"query": query, "project": self._project, "limit": int(limit) + len(shown)}
        if shown:
            args["exclude_ids"] = sorted(shown)
        rows = self._mcp.call("recall", args)
        rows = [r for r in (rows if isinstance(rows, list) else []) if isinstance(r, dict)]
        return [r for r in rows if r.get("id") not in shown][: int(limit)]

    def prefetch(self, query: str, *, session_id: str = "") -> str:
        self._last_count = None
        if not self._mcp or _trivial(query):
            return ""
        sid = session_id or self._session_id
        box: Dict[str, Any] = {}

        def _work():
            try:
                box["rows"] = self._recall(query, int(self._cfg["recall_limit"]), sid)
            except Exception as e:  # never break a turn over memory
                box["error"] = e

        t = spawn_context_thread(_work, name="engram-prefetch")
        t.start()
        t.join(float(self._cfg["prefetch_timeout"]))
        if t.is_alive() or "rows" not in box:
            if "error" in box:
                logger.debug("engram prefetch failed: %s", box["error"])
            return ""
        rows = box["rows"]
        with self._lock:
            self._shown.setdefault(sid, set()).update(r["id"] for r in rows if r.get("id") is not None)
        self._last_count = len(rows)
        return format_recall(rows)

    def recall_status(self):
        if not self._last_count:
            return None
        try:
            from agent.memory_provider import RecallStatus
        except ImportError:
            return None
        return RecallStatus(provider_label="engram", count=self._last_count)

    # -- writes ------------------------------------------------------------------------

    def _background(self, fn, name: str) -> None:
        self._threads = [t for t in self._threads if t.is_alive()]
        t = spawn_context_thread(fn, name=name)
        self._threads.append(t)
        t.start()

    def _remember(self, subject: str, body: str) -> Optional[int]:
        out = self._mcp.call("remember", {"subject": subject, "body": body, "project": self._project})
        return out.get("id") if isinstance(out, dict) else None

    def sync_turn(self, user_content: str, assistant_content: str, *, session_id: str = "",
                  messages: Optional[list] = None) -> None:
        if not self._mcp or not self._writes or _trivial(user_content):
            return
        sid = session_id or self._session_id
        with self._lock:
            self._turns.setdefault(sid, []).append(_clip(user_content, 200))
        mode = self._cfg.get("turn_capture", "remember")
        if mode not in TURN_CAPTURE_CHOICES or mode == "off":
            return
        user, answer = str(user_content), str(assistant_content or "")

        def _sync():
            try:
                if mode == "ingest":
                    exch = hashlib.sha256(f"{sid}|{user}|{answer}".encode()).hexdigest()[:32]
                    post_ingest(self._cfg["ingest_url"], self._ingest_token, {
                        "exchange_id": f"hermes-{exch}", "prompt": user, "answer": answer,
                        "url": f"hermes://session/{sid}", "title": _clip(user, 70),
                        "contributor": "hermes"}, float(self._cfg["request_timeout"]))
                else:
                    self._remember(f"Hermes turn: {_clip(user, 80)}",
                                   f"User: {_clip(user, 1500)}\n\nAssistant: {_clip(answer, 2500)}")
            except Exception as e:
                logger.warning("engram turn capture failed: %s", e)

        self._background(_sync, "engram-sync")

    def _map_path(self) -> str:
        return os.path.join(self._home or tempfile.gettempdir(), MAP_FILE)

    def on_memory_write(self, action: str, target: str, content: str,
                        metadata: Optional[dict] = None) -> None:
        """Mirror built-in memory writes. add -> remember; replace -> remember the new
        entry and supersede the old one if this provider stored it; remove -> nothing
        (engram never deletes; the old entry stays recallable)."""
        if not self._mcp or not self._writes or action not in ("add", "replace") or not content:
            return
        label = "USER.md" if target == "user" else "MEMORY.md"
        previous = (metadata or {}).get("previous_content") if action == "replace" else None

        def _mirror():
            try:
                new_id = self._remember(f"Hermes {label}: {_clip(content, 90)}", content)
                if new_id is None:
                    return
                with self._lock:
                    path = self._map_path()
                    m = _read_json(path)
                    old_id = m.get(_content_key(previous)) if previous else None
                    m[_content_key(content)] = new_id
                    _write_json(path, m)
                if old_id and old_id != new_id:
                    self._mcp.call("supersede", {"old_id": int(old_id), "new_id": int(new_id)})
            except Exception as e:
                logger.warning("engram memory mirror failed: %s", e)

        self._background(_mirror, "engram-mirror")

    def on_session_end(self, messages: list) -> None:
        if not self._mcp or not self._writes:
            return
        sid = self._session_id
        with self._lock:
            prompts = self._turns.pop(sid, [])
            self._shown.pop(sid, None)
        if len(prompts) < 2:
            return
        body = "What this Hermes session asked about, in order:\n" + "\n".join(f"- {p}" for p in prompts[:40])
        try:
            self._remember(f"Hermes session {time.strftime('%Y-%m-%d')}: {_clip(prompts[0], 70)}", body)
        except Exception as e:
            logger.warning("engram session record failed: %s", e)

    def on_session_switch(self, new_session_id: str, *, parent_session_id: str = "",
                          reset: bool = False, rewound: bool = False, **kwargs) -> None:
        with self._lock:
            if reset:
                self._turns.pop(self._session_id, None)
                self._shown.pop(self._session_id, None)
            self._session_id = new_session_id or self._session_id

    # -- tools -------------------------------------------------------------------------

    def get_tool_schemas(self) -> List[Dict[str, Any]]:
        return [
            {"name": "engram_recall",
             "description": "Search the engram long-term memory by meaning. Each result says whether "
                            "it is seen (observed / has a source), inferred (a summary) or a thought.",
             "parameters": {"type": "object", "properties": {
                 "query": {"type": "string", "description": "What to look for."},
                 "limit": {"type": "integer", "description": "Max results (default 5, max 20)."}},
                 "required": ["query"]}},
            {"name": "engram_remember",
             "description": "Store a decision, fact or finding in engram. Put the conclusion first.",
             "parameters": {"type": "object", "properties": {
                 "subject": {"type": "string", "description": "Short, distinctive label it will be found by."},
                 "body": {"type": "string", "description": "The full content."}},
                 "required": ["subject", "body"]}},
            {"name": "engram_supersede",
             "description": "Mark an older engram memory as replaced by a newer one. The old one stays "
                            "recallable but ranks below its replacement.",
             "parameters": {"type": "object", "properties": {
                 "old_id": {"type": "integer"}, "new_id": {"type": "integer"}},
                 "required": ["old_id", "new_id"]}},
        ]

    def handle_tool_call(self, tool_name: str, args: Dict[str, Any], **kwargs) -> str:
        if not self._mcp:
            return json.dumps({"error": "engram provider not initialized"})
        args = args or {}
        try:
            if tool_name == "engram_recall":
                q = str(args.get("query") or "").strip()
                if not q:
                    return json.dumps({"error": "query is required"})
                limit = max(1, min(int(args.get("limit") or 5), 20))
                rows = self._mcp.call("recall", {"query": q, "project": self._project, "limit": limit})
                return json.dumps({"results": rows if isinstance(rows, list) else []})
            if tool_name == "engram_remember":
                subject, body = str(args.get("subject") or "").strip(), str(args.get("body") or "").strip()
                if not subject or not body:
                    return json.dumps({"error": "subject and body are required"})
                out = self._mcp.call("remember", {"subject": subject, "body": body, "project": self._project})
                return json.dumps(out if isinstance(out, dict) else {"result": out})
            if tool_name == "engram_supersede":
                old_id, new_id = int(args["old_id"]), int(args["new_id"])
                return json.dumps(self._mcp.call("supersede", {"old_id": old_id, "new_id": new_id}))
            return json.dumps({"error": f"unknown tool: {tool_name}"})
        except (KeyError, TypeError, ValueError):
            return json.dumps({"error": "missing or non-integer argument"})
        except EngramError as e:
            return json.dumps({"error": str(e)})

    # -- config ------------------------------------------------------------------------

    def get_config_schema(self) -> List[Dict[str, Any]]:
        return [
            {"key": "mcp_url", "description": "engram MCP endpoint (SSE)", "default": DEFAULTS["mcp_url"]},
            {"key": "mcp_token", "description": "engram MCP bearer token (blank if your engram has none)",
             "secret": True, "required": False, "env_var": "ENGRAM_MCP_TOKEN"},
            {"key": "turn_capture", "description": "How finished turns are stored",
             "default": DEFAULTS["turn_capture"], "choices": list(TURN_CAPTURE_CHOICES)},
        ]

    def save_config(self, values: Dict[str, Any], hermes_home: str) -> None:
        path = os.path.join(hermes_home, CONFIG_FILE)
        cur = _read_json(path)
        for k, v in (values or {}).items():
            if k not in DEFAULTS:
                continue
            if k == "turn_capture" and v not in TURN_CAPTURE_CHOICES:
                raise ValueError(f"turn_capture must be one of {TURN_CAPTURE_CHOICES}")
            if k in ("mcp_url", "ingest_url") and v:
                try:
                    check_url(str(v))
                except EngramError as e:
                    raise ValueError(str(e)) from None
            cur[k] = v
        _write_json(path, cur)

    def shutdown(self) -> None:
        for t in list(self._threads):
            t.join(timeout=5.0)
        self._threads = []


def register(ctx) -> None:
    """Hermes plugin entry point: a NEW provider instance per load (multiplexing contract)."""
    ctx.register_memory_provider(EngramMemoryProvider())
