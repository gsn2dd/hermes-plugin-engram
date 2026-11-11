# engram memory for Hermes Agent

This plugin connects [Hermes Agent](https://github.com/NousResearch/hermes-agent)
to an [engram](https://github.com/gsn2dd/engram) memory server that you run
yourself.

**It is an add-on. It does not replace anything.** Hermes's built-in
`MEMORY.md` and `USER.md` stay on and keep working as before. Hermes runs one
external memory provider at a time beside them, and this plugin is that
provider.

## What engram adds to the built-in files

The built-in files are short notes that are always in the prompt. engram is a
database that can hold thousands of memories and brings back only the few that
fit the current message.

- **Search by meaning.** Each turn, the memories closest in meaning to your
  message are added to the context, so the wording does not have to match.
- **Memories that get stronger with use, and fade without it.** Memories that
  keep being recalled rank higher. Memories nobody uses slowly rank lower. They
  are never deleted.
- **Links built by use.** Memories recalled together become linked, so later a
  search can follow those links to related context that a meaning search alone
  would miss.
- **Supersede instead of overwrite.** When a fact changes, the new memory
  replaces the old one in ranking, and the old one is kept for history. This
  plugin does that for you when Hermes edits a line in `MEMORY.md`/`USER.md`.
- **Every result says what kind of evidence it is.** `seen` means it was
  observed or has a source. `inferred` means it is a summary made from other
  memories. `thought` means it is an unverified idea. The agent is told never to
  quote an inferred result as if it had been observed.
- **No repeats in one conversation.** Memories already shown in this session
  are left out, so each turn brings new context instead of the same five items.

## What you need

- A running engram server, version 0.6.0 or newer for everything above. With
  0.5.x the plugin still works and still avoids repeats (it filters them
  itself), but results carry no seen/inferred labels. The quickest way to run
  engram is its container: see engram's README.
- Hermes Agent 0.21.6 or newer.
- No extra Python packages. The plugin uses only the Python standard library.

## Install

From the Hermes plugin catalog (once it is listed):

```bash
hermes plugins install engram
hermes memory setup        # pick "engram"
```

Or by hand: copy this folder to `$HERMES_HOME/plugins/engram/`, then set
`memory.provider: engram` in `config.yaml` (or run `hermes memory setup`).

## Settings

`hermes memory setup` asks for three things: the MCP address, the token (leave
it blank if your engram has none) and how to store finished turns. Everything is
kept in `$HERMES_HOME/engram.json`. The MCP token goes to Hermes's `.env`; if
you use `turn_capture: ingest`, add `ENGRAM_INGEST_TOKEN` to that `.env` yourself.

| Setting | Default | What it does |
|---|---|---|
| `mcp_url` | `http://127.0.0.1:8080/sse` | engram's MCP endpoint. |
| `ingest_url` | `http://127.0.0.1:8081/` | engram's ingest endpoint (used only when `turn_capture` is `ingest`). |
| `project` | `hermes-<profile>` (or `hermes` on the default profile) | The engram project memories are filed under, so each Hermes profile has its own. |
| `recall_limit` | `5` | How many memories are added to each turn. |
| `turn_capture` | `remember` | `remember`: each finished turn becomes one engram memory. `ingest`: turns go to engram's raw transcript store. `off`: turns are not stored. |
| `prefetch_timeout` | `3.0` | Seconds to wait for recall before the turn goes ahead without it. |
| `request_timeout` | `10.0` | Seconds before a request to engram gives up. |

| Secret (env var) | When it is needed |
|---|---|
| `ENGRAM_MCP_TOKEN` | When your engram sets `ENGRAM_MCP_TOKEN` (required by engram before it listens beyond loopback). |
| `ENGRAM_INGEST_TOKEN` | Only for `turn_capture: ingest`. |

## What it does each turn

| Hermes event | What the plugin does |
|---|---|
| Before a turn | Recalls memories for your message (skips "ok", "thanks", slash commands) and adds them, labelled, to the context. Gives up after `prefetch_timeout`. |
| After a turn | Stores the turn as set by `turn_capture`. |
| Hermes writes to `MEMORY.md` / `USER.md` | Adds the entry to engram. On an edit, stores the new entry and marks the old one superseded. A removal changes nothing in engram (engram does not delete). |
| End of a session | Stores one short memory listing what the session asked about. |
| Subagents and scheduled runs | Read only. They never write to engram automatically. |

Tools the agent can use: `engram_recall`, `engram_remember`, `engram_supersede`.

## What leaves your machine (disclosure)

- The plugin talks **only to the engram addresses you configure**. Plain
  `http://` is allowed only to this machine (`localhost`, `127.0.0.1`, `::1`);
  any other host must use `https://`. If engram's MCP server ever points the
  plugin at a different host, the plugin refuses and sends nothing there.
- Sent to engram: your messages (for recall), finished turns (up to 1,500
  characters of your side and 2,500 of the answer per turn in `remember` mode,
  the full turn in `ingest` mode), entries written to `MEMORY.md`/`USER.md`, and
  the list of prompts at the end of a session. Hermes scrubs recognisable
  secrets from all of this before the plugin sees it.
- engram itself sends text to the embedding provider **you** configured for it
  (for example Gemini or OpenAI) to make the search work. That is engram's
  setting, not this plugin's.
- Files written: `$HERMES_HOME/engram.json` (settings) and
  `$HERMES_HOME/engram/mirror_ids.json` (which engram memory each mirrored
  `MEMORY.md`/`USER.md` entry became, so edits can be superseded).
- No telemetry. No self-updater. No shell commands. Short-lived background
  threads only (one per write, finished at shutdown).

## Tests

```bash
python3 -m unittest discover -s tests -v
```

The tests need neither Hermes nor engram. `tests/stubs/` holds a small stand-in
for Hermes's `MemoryProvider` base class, and `tests/stub_engram.py` is a tiny
engram look-alike on `127.0.0.1` that speaks the same MCP and ingest protocols.

## Licence

MIT. See `LICENSE`.
