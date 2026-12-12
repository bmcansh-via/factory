"""plan subcommand and board payload generation."""
from __future__ import annotations

import json
import sys
from pathlib import Path

from .common import FactoryError, OK, resolve_config
from .render import loop_lines
from .validate import gates_of, load_valid, matches, stage_map

# --------------------------------------------------------------------------
# plan
# --------------------------------------------------------------------------


def resolve_role(stages: dict[str, dict], sid: str) -> str:
    role = stages[sid]["role"]
    while isinstance(role, dict):
        role = stages[role["inherit"]]["role"]
    return role


def declared_facts(data: dict) -> dict[str, bool]:
    out = {}
    for name, spec in data["facts"].items():
        out[name] = spec.get("default", False) if isinstance(spec, dict) else False
    return out


def parse_facts(data: dict, raw: list[str]) -> dict[str, bool]:
    facts = declared_facts(data)
    for item in raw or []:
        name, sep, value = item.partition("=")
        if not sep or value not in ("true", "false"):
            raise FactoryError(f"--fact expects name=true or name=false, got {item!r}")
        if name not in data["facts"]:
            raise FactoryError(f"--fact {name}: not declared under facts ({', '.join(data['facts']) or 'none'})")
        facts[name] = value == "true"
    return facts


def task_needs(stages: dict[str, dict], keys: dict[str, list[str]], stage: dict, platform: str | None) -> list[str]:
    """Board keys a stage's task waits on. A needed stage that is not a task in
    this plan (skipped, not triggered, or untracked) passes its own needs on, so
    skipping a stage never frees its dependents early."""
    out: list[str] = []
    seen: set[str] = set()

    def walk(s: dict) -> None:
        for n in s.get("needs") or []:
            if n in seen:
                continue
            seen.add(n)
            if n in keys:
                for k in keys[n]:
                    if (platform is None or len(keys[n]) == 1 or k.endswith(f"-{platform}")) and k not in out:
                        out.append(k)
            elif n in stages:
                walk(stages[n])

    walk(stage)
    return out


def build_plan(data: dict, ask_id: str, facts: dict[str, bool], platforms: list[str]) -> dict:
    stages = stage_map(data)
    order = {s["id"]: i for i, s in enumerate(data["stages"])}
    asks = {a["id"]: a for a in data["asks"]}
    if ask_id not in asks:
        raise FactoryError(f"--ask {ask_id}: unknown ask ({', '.join(asks)})")
    seed = asks[ask_id]["to"]
    fired = set()
    included = {seed}
    changed = True
    while changed:
        changed = False
        for sid in list(included):
            for n in stages[sid].get("next", []) or []:
                if n not in included:
                    included.add(n)
                    changed = True
        if any(stages[s].get("produces_diff") for s in included):
            for i, t in enumerate(data["triggers"]):
                if i not in fired and matches(t["when"], facts):
                    fired.add(i)
                    for n in t["then"]:
                        if n not in included:
                            included.add(n)
                    changed = True
    included.discard("start")

    skipped: dict[str, str] = {}
    for rule in data["skip"]:
        sid = rule["stage"]
        if sid in included and sid != seed and "when" in rule and matches(rule["when"], facts):
            skipped.setdefault(sid, rule["reason"])

    # seed first, then the rest ordered by needs with document order as the tiebreak
    rest = sorted(included - {seed}, key=order.get)
    seq = [seed]
    while rest:
        for sid in rest:
            if not (set(stages[sid].get("needs") or []) & set(rest)):
                seq.append(sid)
                rest.remove(sid)
                break
        else:  # pragma: no cover - cycles are rejected by validate
            seq += rest
            break
    if "start" in stages:
        seq.insert(0, "start")

    kept = [s for s in seq if s not in skipped]
    notes: dict[str, list[str]] = {}
    last_kept = None
    for sid in seq:
        if sid in skipped:
            notes.setdefault(last_kept, []).append(f"{stages[sid]['name']} skipped: {skipped[sid]}")
        else:
            last_kept = sid
    lines = []
    for i, sid in enumerate(kept[:-1]):
        note = f" ({'; '.join(notes[sid])})" if sid in notes else ""
        lines.append(f"stage: {stages[sid]['name']} → {stages[kept[i + 1]]['name']}{note}")
    if kept[-1] in notes:
        lines.append(f"stage: {stages[kept[-1]]['name']} ({'; '.join(notes[kept[-1]])})")

    gates = []
    for g in gates_of(data):
        if g["stage"] in kept and matches(g.get("when"), facts):
            name = stages[g["stage"]]["name"]
            when = {"before": f"before {name}", "after": f"after {name}", "on-finding": f"on finding in {name}"}[g["at"]]
            gates.append(f"{g['id']} ({when})")

    tasks = []
    explicit, per_platform, once = [], [], []
    for sid in kept:
        s = stages[sid]
        if sid == "start" or s.get("plan_task") is False:
            continue
        if s.get("per_platform") and platforms:
            if s.get("role_variants"):
                explicit.append(sid)
            else:
                per_platform.append(sid)
        else:
            once.append(sid)
    texts = []
    for sid in explicit:
        s = stages[sid]
        for i, p in enumerate(platforms):
            role = resolve_role(stages, sid)
            if i > 0 and s["role_variants"].get("port"):
                role = s["role_variants"]["port"]
            texts.append(f"{sid} {p} {role}")
    if per_platform:
        scope = "per platform" if len(platforms) > 1 else f"on {platforms[0]}"
        texts.append(f"{', '.join(per_platform)} {scope}")
    if once:
        texts.append(f"{', '.join(once)} once")

    # board tasks: one per stage, per platform where the stage is per-platform
    keys: dict[str, list[str]] = {}
    for sid in explicit + per_platform:
        keys[sid] = [f"{sid}-{p}" for p in platforms]
    for sid in once:
        keys[sid] = [sid]
    board = []
    for sid in kept:
        if sid not in keys:
            continue
        s = stages[sid]
        for i, key in enumerate(keys[sid]):
            platform = platforms[i] if sid in explicit + per_platform else None
            role = resolve_role(stages, sid)
            if platform and i > 0 and (s.get("role_variants") or {}).get("port"):
                role = s["role_variants"]["port"]
            needs = task_needs(stages, keys, s, platform)
            labels = {"step": sid, "slice": "none", "role": role}
            if platform:
                labels["platform"] = platform
            item = {
                "key": key,
                "text": f"{s['name']}" + (f" ({platform})" if platform else ""),
                "labels": labels,
                "needs": needs,
            }
            if s.get("uses"):
                item["uses"] = list(s["uses"])
            board.append(item)
    uses = [f"{stages[sid]['name']} ({', '.join(stages[sid]['uses'])})"
            for sid in kept if stages[sid].get("uses")]
    return {"stage_lines": lines, "loops": loop_lines(data, kept), "gates": gates, "uses": uses, "tasks": texts,
            "board": board, "kept": kept, "skipped": [s for s in seq if s in skipped]}


def cmd_plan(args) -> int:
    data = load_valid(resolve_config(args.config))
    facts = parse_facts(data, args.fact)
    platforms = [p for p in (args.platforms or "").split(",") if p]
    known = (data.get("platforms") or {}).get("order")
    if known:
        bad = [p for p in platforms if p not in known]
        if bad:
            raise FactoryError(f"--platforms {','.join(bad)}: not in platforms.order ({', '.join(known)})")
        platforms.sort(key=known.index)
    plan = build_plan(data, args.ask, facts, platforms)
    out = list(plan["stage_lines"])
    out += [f"loop: {line}" for line in plan["loops"]]
    if plan["gates"]:
        out.append("gates: " + ", ".join(plan["gates"]))
    if plan["uses"]:
        out.append("uses: " + "; ".join(plan["uses"]))
    if plan["tasks"]:
        out.append("tasks: " + "; ".join(plan["tasks"]))
    sys.stdout.write("\n".join(out) + "\n")
    if args.board_file:
        try:
            Path(args.board_file).write_text(json.dumps(plan["board"], indent=2) + "\n", encoding="utf-8")
        except OSError as exc:
            raise FactoryError(f"cannot write {args.board_file}: {exc.strerror}") from exc
    return OK


