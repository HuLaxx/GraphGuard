#!/usr/bin/env bash
# The promtool rule tests must FAIL on deliberately broken rules (mutation check).
# Usage: scripts/check_performance_rule_mutants.sh path/to/promtool
set -euo pipefail
PROMTOOL=${1:?path to promtool}
RULES=infrastructure/prometheus/rules/graphguard-performance.rules.yml
TESTS=infrastructure/prometheus/rules/graphguard-performance.rules.test.yml
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
mutate() {
  local name=$1 expr=$2
  sed "$expr" "$RULES" > "$work/graphguard-performance.rules.yml"
  cp "$TESTS" "$work/"
  if cmp -s "$RULES" "$work/graphguard-performance.rules.yml"; then
    echo "mutation '$name' did not apply"; exit 1
  fi
  if "$PROMTOOL" test rules "$work/graphguard-performance.rules.test.yml" > "$work/out.txt" 2>&1; then
    echo "MUTANT SURVIVED: $name"; exit 1
  fi
  echo "mutant killed: $name"
}
mutate "recall critical also fires on a warning status" 's/{metric="recall"} == 2/{metric="recall"} >= 1/'
mutate "stale-feed rule ignores its threshold" 's/> graphguard_perf_label_staleness_threshold_seconds/> 0 * graphguard_perf_label_staleness_threshold_seconds/'
mutate "precision critical without persistence" '0,/for: 1h/s//for: 0m/'
