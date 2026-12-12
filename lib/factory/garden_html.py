"""Self-contained HTML Run Matrix & Replay report builder for `factory garden --html`."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from .common import FactoryError

REVIEW_KIND = "review_category_recurs"
_TEMPLATE_PATH = Path(__file__).resolve().parent / "garden_report.html"

def _threshold_text(row: dict) -> str:
    if row["threshold"] is None:
        return "-"
    if row["kind"] == "never_rejects":
        return f"{row['threshold']} asks"
    if row["kind"] == "never_fires":
        return f"{row['threshold']} runs"
    if row["kind"] == REVIEW_KIND:
        return f">= {row['threshold']} runs"
    t = row["threshold"]
    return f">= {t:.2f}" if round(t, 2) == t else f">= {t:g}"


def _stage_visual(stage: dict) -> dict:
    sid = stage["id"].lower()
    role = stage.get("role")
    if isinstance(role, dict):
        role = role.get("inherit") or ""
    role_s = str(role or "")
    uses = stage.get("uses") or []
    skill = uses[0] if uses else (stage.get("owner") or role_s or sid)
    skill = re.sub(r"`|\*\*|\[([^\]]+)\]\([^)]+\)", r"\1", str(skill)).strip()
    if len(skill) > 14:
        skill = skill[:13] + "…"

    presets = [
        (("start", "route", "triage"), ("compass", "rgba(22,163,74,0.12)", "#15803d", "classify ask · pick stages", ["h-roster"], ["h-log"])),
        (("research", "explore"), ("search", "rgba(2,132,199,0.12)", "#0369a1", "inspect codebase", ["h-roster"], ["h-log"])),
        (("spec", "plan"), ("file", "rgba(109,40,217,0.12)", "#6d28d9", "draft frozen spec", ["h-roster"], ["h-log"])),
        (("adopt",), ("branch", "rgba(109,40,217,0.12)", "#6d28d9", "extract spec from PR", ["h-prs"], ["h-log"])),
        (("contract", "proto"), ("swap", "rgba(180,83,9,0.12)", "#b45309", "sync contract changes", ["h-roster"], ["h-prs"])),
        (("implement", "build", "code"), ("code", "rgba(29,78,216,0.12)", "#1d4ed8", "write implementation", ["h-roster", "h-log"], ["h-log"])),
        (("verify", "test", "check"), ("check", "rgba(22,163,74,0.12)", "#15803d", "run verification checks", ["h-log"], ["h-log"])),
        (("parity",), ("layers", "rgba(67,56,202,0.12)", "#4338ca", "verify cross-platform parity", ["h-roster", "h-rev"], ["h-rev"])),
        (("hotspot", "security", "redteam"), ("shield", "rgba(185,28,28,0.12)", "#b91c1c", "red-team hotspot diff", ["h-roster"], ["h-rev"])),
        (("review",), ("eye", "rgba(190,24,93,0.12)", "#be185d", "review diff against spec", ["h-roster", "h-log"], ["h-rev"])),
        (("open-pr", "pr"), ("pr", "rgba(2,132,199,0.12)", "#0369a1", "push branch · open PR", ["h-rev", "h-log"], ["h-prs"])),
        (("land", "merge", "release", "finalize"), ("merge", "rgba(22,163,74,0.12)", "#15803d", "checks & merge to base", ["h-prs"], ["h-prs", "h-log"])),
    ]
    icon, tint, fg, live, reads, writes = ("circle", "rgba(114,110,101,0.12)", "#57534e", f"run {sid}", ["h-log"], ["h-log"])
    for keys, val in presets:
        if any(k in sid for k in keys):
            icon, tint, fg, live, reads, writes = val
            break
    short = sid.replace("hotspot-check", "hotsp").replace("implement", "impl").replace("open-pr", "pr").replace("finalize-spec", "final")
    if len(short) > 6:
        short = short[:6]
    return {
        "id": stage["id"],
        "label": stage.get("name") or stage["id"],
        "short": short,
        "skill": skill,
        "role": role_s,
        "icon": icon,
        "tint": tint,
        "fg": fg,
        "live": live,
        "reads": reads,
        "writes": writes,
        "pre_pr": bool(stage.get("pre_pr")),
        "gates": [g["id"] for g in (stage.get("gates") or []) if isinstance(g, dict) and g.get("id")],
    }


def _model_lab(name: str) -> str:
    low = (name or "").lower()
    if "claude" in low or "sonnet" in low or "opus" in low or "haiku" in low or "fable" in low:
        return "claude"
    if "gemini" in low:
        return "gemini"
    if "gpt" in low or "codex" in low or low.startswith(("o1", "o3", "o4")):
        return "openai"
    return "other"


def _garden_html_payload(project: str, digest: str, data: dict, runs: list[dict], rows: list[dict],
                         policy: dict | None, open_ids: list[int]) -> dict:
    stages_list = data.get("stages") or []
    stage_meta = {s["id"]: _stage_visual(s) for s in stages_list}
    # Matrix columns: pick up to 9 most relevant stages in declared order (prefer stages seen in runs or pre_pr/core)
    seen_stages = {s for r in runs for s in (r.get("stages") or [])}
    all_stage_ids = [s["id"] for s in stages_list]
    if len(all_stage_ids) <= 9:
        matrix_cols = all_stage_ids
    else:
        preferred = [sid for sid in all_stage_ids if sid in seen_stages or stage_meta[sid]["pre_pr"]]
        matrix_cols = (preferred or all_stage_ids)[:9]

    gate_to_stage: dict[str, str] = {}
    for s in stages_list:
        for g in s.get("gates") or []:
            if isinstance(g, dict) and g.get("id"):
                gate_to_stage[g["id"]] = s["id"]

    start_ids = {s["id"] for s in stages_list if s["id"] in ("start", "adopt")}
    has_review_stage = "review" in stage_meta
    has_open_pr = "open-pr" in stage_meta

    sev_rank = {"none": 0, "nit": 1, "minor": 2, "major": 3, "blocker": 4}
    serialized_runs = []
    for r in reversed(runs):
        rf = r.get("review_findings") or []
        total_findings = sum(f.get("count", 0) for f in rf) or r.get("findings", 0)
        worst = r.get("worst", "none")
        for f in rf:
            if sev_rank.get(f.get("severity", "none"), 0) > sev_rank.get(worst, 0):
                worst = f["severity"]
        r_stages = list(r.get("stages") or [])
        r_skipped = list(r.get("skipped") or [])
        models = dict(r.get("models") or {})
        builder = models.get("implementer.first") or models.get("implementer.port") or models.get("orchestrator") or ""
        reviewer = models.get("reviewer.routine") or ""
        b_lab = _model_lab(builder)
        r_lab = _model_lab(reviewer) if reviewer else ""
        note = r.get("note") or ""
        prs = list(dict.fromkeys(re.findall(r"#\d+", note)))
        bypassed_start = bool(start_ids) and not any(s in r_stages for s in start_ids)
        bypassed_review = (has_review_stage and has_open_pr and "open-pr" in r_stages
                           and "review" not in r_stages and "review" not in r_skipped)
        ts = str(r.get("ts") or "")
        serialized_runs.append({
            "seq": r["seq"],
            "ts": ts[:16].replace("T", " "),
            "day": ts[5:10] if len(ts) >= 10 else "",
            "task": r["task"],
            "clean_task": re.sub(r"^\d{4}-\d{2}-\d{2}-", "", str(r["task"])),
            "status": r.get("status", "completed"),
            "fix_rounds": r.get("fix_rounds", 0),
            "stages": r_stages,
            "stage_reached": r.get("stage_reached", ""),
            "skipped": r_skipped,
            "gates": dict(r.get("gates") or {}),
            "loops": dict(r.get("loops") or {}),
            "strikes": dict(r.get("strikes") or {}),
            "wake_ups": dict(r.get("wake_ups") or {}),
            "models": models,
            "builder_lab": b_lab,
            "reviewer_lab": r_lab,
            "cross_lab": bool(r_lab and b_lab != "other" and r_lab != b_lab),
            "review_findings": rf,
            "categories": sorted({f["category"] for f in rf}),
            "total_findings": total_findings,
            "worst": worst,
            "bypassed_start": bypassed_start,
            "bypassed_review": bypassed_review,
            "note": note,
            "prs": prs,
        })

    finding_rows = []
    for row in rows:
        if row["state"] == "finding":
            finding_rows.append({
                "key": row["key"],
                "kind": row["kind"],
                "k": row["k"],
                "n": row["n"],
                "value": row["value"],
                "threshold": _threshold_text(row),
                "worst": row.get("worst"),
            })

    return {
        "project": project,
        "factory_sha": digest[:12],
        "has_policy": policy is not None,
        "window": (policy or {}).get("findings", {}).get("window", 30),
        "total_runs": len(serialized_runs),
        "completed": sum(1 for r in serialized_runs if r["status"] == "completed"),
        "aborted": sum(1 for r in serialized_runs if r["status"] != "completed"),
        "open_improvements": len(open_ids),
        "bypass_count": sum(1 for r in serialized_runs if r["bypassed_start"] or r["bypassed_review"]),
        "findings": finding_rows,
        "matrix_cols": matrix_cols,
        "stage_meta": stage_meta,
        "gate_to_stage": gate_to_stage,
        "runs": serialized_runs,
    }




def _write_garden_html(dest: str, payload: dict) -> None:
    template = _TEMPLATE_PATH.read_text(encoding="utf-8")
    safe_json = json.dumps(payload).replace("</", "<\\/")
    html = template.replace("__DATA_JSON__", safe_json)
    if dest == "-":
        sys.stdout.write(html)
        return
    p = Path(dest)
    try:
        if p.exists() and p.is_dir():
            raise FactoryError(f"--html {dest}: is a directory")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(html, encoding="utf-8")
    except OSError as exc:
        raise FactoryError(f"--html {dest}: cannot write file: {exc}") from exc
