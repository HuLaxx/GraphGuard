"""Build the PR comment for .github/workflows/analyst-ui.yml from the files the run produced."""
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

LOGS = Path("ci-logs")
EVIDENCE = Path("frontend/analyst-evidence/results.jsonl")
PLAYWRIGHT = Path("frontend/test-results/analyst.json")


def junit(name: str) -> str:
    path = LOGS / f"{name}.xml"
    if not path.exists():
        return "did not run"
    suite = ET.parse(path).getroot().find("testsuite")
    total, bad, skipped = (int(suite.get(key, 0)) for key in ("tests", "failures", "skipped"))
    bad += int(suite.get("errors", 0))
    return f"**{total - bad - skipped} passed**, {bad} failed, {skipped} skipped"


def grep(name: str, pattern: str) -> str:
    path = LOGS / name
    text = re.sub(r"\x1b\[[0-9;]*m", "", path.read_text(errors="replace")) if path.exists() else ""
    found = re.findall(pattern, text)
    return found[-1].strip() if found else "did not run"


def main() -> None:
    status = os.environ.get("JOB_STATUS", "unknown")
    rows = [json.loads(line) for line in EVIDENCE.read_text().splitlines()] if EVIDENCE.exists() else []
    stats = json.loads(PLAYWRIGHT.read_text())["stats"] if PLAYWRIGHT.exists() else None
    axe = [row for row in rows if row["kind"] == "axe"]
    outage = next((row for row in rows if row["kind"] == "outage"), None)

    out = [
        "<!-- graphguard-analyst-ui -->",
        f"## Analyst UI: states, outage and accessibility: {'PASSED' if status == 'success' else status.upper()}",
        f"Commit `{os.environ.get('HEAD_SHA', '')[:7]}` · [run]({os.environ.get('RUN_URL', '')}) · synthetic data, "
        "production build, real GraphQL API, real Neo4j 5.13 container",
        "",
        "| Check | Result |", "| --- | --- |",
        f"| GraphQL contract (pytest) | {junit('contract')} |",
        f"| Resolvers on real Neo4j, seeded with the ingestion Cypher | {junit('neo4j')} |",
        f"| Coverage of `backend.graphql`, both runs | {grep('neo4j.log', r'TOTAL.*?([0-9]+%)')} |",
        f"| Frontend unit tests (vitest) | {grep('vitest.log', r'Tests +(.+)')} |",
    ]
    if stats:
        out.append(f"| Browser suite (Chromium) | **{stats['expected']} passed**, {stats['unexpected']} failed, {stats['flaky']} flaky |")
    else:
        out.append("| Browser suite (Chromium) | did not run |")
    if axe:
        out.append(f"| axe scans, WCAG 2.2 AA and best practice | **{len(axe)} page states, {sum(row['violations'] for row in axe)} violations** |")
        out.append(f"| Text nodes whose contrast axe could not compute | {sum(row['contrastUnknown'] for row in axe)} across all scans |")
    if outage:
        out.append(f"| Neo4j container stopped under an open page | shown as down within {outage['detectedMs'] / 1000:.1f} s of the stop command |")
        out.append(f"| Neo4j healthy again | page recovered by itself after {outage['recoveredMs'] / 1000:.1f} s |")
    if axe:
        out += ["", "<details><summary>axe result per page state</summary>", "", "| State | Violations | Rules passed | Contrast unknown |", "| --- | --- | --- | --- |"]
        out += [f"| {row['label']} | {row['violations']} | {row['rulesPassed']} | {row['contrastUnknown']} |" for row in axe]
        out += ["", "</details>"]
    if status != "success":
        for log in sorted(LOGS.glob("*.log")):
            tail = "\n".join(log.read_text(errors="replace").splitlines()[-60:])[-9000:]
            out += ["", f"<details><summary>{log.name} (last 60 lines)</summary>", "", "````", re.sub(r"\x1b\[[0-9;]*m", "", tail), "````", "", "</details>"]
    sys.stdout.write("\n".join(out)[:64000] + "\n")


if __name__ == "__main__":
    main()
