---
name: wisemem
description: Wise Memory (wisemem) — zero-noise experiment log, automatic model-switch drift guard, and read-only instruction-file auditor for coding agents. Emits 0 bytes on clean files; warns only on prior dropped regressions, audit-flagged fixes, or unverified cross-model drift. Coexists beside any memory layer without touching it.
version: 1.1.0
homepage: https://wisemem.ai
repository: https://github.com/skyzer/wise-memory-self-improvement-memory
---

# Wise Memory (`wisemem`) — Zero-Noise Regression & Model-Switch Guard

Use Wise Memory when a change is judged by a repeatable test or eval and its outcome—kept **or** dropped—is worth leaving for the next session or model upgrade.

**Strict coexistence:** `./sim-log/` is an experiment log only. Wise Memory never replaces or modifies `MEMORY.md`, Mem0, Honcho, Zep/Graphiti, Letta, Hindsight, LangMem, Supermemory, Cognee, `claude-mem`, OpenMemory, or any other memory store. Core `wisemem` writes only inside `--store` (default `./sim-log`).

## Zero-Noise Risk-Only Workflow

1. **Startup index (silent when clean — 0 bytes when no risks apply):**
   If `./sim-log/` exists and a native `SessionStart`/`BeforeAgent` hook did not already inject Wise Memory output, run once at session start:

   ```bash
   wisemem-agent --store sim-log session-start --fail-open
   ```

   Auto-detects your active harness & model and prints **nothing** unless model-switch drift, unresolved dropped regression traps, or flagged files exist. When risks exist, it lists the exact `Flagged files` in the store.

2. **Targeted pre-edit check on flagged files only:**
   Do **not** run manual `wisemem why` on unflagged files when tests are already local (live benchmarks showed routine manual lookups add +23% tokens and +80% shell calls). If your harness lacks a native `PreToolUse`/`BeforeTool` hook, check the `Flagged files` line from `session-start`:
   - If it is a complete list, run `pre-edit` **only** before editing a listed file (or after a failed edit):

     ```bash
     wisemem-agent --store sim-log pre-edit --file <repository/path> --fail-open
     ```

   - If it says `TRUNCATED`, run `wisemem-agent --store sim-log session-start --output json` for the full list or run `pre-edit` before editing unlisted files.
   - Default mode is `--mode risk-only` (0 bytes on clean files; compact warnings only on dropped regressions, audit-flagged kept attempts, or unverified cross-model drift).

3. **Record test-measured fixes or dropped attempts (auto-stamps harness & model):**
   Before running tests with your change, write down what you expect it to fix:

   ```bash
   wisemem --store sim-log predict \
     --problem <slug> \
     --what "<the change, in one sentence>" \
     --file <repository/path> \
     --predict <case-name>
   ```

   After running baseline (without the change) and candidate (with the change), record the measurement with `wisemem-agent record` so your active harness & model are stamped automatically for future model switches:

   ```bash
   wisemem-agent --store sim-log record <attempt-id> \
     --results <after-file> \
     --baseline <before-file> \
     --format junit \
     --kept \
     --note "<why kept or dropped>"
   ```

   Supports `--format eval-json` (default), `junit`, `go-test`, and `node-test`. Pass `--dropped` for abandoned changes so future sessions never retry the same regression trap.

4. **Read-only instruction-file hygiene audit (`prune`):**
   Audit `CLAUDE.md`, `AGENTS.md`, `GEMINI.md`, and repo rules files strictly read-only (writes zero files) to surface dead file paths, bloated sections, duplicate rules, and stale model workarounds cross-referenced against `sim-log/`:

   ```bash
   wisemem-agent --store sim-log prune
   ```

5. **Automatic model-upgrade re-verification checklist (`upgrade-plan`):**
   After switching models (e.g. `claude-sonnet-4-5` → `gpt-5.4` or `gemini-2.5-pro`), generate a read-only re-verification checklist of kept workarounds verified only under older models (auto-detects your active model when `--reference` is omitted):

   ```bash
   wisemem-agent --store sim-log upgrade-plan
   ```

## Additional Read-Only Commands

- **Day-1 git hotspot scan (read-only, zero files written):** `wisemem scan`
- **Policy-gated CI / PR check:** `wisemem check <attempt-id> --fail-on-regression --fail-on-missed`
- **Before/after `%` summary:** `wisemem tldr`
- **Confined read-only MCP server:** `wisemem-mcp --store ./sim-log --read-only`
- **Universal zero-noise hook setup (dry-run by default):** `wisemem-agent init` (pass `--apply` to write)
