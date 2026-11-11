# DRAFT, NOT SENT — intro for the catalog PR description / Discord

**engram memory provider for Hermes (community, self-hosted)**

engram is an open-source (MIT) memory server you run yourself (Postgres +
pgvector, one container). This plugin adds it as Hermes's external memory
provider. It is additive: MEMORY.md and USER.md stay on and unchanged, and the
plugin also mirrors what Hermes writes there.

What it adds over the built-in files:
- recall by meaning each turn, a few relevant memories out of thousands, instead of a file that is always in the prompt;
- ranking that strengthens with use and decays without it, and links between memories that are recalled together (path links), so later searches can follow them;
- supersede instead of overwrite: a changed fact replaces the old one in ranking and the old one stays as history (this also happens when Hermes edits a line in MEMORY.md/USER.md);
- every result labelled seen (observed / sourced), inferred (a summary) or thought (unverified idea), so a summary is never presented as a quote;
- no repeats within a session: memories already shown are left out and the slots go to new ones.

Honest limits: it needs a running engram server (it does not start one), and
engram needs an embedding provider (Gemini, OpenAI or Bedrock) to search by
meaning. Seen/inferred labels and server-side no-repeat recall need engram 0.6.0.
Turn capture is on by default (`turn_capture: remember`); set `ingest` for engram's
raw transcript store or `off` to store nothing automatically. Removing a line
from MEMORY.md does not delete anything in engram.

Hermes surfaces used: `MemoryProvider` (prefetch, sync_turn, on_memory_write,
on_session_end, on_session_switch, tools, config schema / save_config),
`spawn_context_thread`, `agent.secret_scope.get_secret`. No core overrides, no
dependencies beyond the standard library.

Disclosure: talks only to the engram URLs you configure (loopback by default;
plain http refused for any other host; an MCP endpoint that points to another
origin is refused); sends recall queries, finished turns, mirrored memory
writes and session prompt lists to engram; writes engram.json and
engram/mirror_ids.json in the Hermes home; no telemetry, self-updater, shell
commands or daemon.
