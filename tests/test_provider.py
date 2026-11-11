"""Unit tests for the engram memory provider.

No Hermes import: tests/stubs holds a small stand-in for agent.memory_provider and
agent.secret_scope. No real engram: tests/stub_engram.py speaks engram's MCP (SSE)
and ingest wire protocols on loopback.

    python3 -m unittest discover -s tests -v
"""
import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(HERE, "stubs"))
sys.path.insert(0, HERE)

_spec = importlib.util.spec_from_file_location("hermes_plugin_engram", os.path.join(ROOT, "__init__.py"),
                                               submodule_search_locations=[ROOT])
plugin = importlib.util.module_from_spec(_spec)
sys.modules["hermes_plugin_engram"] = plugin
_spec.loader.exec_module(plugin)

from stub_engram import StubEngram  # noqa: E402


class _Ctx:
    def __init__(self):
        self.providers = []

    def register_memory_provider(self, p):
        self.providers.append(p)


def make(stub, home=None, agent_context="primary", **cfg):
    home = home or tempfile.mkdtemp(prefix="hermes-home-")
    conf = {"mcp_url": stub.sse_url, "ingest_url": stub.ingest_url, "project": "hermes",
            "request_timeout": 3.0, "prefetch_timeout": 3.0}
    conf.update(cfg)
    with open(os.path.join(home, "engram.json"), "w") as f:
        json.dump(conf, f)
    p = plugin.EngramMemoryProvider()
    p.initialize("s1", hermes_home=home, platform="cli", agent_context=agent_context)
    return p


class TestRegistration(unittest.TestCase):
    def test_register_gives_a_new_instance_each_load(self):
        a, b = _Ctx(), _Ctx()
        plugin.register(a); plugin.register(b)
        self.assertIsNot(a.providers[0], b.providers[0])
        self.assertEqual(a.providers[0].name, "engram")

    def test_tool_schemas(self):
        names = [t["name"] for t in plugin.EngramMemoryProvider().get_tool_schemas()]
        self.assertEqual(names, ["engram_recall", "engram_remember", "engram_supersede"])


class TestUrls(unittest.TestCase):
    def test_http_only_to_loopback(self):
        for ok in ("http://127.0.0.1:8080/sse", "http://localhost:8080/sse", "http://[::1]:8080/sse",
                   "https://brain.example.com/sse"):
            self.assertEqual(plugin.check_url(ok), ok)
        for bad in ("http://10.0.0.5:8080/sse", "http://brain.example.com/sse", "ftp://x/", ""):
            with self.assertRaises(plugin.EngramError):
                plugin.check_url(bad)

    def test_is_available_has_no_network_and_reads_config(self):
        home = tempfile.mkdtemp()
        p = plugin.EngramMemoryProvider()
        p._home = home
        self.assertTrue(p.is_available())          # defaults: loopback
        with open(os.path.join(home, "engram.json"), "w") as f:
            json.dump({"mcp_url": "http://10.1.2.3:8080/sse"}, f)
        self.assertFalse(p.is_available())
        self.assertIn("loopback", p.unavailable_reason())


class TestPrefetch(unittest.TestCase):
    def setUp(self):
        self.stub = StubEngram()
        for i in range(6):
            self.stub.add(f"note {i}", f"body {i}")
        self.stub.add("Weekly fold: logs", "gist", evidence="inferred", why="derived_from set")
        self.stub.add("THOUGHT: maybe", "hunch", evidence="inferred",
                      why="agent thought: unverified idea, not a fact")

    def tearDown(self):
        self.stub.close()

    def test_labels_and_no_repeats_within_a_session(self):
        p = make(self.stub, recall_limit=4)
        first = p.prefetch("what do we know", session_id="s1")
        self.assertIn("(seen)", first)
        self.assertEqual(p.recall_status().count, 4)
        second = p.prefetch("what do we know", session_id="s1")
        ids1 = {l.split("]")[0] for l in first.splitlines()[1:]}
        ids2 = {l.split("]")[0] for l in second.splitlines()[1:]}
        self.assertEqual(len(ids2), 4)
        self.assertFalse(ids1 & ids2, "already-shown memories must not come back")
        self.assertIn("inferred: a summary, not a quote", second)
        self.assertIn("thought: unverified idea, not a fact", second)
        self.assertEqual(self.stub.calls[-1][1]["exclude_ids"], sorted(int(i.strip("- [")) for i in ids1))
        # A different session starts fresh.
        third = p.prefetch("what do we know", session_id="s2")
        self.assertEqual({l.split("]")[0] for l in third.splitlines()[1:]}, ids1)

    def test_old_engram_without_exclude_ids_still_gets_no_repeats(self):
        self.stub.old = True
        p = make(self.stub, recall_limit=3)
        a = p.prefetch("q", session_id="s1")
        b = p.prefetch("q", session_id="s1")
        ia = {l.split("]")[0] for l in a.splitlines()[1:]}
        ib = {l.split("]")[0] for l in b.splitlines()[1:]}
        self.assertEqual(len(ib), 3)
        self.assertFalse(ia & ib)

    def test_trivial_prompts_skip_recall(self):
        p = make(self.stub)
        for q in ("ok", "thanks!", "/help", "  "):
            self.assertEqual(p.prefetch(q), "")
        self.assertEqual(self.stub.calls, [])

    def test_structured_content_answers_decode(self):
        self.stub.structured = True
        p = make(self.stub, recall_limit=2)
        self.assertEqual(len(p.prefetch("q").splitlines()), 3)

    def test_unreachable_engram_returns_empty_quickly(self):
        p = make(self.stub)
        self.stub.close()
        t = time.monotonic()
        self.assertEqual(p.prefetch("anything at all"), "")
        self.assertLess(time.monotonic() - t, 4)
        self.assertIsNone(p.recall_status())


class TestAuth(unittest.TestCase):
    def test_token_is_sent_and_a_wrong_one_is_reported(self):
        stub = StubEngram(token="right-token-0123456789abcdef")
        stub.add("n", "b")
        try:
            os.environ["ENGRAM_MCP_TOKEN"] = "right-token-0123456789abcdef"
            p = make(stub)
            self.assertIn("(seen)", p.prefetch("q"))
            self.assertIn("Bearer right-token-0123456789abcdef", stub.auth_seen)
            os.environ["ENGRAM_MCP_TOKEN"] = "wrong"
            p = make(stub)
            out = json.loads(p.handle_tool_call("engram_recall", {"query": "q"}))
            self.assertIn("HTTP 401", out["error"])
        finally:
            os.environ.pop("ENGRAM_MCP_TOKEN", None)
            stub.close()

    def test_endpoint_on_another_origin_is_refused(self):
        stub = StubEngram(evil_endpoint=True)
        try:
            p = make(stub)
            out = json.loads(p.handle_tool_call("engram_recall", {"query": "q"}))
            self.assertIn("another origin", out["error"])
        finally:
            stub.close()


class TestWrites(unittest.TestCase):
    def setUp(self):
        self.stub = StubEngram()

    def tearDown(self):
        self.stub.close()

    def test_sync_turn_remember(self):
        p = make(self.stub)
        p.sync_turn("How do I rotate the key?", "Run rotate.sh then restart.")
        p.sync_turn("ok", "fine")                     # trivial: skipped
        p.shutdown()
        rem = [a for n, a in self.stub.calls if n == "remember"]
        self.assertEqual(len(rem), 1)
        self.assertTrue(rem[0]["subject"].startswith("Hermes turn: How do I rotate"))
        self.assertIn("Assistant: Run rotate.sh", rem[0]["body"])
        self.assertEqual(rem[0]["project"], "hermes")

    def test_sync_turn_ingest(self):
        os.environ["ENGRAM_INGEST_TOKEN"] = self.stub.ingest_token
        try:
            p = make(self.stub, turn_capture="ingest")
            p.sync_turn("Where is the backup?", "In s3://bucket/backups.", session_id="abc")
            p.shutdown()
        finally:
            os.environ.pop("ENGRAM_INGEST_TOKEN", None)
        self.assertEqual(len(self.stub.ingested), 1)
        got = self.stub.ingested[0]
        self.assertEqual(got["prompt"], "Where is the backup?")
        self.assertEqual(got["url"], "hermes://session/abc")
        self.assertTrue(got["exchange_id"].startswith("hermes-"))
        self.assertEqual(self.stub.calls, [])

    def test_off_and_non_primary_contexts_write_nothing(self):
        p = make(self.stub, turn_capture="off")
        p.sync_turn("a real question here", "answer")
        q = make(self.stub, agent_context="subagent")
        q.sync_turn("a real question here", "answer")
        q.on_memory_write("add", "memory", "User prefers metric units")
        p.shutdown(); q.shutdown()
        self.assertEqual(self.stub.calls, [])

    def test_memory_mirror_add_replace_supersede_remove(self):
        p = make(self.stub)
        p.on_memory_write("add", "user", "Prefers short answers")
        p.shutdown()
        p.on_memory_write("replace", "user", "Prefers short answers with one example",
                          {"previous_content": "Prefers short answers"})
        p.shutdown()
        p.on_memory_write("remove", "user", "Prefers short answers with one example")
        p.shutdown()
        rem = [a for n, a in self.stub.calls if n == "remember"]
        self.assertEqual(len(rem), 2)
        self.assertTrue(rem[0]["subject"].startswith("Hermes USER.md: "))
        self.assertEqual(self.stub.superseded, [(1, 2)])
        self.assertEqual([n for n, _ in self.stub.calls].count("supersede"), 1)

    def test_session_end_records_the_prompts(self):
        p = make(self.stub, turn_capture="off")
        p.sync_turn("First question about billing", "a")
        p.sync_turn("Second question about invoices", "b")
        p.on_session_end([])
        rem = [a for n, a in self.stub.calls if n == "remember"]
        self.assertEqual(len(rem), 1)
        self.assertIn("Hermes session", rem[0]["subject"])
        self.assertIn("- Second question about invoices", rem[0]["body"])


class TestTools(unittest.TestCase):
    def setUp(self):
        self.stub = StubEngram()
        self.p = make(self.stub)

    def tearDown(self):
        self.stub.close()

    def test_remember_recall_supersede(self):
        a = json.loads(self.p.handle_tool_call("engram_remember", {"subject": "Port", "body": "8080"}))
        b = json.loads(self.p.handle_tool_call("engram_remember", {"subject": "Port", "body": "8443 now"}))
        s = json.loads(self.p.handle_tool_call("engram_supersede", {"old_id": a["id"], "new_id": b["id"]}))
        self.assertEqual(s, {"ok": True, "superseded": a["id"], "by": b["id"]})
        r = json.loads(self.p.handle_tool_call("engram_recall", {"query": "port", "limit": 50}))
        self.assertEqual([x["id"] for x in r["results"]], [b["id"]])
        self.assertEqual(self.stub.calls[-1][1]["limit"], 20, "limit is capped")

    def test_bad_arguments(self):
        self.assertIn("error", json.loads(self.p.handle_tool_call("engram_recall", {})))
        self.assertIn("error", json.loads(self.p.handle_tool_call("engram_remember", {"subject": "x"})))
        self.assertIn("error", json.loads(self.p.handle_tool_call("engram_supersede", {"old_id": "a"})))
        self.assertIn("unknown tool", json.loads(self.p.handle_tool_call("nope", {}))["error"])


class TestConfig(unittest.TestCase):
    def test_save_config_validates_and_writes(self):
        home = tempfile.mkdtemp()
        p = plugin.EngramMemoryProvider()
        p.save_config({"turn_capture": "ingest", "mcp_url": "http://127.0.0.1:9000/sse", "junk": 1}, home)
        with open(os.path.join(home, "engram.json")) as f:
            saved = json.load(f)
        self.assertEqual(saved, {"turn_capture": "ingest", "mcp_url": "http://127.0.0.1:9000/sse"})
        with self.assertRaises(ValueError):
            p.save_config({"turn_capture": "everything"}, home)
        with self.assertRaises(ValueError):
            p.save_config({"mcp_url": "http://brain.example.com/sse"}, home)

    def test_schema_secret_uses_env_var(self):
        sch = {f["key"]: f for f in plugin.EngramMemoryProvider().get_config_schema()}
        self.assertTrue(sch["mcp_token"]["secret"])
        self.assertEqual(sch["mcp_token"]["env_var"], "ENGRAM_MCP_TOKEN")

    def test_default_project_follows_the_profile(self):
        stub = StubEngram()
        try:
            base = tempfile.mkdtemp()
            home = os.path.join(base, "coder"); os.makedirs(home)
            with open(os.path.join(home, "engram.json"), "w") as f:
                json.dump({"mcp_url": stub.sse_url}, f)
            p = plugin.EngramMemoryProvider()
            p.initialize("s", hermes_home=home)
            self.assertEqual(p._project, "hermes-coder")
            home2 = os.path.join(base, ".hermes"); os.makedirs(home2)
            p.initialize("s", hermes_home=home2)
            self.assertEqual(p._project, "hermes")
        finally:
            stub.close()


if __name__ == "__main__":
    unittest.main()
