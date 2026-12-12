"""garden subcommand: findings from run records, improvements, and per-model slicing."""
from __future__ import annotations

import json
import sys
from fractions import Fraction
from pathlib import Path

from .common import FINDINGS, FactoryError, OK, load_roles
from .garden_html import _garden_html_payload, _threshold_text, _write_garden_html
from .plan import resolve_role
from .scorecard import (
    COUNT_MAPS,
    REVIEW_SEVERITIES,
    Ramp,
    default_state_dir,
    effective_records,
    plugin_version,
    read_policy,
    record_config,
    warn,
)
from .validate import gates_of, stage_map

# --------------------------------------------------------------------------
# garden: findings from run records, keyed to factory.yml ids
# --------------------------------------------------------------------------

GARDEN_POLICY_SCHEMA = "garden-policy.v1.schema.json"
STAGE_KINDS = ("fail_rate", "stop_rate", "strike_rate", "wake_ups")
MEAN_METRICS = ("wake_ups", "fix_rounds")
# metric names per key kind: the spec's Metrics table. Findings rows use some; a hypothesis may name any.
METRICS = {
    "stage": STAGE_KINDS,
    "gate": ("reject_rate", "override_rate"),
    "role": ("fix_rounds",),
    "skip": ("skip_rate",),
    "run": ("fix_rounds", "wake_ups", "override_rate", "stop_rate", "spec_changed_rate"),
}
REVIEW_KIND = "review_category_recurs"
GUARDS = ("run:fix_rounds", "run:wake_ups", "run:override_rate")  # lower is better for all three
OPEN_STATES = ("proposed", "applied")
MOVES = {"proposed": ("applied", "withdrawn"), "applied": ("kept", "reverted")}
EDIT_MAX = 16 * 1024


def metric_point(rec: dict, key: str, name: str, stages: dict[str, dict]) -> int | None:
    """One run record's part in metric `key:name`: None when the record is not eligible, else
    0 or 1 for a rate and the record's count for a mean. Absent map keys count as 0. Stage-to-role
    and on_fail come from `stages`, the config garden was given."""
    kind, _, ident = key.partition("/")
    ran = rec.get("stages") or []
    status = rec.get("status", "completed")
    reached = rec.get("stage_reached", ran[-1] if ran else None)
    loops = rec.get("loops") or {}
    if kind == "stage":
        if ident not in ran:
            return None
        if name == "fail_rate":
            return int(loops.get(ident, 0) >= 1 or (status == "failed" and reached == ident))
        if name == "stop_rate":
            return int(status != "completed" and reached == ident)
        if name == "strike_rate":
            return int((rec.get("strikes") or {}).get(ident, 0) >= 1)
        if name == "wake_ups":
            return (rec.get("wake_ups") or {}).get(ident, 0)
    elif kind == "gate":
        gates = rec.get("gates") or {}
        if ident not in gates:
            return None
        if name == "reject_rate":
            return int("rejected" in gates[ident])
        if name == "override_rate":
            return int("overridden" in gates[ident])
    elif kind == "run" and not ident:
        if name == "fix_rounds":
            return rec.get("fix_rounds", 0)
        if name == "wake_ups":
            return sum((rec.get("wake_ups") or {}).values())
        if name == "override_rate":
            return int(bool(rec.get("overridden")) or any("overridden" in v for v in (rec.get("gates") or {}).values()))
        if name == "stop_rate":
            return int(status != "completed")
        if name == "spec_changed_rate":
            return int(bool(rec.get("spec_changed")))
    elif kind == "role":
        if not any(s in stages and resolve_role(stages, s) == ident for s in ran):
            return None
        if name == "fix_rounds":
            return sum(n for t, n in loops.items()
                       if t in stages and resolve_role(stages, stages[t].get("on_fail") or t) == ident)
    elif kind == "skip":
        skipped = rec.get("skipped") or []
        if ident not in ran and ident not in skipped:
            return None
        if name == "skip_rate":
            return int(ident in skipped)
    raise FactoryError(f"no metric {key}:{name}")  # pragma: no cover - rows only ask for known ones


def garden_specs(data: dict) -> list[tuple[str, str, str, str | None, str]]:
    """(key, finding kind, metric name, threshold key or None, minimum key) per row, in config order."""
    stages = stage_map(data)
    specs = [(f"stage/{s}", k, k, f"stage_{k}", "min_runs") for s in stages for k in STAGE_KINDS]
    roles: list[str] = []
    for sid in stages:
        role = resolve_role(stages, sid)
        if role != "human" and role not in roles:
            roles.append(role)
    specs += [(f"role/{r}", "fix_rounds", "fix_rounds", "role_fix_rounds", "min_runs") for r in roles]
    specs += [(f"gate/{g['id']}", "never_rejects", "reject_rate", None, "gate_never_rejects_min_asks") for g in gates_of(data)]
    skips: list[str] = []
    for rule in data.get("skip") or []:
        if "when" in rule and rule["stage"] not in skips:
            skips.append(rule["stage"])
    specs += [(f"skip/{s}", "never_fires", "skip_rate", None, "skip_never_fires_min_runs") for s in skips]
    return specs


def window_warnings(data: dict, policy: dict) -> list[str]:
    """One line per row minimum above `findings.window`: those rows never see enough runs to fire."""
    findings, kinds = policy["findings"], {}
    for _key, kind, _name, _threshold, min_key in garden_specs(data):
        if findings[min_key] > findings["window"] and kind not in kinds.setdefault(min_key, []):
            kinds[min_key].append(kind)
    out = []
    for min_key, names in kinds.items():
        listed = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
        out.append(f"findings.window {findings['window']} is below findings.{min_key} {findings[min_key]}: "
                   f"{listed} rows cannot leave \"not enough data\"")
    if policy["review_category"]["min_runs"] > findings["window"]:
        out.append(f"findings.window {findings['window']} is below review_category.min_runs "
                   f"{policy['review_category']['min_runs']}: {REVIEW_KIND} rows cannot leave \"not enough data\"")
    if policy["review_category"]["min_runs_with"] > findings["window"]:  # k never exceeds the window
        out.append(f"findings.window {findings['window']} is below review_category.min_runs_with "
                   f"{policy['review_category']['min_runs_with']}: {REVIEW_KIND} rows can never be a finding")
    return out


def row_stage(key: str, data: dict) -> str | None:
    """The stage whose improvement entries change this row: the stage itself, the stage a gate sits
    under, the stage a skip rule removes. Role rows belong to no one stage."""
    kind, _, ident = key.partition("/")
    if kind in ("stage", "skip"):
        return ident
    if kind == "gate":
        return next((g.get("stage") for g in gates_of(data) if g.get("id") == ident), None)
    return None


def garden_rows(records: list[dict], data: dict, policy: dict | None,
                deciders: dict[str, tuple[int | None, int]] | None = None) -> list[dict]:
    """`deciders` maps a stage to (the id of its open entry or None, the seq its records start after)."""
    stages = stage_map(data)
    findings = policy["findings"] if policy else None
    rows = []
    for key, kind, name, threshold_key, min_key in garden_specs(data):
        open_id, cut = (deciders or {}).get(row_stage(key, data), (None, 0))
        points = [p for p in (metric_point(r, key, name, stages) for r in records if r["seq"] > cut) if p is not None]
        if findings:
            points = points[-findings["window"]:]
        k, n = sum(points), len(points)
        value = k / n if n else None
        if not findings:
            threshold, state = None, "no policy"
        else:
            minimum = findings[min_key]
            threshold = findings[threshold_key] if threshold_key else minimum
            if open_id is not None:
                state = ""
            elif n < minimum:
                value, state = None, f"not enough data (n < {minimum})"
            elif threshold_key:
                state = "finding" if value >= threshold else "ok"
            else:
                state = "finding" if k == 0 else "ok"
        if open_id is not None:
            state = f"improvement #{open_id} open"  # an open entry's rows never fire
        rows.append({"key": key, "kind": kind, "k": k, "n": n, "value": value, "threshold": threshold, "state": state})
    return rows + review_rows(records, stages, policy)


def review_rows(records: list[dict], stages: dict[str, dict], policy: dict | None) -> list[dict]:
    """One review_category_recurs row per category in the window's runs that ran a reviewer.* stage.
    n is those runs, with or without review_findings; k is the runs that name the category, once per
    run whatever its passes and severities."""
    runs = [r for r in records
            if any(s in stages and resolve_role(stages, s).startswith("reviewer.") for s in r.get("stages") or [])]
    if policy:
        runs = runs[-policy["findings"]["window"]:]
    n, seen = len(runs), {}  # category -> (k, index of the worst severity)
    for r in runs:
        worst: dict[str, int] = {}
        for f in r.get("review_findings") or []:
            sev = REVIEW_SEVERITIES.index(f["severity"]) if f.get("severity") in REVIEW_SEVERITIES else 0
            worst[f.get("category")] = max(worst.get(f.get("category"), 0), sev)
        for cat, sev in worst.items():
            k, w = seen.get(cat, (0, 0))
            seen[cat] = (k + 1, max(w, sev))
    rule = policy["review_category"] if policy else None
    rows = []
    for cat in sorted(seen, key=str):
        k, w = seen[cat]
        value, threshold = k / n, rule["min_runs_with"] if rule else None
        if not rule:
            state = "no policy"
        elif n < rule["min_runs"]:
            value, state = None, f"not enough data (n < {rule['min_runs']})"
        else:
            state = "finding" if k >= threshold else "ok"
        rows.append({"key": f"review/{cat}", "kind": REVIEW_KIND, "k": k, "n": n, "value": value,
                     "threshold": threshold, "state": state, "worst": REVIEW_SEVERITIES[w]})
    return rows


# ---- improvements: entries, the baseline cut, verify


def improvements(events: list[dict]) -> dict[int, dict]:
    """Each `improvement` event by seq, with its state (its last mark's, else proposed), the seq of
    its applied mark (the effective seq) and of its kept or reverted mark."""
    out: dict[int, dict] = {}
    for e in events:
        if e.get("kind") == "improvement":
            out[e["seq"]] = {"entry": e, "state": "proposed", "applied": None, "closed": None}
        elif e.get("kind") == "improvement-mark" and e.get("target") in out:
            x = out[e["target"]]
            x["state"] = e.get("state")
            if e.get("state") == "applied":
                x["applied"] = e["seq"]
            elif e.get("state") in ("kept", "reverted"):
                x["closed"] = e["seq"]
    return out


def stage_decider(entries: dict[int, dict], project: str, stage: str, before: float = float("inf")) -> tuple[int | None, int]:
    """(open entry id or None, cut) from the most recent entry on this project and stage with a seq
    below `before`. A withdrawn entry changed nothing, so the one before it decides. The cut is the
    effective seq of a kept entry, the reverted mark's seq of a reverted one, else 0; an open entry
    keeps the cut of the entries before it, so its rows count what its baseline counts."""
    for seq in sorted(entries, reverse=True):
        x = entries[seq]
        e = x["entry"]
        if seq >= before or e.get("project") != project or e.get("stage") != stage:
            continue
        if x["state"] in OPEN_STATES:
            return seq, stage_decider(entries, project, stage, seq)[1]
        if x["state"] == "kept":
            return None, x["applied"] or 0
        if x["state"] == "reverted":
            return None, x["closed"] or 0
    return None, 0


def split_metric(text: str) -> tuple[str, str]:
    key, sep, name = text.rpartition(":")
    return (key, name) if sep else (text, "")


def metric_keys(data: dict) -> set[str]:
    """Every metric key the config has an id for: the garden row keys, and `run`."""
    return {spec[0] for spec in garden_specs(data)} | {"run"}


def check_metric(text: str, data: dict) -> tuple[str, str]:
    key, name = split_metric(text)
    kind = key.partition("/")[0]
    if name not in METRICS.get(kind, ()):
        known = ", ".join(f"{k}{'' if k == 'run' else '/<id>'}:{'|'.join(v)}" for k, v in METRICS.items())
        raise FactoryError(f"--metric {text}: not a metric ({known})")
    if key not in metric_keys(data):
        raise FactoryError(f"--metric {text}: {key} is not an id in factory.yml")
    return key, name


def margin_of(name: str, policy: dict) -> Fraction:
    return Fraction(str(policy["verify"]["margin"]["mean" if name in MEAN_METRICS else "rate"]))


def _stats(points: list[int], seqs: list[int]) -> dict:
    n = len(points)
    return {"k": sum(points), "n": n, "value": Fraction(sum(points)) / n if n else None,
            "seq": [seqs[0], seqs[-1]] if seqs else None}


def _num(v: Fraction | None) -> float | None:
    return None if v is None else float(v)


def _counts(c: dict[str, int]) -> str:
    return ", ".join(f"{m} x{n}" for m, n in sorted(c.items(), key=lambda kv: (-kv[1], kv[0])))


def baseline_records(events: list[dict], entries: dict[int, dict], entry: dict, data: dict, policy: dict,
                     before: int, upto: int) -> list[tuple[dict, int]]:
    """(record, point) for the last verify.baseline_max eligible records with cut < seq < upto, where
    the cut comes from the most recent entry on the stage below `before`."""
    key, name = split_metric(entry["hypothesis"]["metric"])
    stages = stage_map(data)
    _open, cut = stage_decider(entries, entry["project"], entry["stage"], before)
    runs = [r for r in effective_records(events) if "stages" in r and r.get("project") == entry["project"]]
    pts = [(r, p) for r in runs if cut < r["seq"] < upto for p in [metric_point(r, key, name, stages)] if p is not None]
    return pts[-policy["verify"]["baseline_max"]:]


def meets(value: Fraction | None, hyp: dict) -> bool:
    if value is None:
        return False
    target = Fraction(str(hyp["target"]))
    return value <= target if hyp["direction"] == "down" else value >= target


def evaluate(events: list[dict], iid: int, data: dict, policy: dict) -> dict:
    """What `verify ID` prints, as data. Pure: reads the events, writes nothing."""
    entries = improvements(events)
    x = entries[iid]
    e, hyp = x["entry"], x["entry"]["hypothesis"]
    key, name = split_metric(hyp["metric"])
    stages = stage_map(data)
    a = x["applied"]
    # Unapplied, `a` is the next seq, as propose takes it: marking it applied now would give this baseline.
    base = baseline_records(events, entries, e, data, policy, before=iid, upto=a or len(events) + 1)
    runs = [r for r in effective_records(events) if "stages" in r and r.get("project") == e["project"]]
    after, left_out = [], 0
    if a:
        end = x["closed"] or float("inf")
        for r in runs:
            if a < r["seq"] < end:
                p = metric_point(r, key, name, stages)
                if p is None:
                    continue
                if r.get("factory_sha256") == e["base_sha256"]:
                    left_out += 1
                else:
                    after.append((r, p))
    b_stats = _stats([p for _, p in base], [r["seq"] for r, _ in base])
    a_stats = _stats([p for _, p in after], [r["seq"] for r, _ in after])
    guards = []
    for g in GUARDS:
        if g == hyp["metric"]:
            continue
        gname = split_metric(g)[1]
        gb = _stats([metric_point(r, "run", gname, stages) for r, _ in base], [])
        ga = _stats([metric_point(r, "run", gname, stages) for r, _ in after], [])
        margin = margin_of(gname, policy)
        worse_by = ga["value"] - gb["value"] if gb["n"] and ga["n"] else None
        state = "-" if worse_by is None else ("worse" if worse_by > margin else "ok")
        guards.append({"metric": g, "baseline": gb, "after": ga, "worse_by": worse_by, "margin": margin, "state": state})

    vp = policy["verify"]
    missing = []
    if not a:
        moved = sum(1 for r in runs if r["seq"] > iid and r.get("factory_sha256") != e["base_sha256"])
        missing.append(f"not marked applied; {moved} records since #{iid} carry a different factory.yml hash")
    elif a_stats["n"] < hyp["min_runs"]:
        missing.append(f"after: {a_stats['n']}/{hyp['min_runs']} runs")
    if b_stats["n"] < vp["min_baseline_runs"]:
        missing.append(f"baseline: {b_stats['n']}/{vp['min_baseline_runs']} runs")
    margin = margin_of(name, policy)
    if missing:
        verdict, reason = "inconclusive", "; ".join(missing)
    else:
        B, A = b_stats["value"], a_stats["value"]
        against = A - B if hyp["direction"] == "down" else B - A
        better = A < B if hyp["direction"] == "down" else A > B
        worse = [g["metric"] for g in guards if g["state"] == "worse"]
        if against > margin:
            verdict, reason = "regressed", f"{hyp['metric']} moved the wrong way by {float(against):.2f} (margin {float(margin):.2f})"
        elif meets(A, hyp) and better and not worse:
            verdict, reason = "confirmed", "target met"
        elif not meets(A, hyp):
            verdict, reason = "not confirmed", "target missed"
        elif not better:
            verdict, reason = "not confirmed", "target met; no better than the baseline"
        else:
            verdict, reason = "not confirmed", f"target met; {', '.join(worse)} got worse"

    proposal = None
    if x["state"] == "applied" and verdict != "inconclusive":
        mark = "\n  factory garden mark {id} {state} --by NAME"
        if verdict == "regressed":
            edit = e["edit"] if e["edit"].endswith("\n") else e["edit"] + "\n"
            proposal = (f"revert the edit registered in #{iid}. The edit was:\n{edit}then run"
                        + mark.format(id=iid, state="reverted"))
        elif verdict == "not confirmed":
            proposal = f"drop the rule. Revert the edit registered in #{iid}, then run" + mark.format(id=iid, state="reverted")
        else:
            proposal = "keep the edit. Run" + mark.format(id=iid, state="kept")

    return {"id": iid, "entry": e, "state": x["state"], "applied": a, "hypothesis": hyp, "baseline": b_stats,
            "after": a_stats, "left_out": left_out, "guards": guards,
            "confounders": confounders(events, entries, iid, base, after, stages),
            "verdict": verdict, "reason": reason, "proposal": proposal}


def confounders(events: list[dict], entries: dict[int, dict], iid: int, base: list, after: list,
                stages: dict[str, dict]) -> list[str]:
    """What else changed across the two windows. Listed only; never changes the verdict."""
    e = entries[iid]["entry"]
    out: list[str] = []
    recs = [r for r, _ in base] + [r for r, _ in after]
    roles: list[str] = []  # the roles each record's stages resolve to, and the roles it names a model for
    for r in recs:
        used = [resolve_role(stages, s) for s in r.get("stages") or [] if s in stages]
        for role in [*used, *(r.get("models") or {})]:
            if role != "human" and role not in roles:
                roles.append(role)

    def models(window, role):
        c: dict[str, int] = {}
        for r, _ in window:
            used = {resolve_role(stages, s) for s in r.get("stages") or [] if s in stages}
            if role in used or role in (r.get("models") or {}):
                m = (r.get("models") or {}).get(role, "unknown")
                c[m] = c.get(m, 0) + 1
        return c

    for role in roles:
        bc, ac = models(base, role), models(after, role)
        if set(bc) | set(ac) == {"unknown"}:
            out.append(f"model unknown for role {role}")
        elif set(bc) != set(ac) or "unknown" in bc or "unknown" in ac:
            out.append(f"model: {role}  baseline {_counts(bc) or 'none'} | after {_counts(ac) or 'none'}")
    other_hash = sum(1 for r, _ in base if r.get("factory_sha256") != e["base_sha256"])
    if other_hash:
        out.append(f"factory.yml: {other_hash} baseline records ran a factory.yml other than the one #{iid} was proposed on")
    hashes = {r.get("factory_sha256") for r, _ in after}
    if len(hashes) > 1:
        out.append(f"factory.yml: {len(hashes)} hashes in the after window")
    if base and after:  # a stamp per window, a record without it as None
        names = list(dict.fromkeys(n for r in recs for n in r.get("stamps") or {}))
        for name in names:
            if ({(r.get("stamps") or {}).get(name) for r, _ in base}
                    != {(r.get("stamps") or {}).get(name) for r, _ in after}):
                out.append(f"stamp {name} differs")
    versions: dict[str, int] = {}
    for r in recs:
        v = r.get("factory_version", "unknown")
        versions[v] = versions.get(v, 0) + 1
    if len(versions) > 1:
        out.append(f"factory version: {_counts(versions)}")
    if recs:
        lo, hi = min(r["seq"] for r in recs), max(r["seq"] for r in recs)
        for ev in events:
            if not lo < ev["seq"] < hi:
                continue
            if ev.get("kind") == "step":
                who = f" ({ev['model']}/{ev['role']})" if ev.get("model") and ev.get("role") else ""
                out.append(f"ramp: step {ev.get('from')} -> {ev.get('to')}{who} at seq {ev['seq']}")
            elif (ev.get("kind") == "improvement-mark" and ev.get("target") != iid and ev.get("state") in ("applied", "reverted")
                  and entries.get(ev.get("target"), {}).get("entry", {}).get("project") == e["project"]):
                out.append(f"other entries: #{ev['target']} {ev['state']} at seq {ev['seq']}")
    return out


def unknown_ids(records: list[dict], data: dict) -> dict[str, int]:
    """Stage, gate and role ids that records carry and the config lacks, with how many records carry each."""
    stages = stage_map(data)
    gates = {g.get("id") for g in gates_of(data)}
    roles = set(load_roles()) | {r.get("id") for r in data.get("roles_extra") or [] if isinstance(r, dict)}
    counts: dict[str, int] = {}
    for rec in records:
        ids = {f"stage/{s}" for s in [*(rec.get("stages") or []), *(rec.get("skipped") or []),
                                      *(k for m in COUNT_MAPS for k in rec.get(m) or {})] if s not in stages}
        ids |= {f"gate/{g}" for g in rec.get("gates") or {} if g not in gates}
        ids |= {f"role/{r}" for r in rec.get("models") or {} if r not in roles}
        for i in ids:
            counts[i] = counts.get(i, 0) + 1
    return dict(sorted(counts.items()))



def _filter_runs_by_model(runs: list[dict], model: str, role: str | None = None) -> list[dict]:
    """Keep run records where `model` participated (in `role` when given, else in any role)."""
    out = []
    for r in runs:
        models = r.get("models") or {}
        if role is not None:
            if models.get(role) == model:
                out.append(r)
        elif model in models.values():
            out.append(r)
    return out


def _model_metric(mruns: list[dict], key: str, name: str, stages: dict[str, dict]) -> dict:
    pts = [p for p in (metric_point(r, key, name, stages) for r in mruns) if p is not None]
    n = len(pts)
    k = sum(pts)
    return {"k": k, "n": n, "value": (k / n) if n else None}


def cmd_garden_models(args) -> int:
    """Slice and compare live-run metrics by model (optionally scoped to a role). Read-only."""
    if args.html:
        raise FactoryError("--html cannot be combined with garden models")
    policy = read_policy(args.policy, GARDEN_POLICY_SCHEMA, "garden policy") if args.policy else None
    _path, digest, data = record_config(args.config, run=True, who="garden models")
    project = data["project"]
    stages = stage_map(data)
    role = args.models_role or args.role
    if role is not None:
        known_roles = (set(load_roles()) | {r.get("id") for r in data.get("roles_extra") or [] if isinstance(r, dict)}) - {"human"}
        if role not in known_roles:
            raise FactoryError(f"--role {role}: not a role a model can fill (human is not one)")
    selected_models = list(dict.fromkeys([*(args.models_list or []), *([args.model] if args.model else [])]))
    ramp = Ramp(Path(args.state_dir) if args.state_dir else default_state_dir())
    if not ramp.log_path.exists():
        if args.json:
            sys.stdout.write(json.dumps({"project": project, "factory_sha256": digest, "role": role,
                                         "models": [], "delta": None}) + "\n")
        else:
            sys.stdout.write("no records\n")
        return OK
    events = ramp.events()
    warn(ramp.read_warnings)
    every = effective_records(events)
    runs = [r for r in every if "stages" in r and r.get("project") == project]
    if selected_models:
        model_names = selected_models
    else:
        seen: set[str] = set()
        for r in runs:
            mm = r.get("models") or {}
            if role is not None:
                if role in mm:
                    seen.add(mm[role])
            else:
                seen.update(mm.values())
        model_names = sorted(seen)
    if not model_names:
        if args.json:
            sys.stdout.write(json.dumps({"project": project, "factory_sha256": digest, "role": role,
                                         "models": [], "delta": None}) + "\n")
        else:
            scope = f" for role {role}" if role else ""
            sys.stdout.write(f"no model-attributed run records for {project}{scope}\n")
        return OK
    role_in_config = role is not None and any(resolve_role(stages, s) == role for s in stages)
    fix_key = f"role/{role}" if role_in_config else "run"
    summaries = []
    any_finding = False
    for m in model_names:
        mruns = _filter_runs_by_model(runs, m, role)
        rows = garden_rows(mruns, data, policy) if mruns else []
        n_findings = sum(1 for row in rows if row["state"] == "finding")
        if n_findings > 0:
            any_finding = True
        summaries.append({
            "model": m,
            "runs": len(mruns),
            "stop_rate": _model_metric(mruns, "run", "stop_rate", stages),
            "fix_rounds": _model_metric(mruns, fix_key, "fix_rounds", stages),
            "override_rate": _model_metric(mruns, "run", "override_rate", stages),
            "wake_ups": _model_metric(mruns, "run", "wake_ups", stages),
            "findings": n_findings,
            "rows": rows,
        })
    delta = None
    if len(selected_models) == 2:
        a, b = summaries[0], summaries[1]
        delta = {"incumbent": a["model"], "candidate": b["model"]}
        for metric in ("stop_rate", "fix_rounds", "override_rate", "wake_ups"):
            av, bv = a[metric]["value"], b[metric]["value"]
            delta[metric] = round(bv - av, 4) if (av is not None and bv is not None) else None
    code = FINDINGS if (policy and any_finding) else OK
    if args.json:
        sys.stdout.write(json.dumps({
            "project": project, "factory_sha256": digest, "role": role,
            "models": summaries, "delta": delta,
        }) + "\n")
        return code
    scope = f"  role {role}" if role else ""
    lines = [f"garden models: {project}{scope}  factory.yml {digest[:12]}"]
    table = [("model", "runs", "stop_rate", "fix_rounds", "override_rate", "wake_ups", "findings")]
    for s in summaries:
        def _fmt(mstat):
            return "-" if mstat["value"] is None else f"{mstat['value']:.2f} ({mstat['k']}/{mstat['n']})"
        table.append((
            s["model"], str(s["runs"]), _fmt(s["stop_rate"]), _fmt(s["fix_rounds"]),
            _fmt(s["override_rate"]), _fmt(s["wake_ups"]),
            str(s["findings"]) if policy else "-",
        ))
    widths = [max(len(row[i]) for row in table) for i in range(6)]
    lines += ["  ".join([*(c.ljust(w) for c, w in zip(row, widths)), row[6]]) for row in table]
    if delta is not None:
        parts = []
        for metric in ("stop_rate", "fix_rounds", "override_rate", "wake_ups"):
            val = delta[metric]
            parts.append(f"{metric} {'-' if val is None else f'{val:+.2f}'}")
        lines.append(f"delta ({delta['candidate']} - {delta['incumbent']}): " + ", ".join(parts))
    if not policy:
        lines.append("no --policy: counts only, no thresholds applied")
    sys.stdout.write("\n".join(lines) + "\n")
    return code


def cmd_garden(args) -> int:
    """The table is read-only: no lock, no state dir created, nothing written. propose and mark append
    to the ramp log under its lock; verify reads like the table does."""
    if args.garden_cmd == "models":
        return cmd_garden_models(args)
    if args.garden_cmd in ("propose", "mark", "verify"):
        if args.html:
            raise FactoryError(f"--html cannot be combined with garden {args.garden_cmd}")
        if args.model or args.role:
            raise FactoryError(f"--model/--role cannot be combined with garden {args.garden_cmd}")
        if args.garden_cmd == "propose":
            return cmd_garden_propose(args)
        if args.garden_cmd == "mark":
            return cmd_garden_mark(args)
        return cmd_garden_verify(args)
    if args.role and not args.model:
        raise FactoryError("--role requires --model (or use `factory garden models --role ROLE`)")
    if args.html and args.json:
        raise FactoryError("--html and --json cannot be combined")
    policy = read_policy(args.policy, GARDEN_POLICY_SCHEMA, "garden policy") if args.policy else None
    _path, digest, data = record_config(args.config, run=True, who="garden")
    if policy:
        warn(window_warnings(data, policy))
    project = data["project"]
    filter_obj = {"model": args.model, "role": args.role} if args.model else None
    ramp = Ramp(Path(args.state_dir) if args.state_dir else default_state_dir())
    if not ramp.log_path.exists():
        if args.html:
            payload = _garden_html_payload(project, digest, data, [], [], policy, [])
            _write_garden_html(args.html, payload)
            if args.html != "-":
                sys.stdout.write(f"garden: wrote {args.html} (0 runs, 0 findings)\n")
        elif args.json:
            out = {"project": project, "records": {"run": 0, "task": 0, "other": 0},
                   "factory_sha256": digest, "rows": [], "open": [], "unknown_ids": {}}
            if filter_obj:
                out["filter"] = filter_obj
            sys.stdout.write(json.dumps(out) + "\n")
        else:
            sys.stdout.write("no records\n")
        return OK
    events = ramp.events()
    warn(ramp.read_warnings)
    every = effective_records(events)
    all_runs = [r for r in every if "stages" in r and r.get("project") == project]
    runs = _filter_runs_by_model(all_runs, args.model, args.role) if args.model else all_runs
    entries = improvements(events)
    open_ids = sorted(seq for seq, x in entries.items()
                      if x["entry"]["project"] == project and x["state"] in OPEN_STATES)
    task = sum(1 for r in every if "stages" not in r)
    other = len(every) - len(all_runs) - task
    if not runs:
        if args.html:
            payload = _garden_html_payload(project, digest, data, [], [], policy, open_ids)
            _write_garden_html(args.html, payload)
            if args.html != "-":
                sys.stdout.write(f"garden: wrote {args.html} (0 runs, 0 findings)\n")
        elif args.json:
            out = {"project": project, "records": {"run": 0, "task": task, "other": other},
                   "factory_sha256": digest, "rows": [], "open": open_ids, "unknown_ids": {}}
            if filter_obj:
                out["filter"] = filter_obj
            sys.stdout.write(json.dumps(out) + "\n")
        elif args.model:
            scope = f" (role {args.role})" if args.role else ""
            sys.stdout.write(f"no run records for {project} matching model {args.model}{scope}\n")
        else:
            sys.stdout.write(f"no run records for {project} ({task} task, {other} other projects)\n")
        return OK
    deciders = {s: stage_decider(entries, project, s) for s in stage_map(data)}
    rows = garden_rows(runs, data, policy, deciders)
    unknown = unknown_ids(runs, data)
    code = FINDINGS if any(r["state"] == "finding" for r in rows) else OK
    if args.html:
        payload = _garden_html_payload(project, digest, data, runs, rows, policy, open_ids)
        _write_garden_html(args.html, payload)
        if args.html != "-":
            sys.stdout.write(f"garden: wrote {args.html} ({len(runs)} runs, {len(payload['findings'])} findings)\n")
        return code
    if args.json:
        out = {"project": project, "records": {"run": len(runs), "task": task, "other": other},
               "factory_sha256": digest, "rows": rows, "open": open_ids, "unknown_ids": unknown}
        if filter_obj:
            out["filter"] = filter_obj
        sys.stdout.write(json.dumps(out) + "\n")
        return code
    table = [("key", "kind", "k/n", "value", "threshold", "state")]
    for r in rows:
        value = "-" if r["value"] is None else f"{r['value']:.2f}"
        state = f"{r['state']}; worst {r['worst']}" if r["kind"] == REVIEW_KIND else r["state"]
        table.append((r["key"], r["kind"], f"{r['k']}/{r['n']}", value, _threshold_text(r), state))
    widths = [max(len(line[i]) for line in table) for i in range(5)]
    model_tag = ""
    if args.model:
        model_tag = f"  model: {args.model}" + (f" (role {args.role})" if args.role else "")
    lines = [f"garden: {project}  {len(every)} records ({len(runs)} run, {task} task; {other} other projects)  "
             f"factory.yml {digest[:12]}{model_tag}"]
    lines += ["  ".join([*(c.ljust(w) for c, w in zip(line, widths)), line[5]]) for line in table]
    if policy:
        lines.append(f"findings: {sum(r['state'] == 'finding' for r in rows)}   "
                     f"not enough data: {sum(r['state'].startswith('not enough data') for r in rows)}   open improvements: {len(open_ids)}")
    else:
        lines.append("no --policy: counts only, no thresholds applied")
    if unknown:
        lines.append("ids in records but not in factory.yml: " + ", ".join(f"{i} ({n})" for i, n in unknown.items()))
    sys.stdout.write("\n".join(lines) + "\n")
    return code


def read_edit(path: str) -> str:
    p = Path(path)
    if not p.is_file():
        raise FactoryError(f"--edit-file {path}: not a regular file")
    size = p.stat().st_size
    if size == 0:
        raise FactoryError(f"--edit-file {path}: empty; propose stores the edit, so it needs one")
    if size > EDIT_MAX:
        raise FactoryError(f"--edit-file {path}: {size} bytes; the limit is {EDIT_MAX}")
    try:
        return p.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise FactoryError(f"--edit-file {path}: cannot read it as UTF-8 text: {exc}") from exc


def need_policy(args, what: str) -> dict:
    if not args.policy:
        raise FactoryError(f"garden {what} needs --policy (a garden policy file, before the subcommand)")
    return read_policy(args.policy, GARDEN_POLICY_SCHEMA, "garden policy")


def find_entry(events: list[dict], iid: int, project: str) -> dict:
    entries = improvements(events)
    if iid not in entries:
        raise FactoryError(f"#{iid} is not an improvement entry")
    if entries[iid]["entry"]["project"] != project:
        raise FactoryError(f"#{iid} belongs to project {entries[iid]['entry']['project']}, not {project} (--config)")
    return entries[iid]


def _window_text(stats: dict) -> str:
    seq = f"seq {stats['seq'][0]}..{stats['seq'][1]}" if stats["seq"] else "seq -"
    value = "-" if stats["value"] is None else f"{float(stats['value']):.2f}"
    return f"{seq}  {stats['k']}/{stats['n']}  {value}"


def _window_json(stats: dict) -> dict:
    return {"k": stats["k"], "n": stats["n"], "value": _num(stats["value"]), "seq": stats["seq"]}


def _hypothesis_text(hyp: dict) -> str:
    op = "<=" if hyp["direction"] == "down" else ">="
    return f"{hyp['metric']} {hyp['direction']} to {op} {float(hyp['target']):.2f}, min_runs {hyp['min_runs']}"


def cmd_garden_propose(args) -> int:
    policy = need_policy(args, "propose")
    _path, digest, data = record_config(args.config, run=True, who="garden propose")
    project, stages = data["project"], stage_map(data)
    if args.stage not in stages:
        raise FactoryError(f"--stage {args.stage}: not a stage in factory.yml")
    fkey, fkind = split_metric(args.finding)
    if (fkey, fkind) not in {(spec[0], spec[1]) for spec in garden_specs(data)}:
        raise FactoryError(f"--finding {args.finding}: not a garden row (KEY:KIND as `factory garden` prints it)")
    _key, name = check_metric(args.metric, data)
    if name in MEAN_METRICS:
        if args.target < 0:
            raise FactoryError(f"--target {args.target}: a mean target must be 0 or more")
    elif not 0 <= args.target <= 1:
        raise FactoryError(f"--target {args.target}: a rate target must be between 0 and 1")
    edit = read_edit(args.edit_file)
    hyp = {"metric": args.metric, "direction": args.direction, "target": args.target, "min_runs": args.min_runs}
    floor = policy["verify"]["min_runs_floor"]
    with Ramp(Path(args.state_dir) if args.state_dir else default_state_dir()) as ramp:
        events = ramp.events()
        warn(ramp.read_warnings)
        entries = improvements(events)
        for seq, x in entries.items():
            e = x["entry"]
            if e["project"] == project and e["stage"] == args.stage and x["state"] in OPEN_STATES:
                raise FactoryError(f"#{seq} is still {x['state']} on {project} stage {args.stage}; "
                                   "mark it kept, reverted or withdrawn first (one open entry per stage)", FINDINGS)
        if args.min_runs < floor:
            raise FactoryError(f"--min-runs {args.min_runs} is under verify.min_runs_floor {floor}", FINDINGS)
        nxt = len(events) + 1
        draft = {"project": project, "stage": args.stage, "hypothesis": hyp}
        base = baseline_records(events, entries, draft, data, policy, before=nxt, upto=nxt)
        stats = _stats([p for _, p in base], [r["seq"] for r, _ in base])
        if meets(stats["value"], hyp):
            raise FactoryError(f"the baseline {_window_text(stats)} already meets {_hypothesis_text(hyp)}; "
                               "there is nothing for the edit to show", FINDINGS)
        event = {"kind": "improvement", "project": project, "stage": args.stage, "finding": args.finding,
                 "edit": edit, "hypothesis": hyp, "base_sha256": digest}
        version = plugin_version()
        if version:
            event["factory_version"] = version
        event["by"] = args.by
        if args.note:
            event["note"] = args.note
        event = ramp.append(event)
    iid = event["seq"]
    warnings = []
    if stats["n"] < policy["verify"]["min_baseline_runs"]:
        warnings.append(f"the baseline has {stats['n']} runs, under verify.min_baseline_runs "
                        f"{policy['verify']['min_baseline_runs']}: verify reads inconclusive until it has more")
    if args.json:
        sys.stdout.write(json.dumps({"id": iid, "event": event, "baseline": _window_json(stats), "warnings": warnings}) + "\n")
        return OK
    lines = [f"improvement #{iid}  {project}  stage {args.stage}  proposed by {args.by}",
             f"finding: {args.finding}",
             f"hypothesis: {_hypothesis_text(hyp)}",
             f"baseline: {_window_text(stats)}",
             *(f"warning: {w}" for w in warnings),
             "edit:"]
    sys.stdout.write("\n".join(lines) + "\n" + edit + ("" if edit.endswith("\n") else "\n")
                     + "nothing was changed. To apply: make the edit above in factory.yml, then run\n"
                     + f"  factory garden mark {iid} applied --by NAME\n")
    return OK


def cmd_garden_mark(args) -> int:
    policy = need_policy(args, f"mark {args.state}") if args.state in ("kept", "reverted") else None
    _path, digest, data = record_config(args.config, run=True, who="garden mark")
    ramp = Ramp(Path(args.state_dir) if args.state_dir else default_state_dir())
    if not ramp.log_path.exists():  # no entry to mark; refuse before the lock creates the state dir
        raise FactoryError(f"#{args.id} is not an improvement entry (no ramp log in {ramp.dir})")
    with ramp:
        events = ramp.events()
        warn(ramp.read_warnings)
        x = find_entry(events, args.id, data["project"])
        if args.state not in MOVES.get(x["state"], ()):
            raise FactoryError(f"#{args.id} is {x['state']}; it cannot move to {args.state}", FINDINGS)
        event = {"kind": "improvement-mark", "target": args.id, "state": args.state}
        if args.state == "applied":
            if digest == x["entry"]["base_sha256"]:
                raise FactoryError(f"factory.yml still has the hash #{args.id} was proposed on (base_sha256 "
                                   f"{digest[:12]}); make the edit first", FINDINGS)
            event["applied_sha256"] = digest
        elif policy:
            result = evaluate(events, args.id, data, policy)
            event["verdict"] = {"verdict": result["verdict"],
                                "baseline": {"k": result["baseline"]["k"], "n": result["baseline"]["n"]},
                                "after": {"k": result["after"]["k"], "n": result["after"]["n"]}}
        event["by"] = args.by
        if args.note:
            event["note"] = args.note
        event = ramp.append(event)
    if args.json:
        sys.stdout.write(json.dumps(event) + "\n")
        return OK
    line = f"#{args.id} {args.state} by {args.by} (seq {event['seq']})"
    if "verdict" in event:
        line += f"; verify read {event['verdict']['verdict']}"
    if args.state == "applied":
        line += f"\n  factory garden verify {args.id} once {x['entry']['hypothesis']['min_runs']} runs are recorded"
    sys.stdout.write(line + "\n")
    return OK


def cmd_garden_verify(args) -> int:
    """Read-only, like `garden`: no lock, nothing written."""
    policy = need_policy(args, "verify")
    _path, _digest, data = record_config(args.config, run=True, who="garden verify")
    ramp = Ramp(Path(args.state_dir) if args.state_dir else default_state_dir())
    events = ramp.events()
    warn(ramp.read_warnings)
    x = find_entry(events, args.id, data["project"])
    r = evaluate(events, args.id, data, policy)
    code = OK if r["verdict"] in ("confirmed", "inconclusive") else FINDINGS
    if args.json:
        sys.stdout.write(json.dumps({
            "id": r["id"], "state": r["state"], "hypothesis": r["hypothesis"],
            "baseline": _window_json(r["baseline"]), "after": _window_json(r["after"]), "left_out": r["left_out"],
            "guards": [{"metric": g["metric"], "baseline": _window_json(g["baseline"]), "after": _window_json(g["after"]),
                        "worse_by": _num(g["worse_by"]), "margin": float(g["margin"]), "state": g["state"]}
                       for g in r["guards"]],
            "confounders": r["confounders"], "verdict": r["verdict"], "reason": r["reason"],
            "proposal": r["proposal"]}) + "\n")
        return code
    e = x["entry"]
    state = r["state"]
    if r["applied"]:
        state = f"applied at seq {r['applied']}" if state == "applied" else f"{state}, applied at seq {r['applied']}"
    lines = [f"improvement #{args.id}  {e['project']}  stage {e['stage']}  {state}  by {e['by']}",
             f"hypothesis: {_hypothesis_text(r['hypothesis'])}",
             f"baseline: {_window_text(r['baseline'])}",
             f"after:    {_window_text(r['after'])}"
             + (f"  ({r['left_out']} records after seq {r['applied']} ran the old factory.yml: left out)" if r["left_out"] else "")]
    if r["guards"]:
        lines.append("other metrics:")
        width = max(len(g["metric"]) for g in r["guards"])
        for g in r["guards"]:
            gb, ga = g["baseline"], g["after"]
            b = f"{gb['k']}/{gb['n']}  " + ("-" if gb["value"] is None else f"{float(gb['value']):.2f}")
            a = f"{ga['k']}/{ga['n']}  " + ("-" if ga["value"] is None else f"{float(ga['value']):.2f}")
            verdict = (f"worse by {float(g['worse_by']):.2f} (margin {float(g['margin']):.2f})" if g["state"] == "worse"
                       else g["state"])
            lines.append(f"  {g['metric'].ljust(width)}  {b}  ->  {a}  {verdict}")
    lines.append("confounders:" + ("" if r["confounders"] else " none"))
    lines += [f"  {c}" for c in r["confounders"]]
    lines.append(f"verdict: {r['verdict']} ({r['reason']})")
    if r["proposal"]:
        lines.append(f"proposal: {r['proposal']}")
    elif r["verdict"] != "inconclusive":
        lines.append(f"entry is {r['state']}; no proposal")
    lines.append("nothing was changed.")
    sys.stdout.write("\n".join(lines) + "\n")
    return code


