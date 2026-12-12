"""guard subcommand: print and cache rules enforced by hooks/guard.py."""
from __future__ import annotations

import json
import sys

from .common import FINDINGS, OK, load_config, resolve_config
from .render import _count
from .validate import V1_NOTE, check_config, same_folder_check

# --------------------------------------------------------------------------
# guard: the rules hooks/guard.py enforces
# --------------------------------------------------------------------------

GUARD_FORMAT = 1  # hooks/guard.py refuses a --json object of any other format


def guard_rules(data: dict) -> dict:
    """The object hooks/guard.py caches: every repo, with the keys the hook reads."""
    repos = []
    for r in data.get("repos") or []:
        guard = r.get("guard") or {}
        repos.append({
            "id": r["id"], "path": r["path"], "kind": r["kind"], "never": r.get("never"),
            "allow": list(guard.get("allow") or []), "allow_env": guard.get("allow_env"),
        })
    return {"format": GUARD_FORMAT, "repos": repos}


def guard_lines(rules: dict) -> list[str]:
    lines = []
    for r in rules["repos"]:
        if r["never"]:
            lines.append(f"{'never-' + r['never']:<10}  {r['id']} {r['path']}")
        if r["kind"] == "orchestrator":
            line = f"{'checkout':<10}  {r['id']} {r['path']}"
            if r["allow"]:
                line += f"  allow: {', '.join(r['allow'])}"
            if r["allow_env"]:
                line += f"  allow_env: {r['allow_env']}"
            lines.append(line)
    return lines


def cmd_guard(args) -> int:
    path = resolve_config(args.config)
    data = load_config(path)  # exits 2 on parse, 3 on version
    if data.get("version") == 1:
        sys.stderr.write(f"{path}: {V1_NOTE}\n")
    report = check_config(data, None)
    same_folder_check(data, path, report)
    for w in report.warnings:
        sys.stderr.write(f"{path}: warning: {w}\n")
    if report.errors:
        for e in report.errors:
            sys.stderr.write(f"{path}: error: {e}\n")
        sys.stderr.write(f"{path}: {len(report.errors)} finding(s)\n")
        return FINDINGS
    rules = guard_rules(data)
    if args.json:
        sys.stdout.write(json.dumps(rules) + "\n")
        return OK
    lines = guard_lines(rules)
    sys.stdout.write(f"guard: {_count(len(lines), 'rule')} from {path}\n")
    for line in lines:
        sys.stdout.write(line + "\n")
    return OK


