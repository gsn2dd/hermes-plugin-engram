# What remains before the catalog submission

Prepared and tested locally on 2026-11-11 (unit tests with stand-ins; an interop run
against the real engram 0.6.0 and 0.5.1 MCP servers with an offline embedder).
Nothing has been published or sent.

Needs David's OK:
1. Create the public standalone repo (e.g. github.com/<owner>/hermes-plugin-engram) and push.
2. Install Hermes in a throwaway environment (not on a box with real data) and run, at the
   commit to be pinned: `hermes plugins validate /path/to/hermes-plugin-engram --install-deps`.
   It checks the manifest, loading, declared capabilities, config_schema, the security scan and
   the no-core-override rule. None of this has been run; no Hermes code was installed or run.
3. A live run inside Hermes with a real engram (hermes memory setup -> engram; one chat; check
   prefetch, turn capture, a MEMORY.md edit superseding in engram, `hermes memory status`).
4. Fill `repo`, `sha` (full 40 chars) and `maintainer` in catalog/engram.yaml.draft; save it as
   plugin-catalog/engram.yaml in a fork of NousResearch/hermes-agent; open the PR as the repo
   owner (rule 5), with docs/INTRO_DRAFT.md as the description; wait for catalog CI.
5. Optional: an image (2:1, on raw.githubusercontent.com pinned to the commit).

Known open points (reviewers may ask):
- `hooks:` in plugin.yaml follows the memory-provider guide's example; the bundled providers omit it.
- The catalog name `engram` must not collide with another provider; none found at b50d007.
- engram's `supersede` accepts a nonexistent old id and returns ok (engram-side; seen in the
  interop run); the plugin only supersedes ids it stored itself.
- tests/stubs/agent/ is a test-only stand-in named like Hermes's own package; it is never on sys.path at runtime, but a reviewer may ask. Move it under tests/ only (it is) or rename if the scanner objects.
