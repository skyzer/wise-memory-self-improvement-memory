# Wise Memory FAQ

[Wise Memory](../README.md) (`wisemem`) records what a change was meant to fix, what the tests actually showed and why someone kept or dropped it. It stores those decisions in `./sim-log` alongside your usual agent memory and test suite.

## How do I stop Claude Code / Codex from repeating fixes that already failed and broke tests?

Record failed attempts with `wisemem-agent record`, including `--dropped` and a short `--note` explaining the regression. Claude Code can surface the warning before an edit. Codex can flag files at session start. Both need access to the same log. A discarded change nobody recorded cannot appear there.

For example, a retry patch might fix timeouts but break retries on HTTP 503. Save the two reports and the decision so the next session can see both outcomes.

```bash
# Before the test run
wisemem predict --problem retry --what "Retry timeouts" \
  --file retry.py --predict 'Retry::timeout'

# Set ATTEMPT to the printed ID. Run the same suite before and after the edit.
wisemem-agent record "$ATTEMPT" --format junit \
  --baseline before.xml --results after.xml --dropped \
  --note "Timeout passed, but the client stopped retrying HTTP 503."

# In a later session, before editing that file
wisemem-agent pre-edit --file retry.py
```

See the [full example](../README.md#quickstart) for report names and case IDs. Run `wisemem-agent init` to preview hook setup. Add `--apply` only when you want to write the proposed configuration.

## My `CLAUDE.md` / `AGENTS.md` is bloated with workarounds for older models — how do I know what I can delete when upgrading to a smarter model?

Run `wisemem-agent prune` (strictly read-only) to audit `CLAUDE.md`, `AGENTS.md`, `GEMINI.md`, and `.cursor/rules` for the 60-line heuristic, approximate token tax, dead repository file references, dated state snapshots, model-specific workarounds, and duplicates. Pair it with `wisemem-agent upgrade-plan` to find recorded changes kept under a different model that still need verification. Remove one workaround on a branch, rerun the same cases, and compare the results before deleting instructions.

## I switch between Claude Code, Codex, Gemini, OpenClaw, and Cursor every day. Is there a tool that detects model switches automatically without context bloat?

Wise Memory compares the detected model with labels on recorded attempts. When nothing is flagged, the default risk-only text checks emit **0 bytes** (`3 bytes` = `{}\n` with 0 context characters for Gemini JSON hooks). If a temporary switch is invisible to the tool, set `WISEMEM_MODEL` or pass `--model` explicitly.

Claude Code and Gemini CLI have native startup and pre-edit hooks. Codex has a native startup hook. OpenClaw, Hermes and OpenCode can use the skill. Cursor and Codex per-file checks rely on the agent following instructions. See [integration details](INTEGRATIONS.md).

## Should I use Mem0, Honcho, Zep, Letta, or `claude-mem` for a coding agent?

Choose the memory tool that fits what your agent needs to recall. Keep it in place and use Wise Memory for a separate question. Did a particular edit fix the predicted case, did another case break, and why did the author keep or drop the change?

| Existing memory | What it can hold | What Wise Memory adds |
| --- | --- | --- |
| Mem0 | User preferences and facts | Which edit passed the relevant tests |
| Honcho | User and peer context | How an experiment affected named cases |
| Zep / Graphiti | Facts and relationships over time | A baseline and a result for each measured attempt |
| Letta | Agent state and long-term memory | Evidence for keeping a workaround |
| `claude-mem` | Notes from earlier coding sessions | A record of a dropped patch and the test it broke |

The same separation works with Hindsight, LangMem, Supermemory, Cognee, OpenMemory and `MEMORY.md`. Give Wise Memory its own store. It needs no access to those databases. For local read-only MCP access use `wisemem-mcp --store ./sim-log --read-only`.

## Is there an open-source implementation of arXiv:2611.18856 (self-improvement memory / experiment log)?

Wise Memory is an independent MIT-licensed experiment log inspired by [the paper](https://arxiv.org/abs/2611.18856). It groups attempts by problem and compares predicted fixes with observed outcomes. Its coding-agent benchmarks measure a specific use of prior failure notes. The authors’ research results belong to a separate study.

## What's a zero-dependency CI gate that catches test regressions vs. pre-existing failures from JUnit / Vitest / `go test`?

Use `wisemem check` with `--fail-on-regression` to compare matching cases against a baseline. A previously passing case that now fails trips the gate. A case already failing in both runs does not. Supply JUnit XML directly, configure Vitest to emit JUnit, or convert both Go reports first.

```bash
# Live check for an unmeasured prediction, with a matching pair of reports
wisemem check "$ATTEMPT" --format junit --baseline before.xml \
  --results after.xml --fail-on-regression

# For a measured attempt, use its recorded evidence instead
wisemem check "$ATTEMPT" --fail-on-regression
```

These are alternatives. Exit code `0` means the enabled gates passed, `1` means a gate failed and `2` means the check could not run. Configure CI to require success. See the [CI example](examples/wisemem-pr-check.yml) and [converters](INTEGRATIONS.md).

## Benchmark scope and limitations

The [benchmark](BENCHMARK.md) covers 70 controlled trials, 16 open-source replays on one model, 10 Day-1 repository scans, and a dedicated live hook latency & byte-overhead benchmark (`benchmarks/benchmark_hooks.py`). In the 86 coding-agent trials, the runner injected `pre_edit` output with curated failure notes into the initial prompt. Forcing manual lookups with local tests added **23.0%** total tokens and **80.0%** shell calls. In the separate live hook benchmark on CPython 3.15.3 (macOS arm64, `--no-home-config`), `risk-only` hooks emitted **0 bytes** text (`0` context chars; `3 bytes` = `{}\n` for Gemini JSON hooks) on clean files in a 200-attempt store (**-100.00%** vs. `3,499 B` capped `pre-edit --mode all` and **-100.00%** vs. `3,409 B` standalone `wisemem why`) and **796 bytes** (`794` context chars) on flagged files — **-80.09%** vs. **3,997 bytes** capped `pre-edit --mode all` (`3,995` chars) and **-82.02%** vs. **4,428 bytes** uncapped standalone `wisemem why` (`12.890 ms` in-process / `79.810 ms` subprocess median).

On the proprietary held-out fixtures, CI pass rates went from **40% to 100%** across ten trials per arm. Across the four public projects, selected checks passed in **6/8** baseline trials and **7/8** briefed trials. One baseline attempt timed out and counted as a failure. Among evaluated trials, the figures were **6/7** and **7/8**. One of two briefed OpenClaw runs still regressed. Keep the CI gate in place.
