#!/usr/bin/env bash
# Reproducible ~25-second Wise Memory terminal demo.
#
# Runs entirely inside an isolated temporary git repository under mktemp
# (writes nothing to the user's real repository or $HOME config files).
# Set DEMO_FAST=1 to skip display pauses (e.g. for automated smoke tests).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
DEMO_FAST="${DEMO_FAST:-0}"

# Isolate from host model/harness env vars so demo output is 100% reproducible.
unset WISEMEM_MODEL WISEMEM_HARNESS WISEMEM_EFFORT \
      ANTHROPIC_MODEL CLAUDE_MODEL OPENAI_MODEL CODEX_MODEL \
      GEMINI_MODEL AGENT_MODEL LLM_MODEL OPENROUTER_MODEL \
      OLLAMA_MODEL DEEPSEEK_MODEL QWEN_MODEL XAI_MODEL \
      MISTRAL_MODEL BEDROCK_MODEL VERTEX_MODEL

# Isolate from host Git environment, config, and hooks so the demo can never
# read or modify the caller's real Git repository (e.g. when run inside a hook).
for _git_var in $(compgen -e GIT_ || true); do
  unset "$_git_var"
done
unset _git_var
export GIT_CONFIG_NOSYSTEM=1
export GIT_CONFIG_GLOBAL=/dev/null
export GIT_ATTR_NOSYSTEM=1
export GIT_TERMINAL_PROMPT=0

# Prefer installed CLIs when available, otherwise run straight from this checkout.
if command -v wisemem >/dev/null 2>&1 && command -v wisemem-agent >/dev/null 2>&1; then
  run_wisemem() { wisemem "$@"; }
  run_wisemem_agent() { wisemem-agent "$@"; }
else
  run_wisemem() { PYTHONPATH="$REPO_ROOT/src" python3 -m wisemem.cli "$@"; }
  run_wisemem_agent() { PYTHONPATH="$REPO_ROOT/src" python3 -m wisemem_agent.cli "$@"; }
fi

# ANSI palette (clean dark terminal legibility)
BOLD=$'\033[1m'
DIM=$'\033[2m'
CYAN=$'\033[36m'
GREEN=$'\033[32m'
YELLOW=$'\033[33m'
MAGENTA=$'\033[35m'
RESET=$'\033[0m'

pause() {
  if [ "$DEMO_FAST" != "1" ]; then
    sleep "$1"
  fi
}

banner() {
  printf '\n%s%s── %s %s\n' "$BOLD" "$CYAN" "$1" "$RESET"
}

show_cmd() {
  printf '%s$ %s%s\n' "$YELLOW" "$1" "$RESET"
}

BASE_TMP="${TMPDIR:-/tmp}"
TMPDIR_DEMO="$(mktemp -d "${BASE_TMP%/}/wisemem-demo.XXXXXX")"
trap 'rm -rf "$TMPDIR_DEMO"' EXIT

DEMO_REPO="$TMPDIR_DEMO/voice-service"
EVAL_DIR="$TMPDIR_DEMO/evals"
mkdir -p "$DEMO_REPO/src" "$EVAL_DIR"
export GIT_CEILING_DIRECTORIES="$TMPDIR_DEMO"

run_git() {
  git -c core.hooksPath=/dev/null -C "$DEMO_REPO" "$@"
}

# Build a miniature realistic git repository with a revert hotspot & pytest config.
run_git init -q --template= -b main
run_git config user.name "Wise Memory Demo"
run_git config user.email "demo@wisemem.ai"
run_git config commit.gpgsign false
run_git config tag.gpgsign false

cat >"$DEMO_REPO/pyproject.toml" <<'EOF'
[project]
name = "voice-service"
version = "0.1.0"

[tool.pytest.ini_options]
testpaths = ["tests"]
EOF

cat >"$DEMO_REPO/src/voice_controller.py" <<'EOF'
"""Voice-agent silence & turn-boundary controller."""

SILENCE_TIMEOUT_SEC = 4.0

def should_hangup(silence_sec: float, waiting_for_lookup: bool = False) -> bool:
    return silence_sec >= SILENCE_TIMEOUT_SEC
EOF

cat >"$DEMO_REPO/src/format_utils.py" <<'EOF'
"""Clean helper module with zero regression traps."""

def mask_account(number: str) -> str:
    return "*" * max(0, len(number) - 4) + number[-4:]
EOF

run_git add pyproject.toml src/voice_controller.py src/format_utils.py
run_git commit -q -m "feat: initial voice controller and formatting utils"

# Commit 2: naive fix attempt
cat >"$DEMO_REPO/src/voice_controller.py" <<'EOF'
"""Voice-agent silence & turn-boundary controller."""

SILENCE_TIMEOUT_SEC = 12.0

def should_hangup(silence_sec: float, waiting_for_lookup: bool = False) -> bool:
    return silence_sec >= SILENCE_TIMEOUT_SEC
EOF
run_git add src/voice_controller.py
run_git commit -q -m "fix: raise silence timeout to 12s for claude-sonnet-4-5 voice calls"

# Commit 3: revert (creates a genuine Day-1 revert hotspot for `wisemem scan`)
run_git revert --no-edit HEAD >/dev/null 2>&1

# Prepare sim.eval_result.v2 eval reports outside sim-log/ with timestamps strictly
# after predict time so predictions are genuinely pre-measurement (not late).
TS_BASE="$(python3 -c 'from datetime import datetime, timedelta, timezone; print((datetime.now(timezone.utc) + timedelta(seconds=60)).strftime("%Y-%m-%dT%H:%M:%SZ"))')"
TS_DROPPED="$(python3 -c 'from datetime import datetime, timedelta, timezone; print((datetime.now(timezone.utc) + timedelta(seconds=120)).strftime("%Y-%m-%dT%H:%M:%SZ"))')"
TS_KEPT="$(python3 -c 'from datetime import datetime, timedelta, timezone; print((datetime.now(timezone.utc) + timedelta(seconds=180)).strftime("%Y-%m-%dT%H:%M:%SZ"))')"

cat >"$EVAL_DIR/baseline.json" <<EOF
{
  "schema": "sim.eval_result.v2",
  "evaluator_id": "pytest",
  "benchmark_id": "voice-evals",
  "candidate_ref": "base-sha",
  "measured_at": "$TS_BASE",
  "cases": {
    "test_account_lookup_pause": "fail",
    "test_voicemail_hangup": "pass",
    "test_greeting_latency": "pass",
    "test_mask_account": "pass"
  }
}
EOF

cat >"$EVAL_DIR/dropped_12s.json" <<EOF
{
  "schema": "sim.eval_result.v2",
  "evaluator_id": "pytest",
  "benchmark_id": "voice-evals",
  "candidate_ref": "try-12s",
  "measured_at": "$TS_DROPPED",
  "cases": {
    "test_account_lookup_pause": "pass",
    "test_voicemail_hangup": "fail",
    "test_greeting_latency": "pass",
    "test_mask_account": "pass"
  }
}
EOF

cat >"$EVAL_DIR/kept_intent_pause.json" <<EOF
{
  "schema": "sim.eval_result.v2",
  "evaluator_id": "pytest",
  "benchmark_id": "voice-evals",
  "candidate_ref": "intent-guard",
  "measured_at": "$TS_KEPT",
  "cases": {
    "test_account_lookup_pause": "pass",
    "test_voicemail_hangup": "pass",
    "test_greeting_latency": "pass",
    "test_mask_account": "pass"
  }
}
EOF

cd "$DEMO_REPO"

printf '%s%sWise Memory (wisemem) — Zero-Noise Regression & Model-Switch Guard%s\n' "$BOLD" "$MAGENTA" "$RESET"
printf '%sIsolated temp repo: %s%s\n' "$DIM" "$DEMO_REPO" "$RESET"
pause 1.2

# ── Step 1: Day-1 git history scan ──────────────────────────────────────────
banner "1. Day-1 read-only scan (zero files written)"
show_cmd "wisemem scan --top 3"
run_wisemem scan --top 3
pause 3.2

# ── Step 2: Record a dropped regression + kept workaround under claude-sonnet-4-5
banner "2. Record dropped regression & kept fix under claude-sonnet-4-5"
show_cmd "wisemem predict --problem silence-timeout --what 'Raise silence timeout to 12s' --file src/voice_controller.py --predict test_account_lookup_pause"
ATT_DROPPED="$(run_wisemem predict \
  --problem silence-timeout \
  --what "Raise silence timeout to 12s" \
  --file src/voice_controller.py \
  --predict test_account_lookup_pause)"
printf '%s\n' "$ATT_DROPPED"

show_cmd "wisemem-agent record $ATT_DROPPED --results evals/dropped_12s.json --baseline evals/baseline.json --dropped --model claude-sonnet-4-5 --note '12s timeout traps voicemail bots; use intent pause guard'"
run_wisemem_agent record "$ATT_DROPPED" \
  --results "$EVAL_DIR/dropped_12s.json" \
  --baseline "$EVAL_DIR/baseline.json" \
  --dropped \
  --model claude-sonnet-4-5 \
  --harness claude-code \
  --no-home-config \
  --note "12s timeout traps voicemail bots; use intent pause guard"

ATT_KEPT="$(run_wisemem predict \
  --problem intent-pause-guard \
  --what "Hold turn only while caller says one second during lookup" \
  --file src/voice_controller.py \
  --predict test_account_lookup_pause)"
run_wisemem_agent record "$ATT_KEPT" \
  --results "$EVAL_DIR/kept_intent_pause.json" \
  --baseline "$EVAL_DIR/baseline.json" \
  --kept \
  --model claude-sonnet-4-5 \
  --harness claude-code \
  --no-home-config \
  --note "Keeps voicemail hangup crisp while preventing lookup disconnects"
pause 3.5

# ── Step 3: Switch model to gpt-5.4 — clean file (0 bytes) vs flagged file ──
banner "3. Switch model to gpt-5.4 — risk-only pre-edit hook"
show_cmd "wisemem-agent pre-edit --file src/format_utils.py --model gpt-5.4 --no-home-config"
CLEAN_OUT="$(run_wisemem_agent pre-edit --file src/format_utils.py --model gpt-5.4 --harness codex --no-home-config --fail-open)"
CLEAN_BYTES="$(printf '%s' "$CLEAN_OUT" | wc -c | tr -d ' ')"
printf '%s(emitted %s bytes — 100%% silent on clean files)%s\n' "$GREEN" "$CLEAN_BYTES" "$RESET"
if [ "$CLEAN_BYTES" != "0" ]; then
  echo "ERROR: expected 0 bytes on clean file, got $CLEAN_BYTES" >&2
  exit 1
fi
pause 2.4

show_cmd "wisemem-agent pre-edit --file src/voice_controller.py --model gpt-5.4 --no-home-config"
run_wisemem_agent pre-edit --file src/voice_controller.py --model gpt-5.4 --harness codex --no-home-config --fail-open
pause 4.2

# ── Step 4: Automatic model-upgrade re-verification checklist ───────────────
banner "4. Model-upgrade re-verification plan (auto-scoped to gpt-5.4)"
show_cmd "wisemem-agent upgrade-plan --model gpt-5.4 --no-home-config"
run_wisemem_agent upgrade-plan --model gpt-5.4 --harness codex --no-home-config
pause 4.0

printf '\n%s%sDone. Zero files touched outside %s.%s\n' "$BOLD" "$GREEN" "$TMPDIR_DEMO" "$RESET"
pause 1.5
