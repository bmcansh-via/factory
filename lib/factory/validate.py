"""Schema and semantic validation for factory.yml."""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

from .common import (
    Doc,
    Draft202012Validator,
    FINDINGS,
    FactoryError,
    OK,
    load_config,
    load_roles,
    load_schema,
    read_text_file,
    schema_version,
    slug,
)
from .globs import glob_dead_checks, glob_homes

# --------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------


class Report:
    def __init__(self):
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.notes: list[str] = []  # printed, never counted

    def note(self, msg: str):
        self.notes.append(msg)

    def error(self, where: str, msg: str):
        self.errors.append(f"{where}: {msg}")

    def warn(self, where: str, msg: str):
        self.warnings.append(f"{where}: {msg}")


def _exists(path: Path) -> bool:
    """Path.exists that answers False where Python 3.10 raises (a name too long)."""
    try:
        return path.exists()
    except OSError:
        return False


def json_path(parts) -> str:
    out = "$"
    for p in parts:
        out += f"[{p}]" if isinstance(p, int) else f".{p}"
    return out


def schema_errors(data: dict, schema: dict, report: Report) -> None:
    validator = Draft202012Validator(schema)
    for err in sorted(validator.iter_errors(data), key=lambda e: list(map(str, e.absolute_path))):
        report.error(json_path(err.absolute_path), f"[schema] {err.message}")


def _dupes(items):
    seen, dup = set(), []
    for item in items:
        if item in seen and item not in dup:
            dup.append(item)
        seen.add(item)
    return dup


def gates_of(data: dict) -> list[dict]:
    """Every gate as one flat list. Each copy carries its stage id, its approver
    (default human) and `path`, the place findings name. Version 1 reads the
    top-level list; version 2 reads stages[].gates in stage order, then list order."""
    out: list[dict] = []
    if data.get("version") == 1:
        for i, g in enumerate(data.get("gates") or []):
            if isinstance(g, dict):
                out.append({**g, "approver": g.get("approver", "human"), "path": f"gates[{i}]"})
        return out
    for i, s in enumerate(data.get("stages") or []):
        if not isinstance(s, dict):
            continue
        for j, g in enumerate(s.get("gates") or []):
            if isinstance(g, dict):
                out.append({
                    **g, "stage": s.get("id"), "approver": g.get("approver", "human"),
                    "path": f"stages[{i}].gates[{j}]",
                })
    return out


def runs_before(data: dict, sid: str) -> set[str]:
    """Stages that run before `sid` through needs, or through next read backwards."""
    preds: dict[str, set[str]] = {}
    for s in data.get("stages") or []:
        if not isinstance(s, dict) or "id" not in s:
            continue
        preds.setdefault(s["id"], set()).update(s.get("needs") or [])
        for n in s.get("next") or []:
            preds.setdefault(n, set()).add(s["id"])
    seen: set[str] = set()
    todo = list(preds.get(sid, ()))
    while todo:
        cur = todo.pop()
        if cur not in seen:
            seen.add(cur)
            todo += preds.get(cur, ())
    return seen


def semantic_checks(data: dict, report: Report, root: Path | None) -> None:
    builtin = load_roles()
    stages = data.get("stages", [])
    stage_ids = [s.get("id") for s in stages if isinstance(s, dict)]
    stage_set = set(stage_ids)
    by_id = {s["id"]: s for s in stages if isinstance(s, dict) and "id" in s}

    # 1. unique ids, id == slug(name)
    for dup in _dupes(stage_ids):
        report.error("stages", f"[stage-id] duplicate stage id {dup!r}")
    for i, s in enumerate(stages):
        if isinstance(s, dict) and "id" in s and "name" in s and s["id"] != slug(s["name"]):
            report.error(
                f"stages[{i}]", f"[stage-id] id {s['id']!r} must equal slug(name) {slug(s['name'])!r}"
            )

    def ref(where: str, value, what: str):
        if value not in stage_set:
            report.error(where, f"[stage-ref] {what} refers to unknown stage {value!r}")

    # 2. every stage reference resolves
    for i, s in enumerate(stages):
        if not isinstance(s, dict):
            continue
        for key in ("needs", "next"):
            for v in s.get(key, []) or []:
                ref(f"stages[{i}].{key}", v, key)
        role = s.get("role")
        if isinstance(role, dict) and "inherit" in role:
            ref(f"stages[{i}].role.inherit", role["inherit"], "inherit")
    for i, a in enumerate(data.get("asks", [])):
        if isinstance(a, dict):
            ref(f"asks[{i}].to", a.get("to"), "ask target")
    for i, t in enumerate(data.get("triggers", [])):
        if isinstance(t, dict):
            for v in t.get("then", []) or []:
                ref(f"triggers[{i}].then", v, "trigger target")
    for key in ("skip", "gates", "checks"):
        for i, item in enumerate(data.get(key, [])):
            if isinstance(item, dict) and "stage" in item:
                ref(f"{key}[{i}].stage", item["stage"], f"{key} entry")

    check_ids = [c.get("id") for c in data.get("checks", []) if isinstance(c, dict)]
    for dup in _dupes(check_ids):
        report.error("checks", f"[check-id] duplicate check id {dup!r}")
    for i, s in enumerate(stages):
        if isinstance(s, dict):
            for c in s.get("checks", []) or []:
                if c not in check_ids:
                    report.error(f"stages[{i}].checks", f"[check-ref] unknown check {c!r}")
    gates = gates_of(data)
    for key, items in (("asks", data.get("asks", [])), ("gates", gates)):
        ids = [x.get("id") for x in items if isinstance(x, dict)]
        for dup in _dupes(ids):
            report.error(key, f"[{key}-id] duplicate id {dup!r}")

    # 3. needs graph is acyclic; inherit chains end in a role id
    graph = {
        s["id"]: [n for n in (s.get("needs") or []) if n in stage_set]
        for s in stages
        if isinstance(s, dict) and "id" in s
    }
    state: dict[str, int] = {}

    def visit(node: str, trail: list[str]) -> list[str] | None:
        if state.get(node) == 1:
            return trail[trail.index(node):] + [node]
        if state.get(node) == 2:
            return None
        state[node] = 1
        for nxt in graph.get(node, []):
            cyc = visit(nxt, trail + [node])
            if cyc:
                return cyc
        state[node] = 2
        return None

    for node in graph:
        cyc = visit(node, [])
        if cyc:
            report.error("stages", f"[needs-cycle] needs cycle: {' -> '.join(cyc)}")
            break

    for sid, s in by_id.items():
        seen, cur = [], sid
        while isinstance(by_id.get(cur, {}).get("role"), dict):
            if cur in seen:
                report.error(f"stages.{sid}.role", f"[inherit-cycle] inherit cycle: {' -> '.join(seen + [cur])}")
                break
            seen.append(cur)
            nxt = by_id[cur]["role"].get("inherit")
            if nxt not in by_id:
                break  # reported by check 2
            cur = nxt

    # 4. roles known; roles_extra do not shadow built-ins
    extra = [r.get("id") for r in data.get("roles_extra", []) if isinstance(r, dict)]
    for rid in extra:
        if rid in builtin:
            report.error("roles_extra", f"[role-shadow] {rid!r} shadows a built-in role")
    for dup in _dupes(extra):
        report.error("roles_extra", f"[role-id] duplicate role {dup!r}")
    known = set(builtin) | set(extra)

    def role(where: str, value):
        if isinstance(value, str) and value not in known:
            report.error(where, f"[role] unknown role {value!r}")

    for i, s in enumerate(stages):
        if not isinstance(s, dict):
            continue
        role(f"stages[{i}].role", s.get("role"))
        for k, v in (s.get("role_variants") or {}).items():
            if v != "from-slices" and not k.startswith("x-"):
                role(f"stages[{i}].role_variants.{k}", v)
    for k, v in ((data.get("slices") or {}).get("kinds") or {}).items():
        if not (k.startswith("x-") and data.get("version") == 2):  # version 1 checks x- kinds as roles
            role(f"slices.kinds.{k}", v)

    # 5. gate approver is human or a known role
    for g in gates:
        if g["approver"] != "human":
            role(f"{g['path']}.approver", g["approver"])

    # 6. every fact used in `when` is declared
    facts = set((data.get("facts") or {}).keys())

    def when(where: str, w):
        if isinstance(w, dict):
            for f in w:
                if f not in facts:
                    report.error(where, f"[fact] fact {f!r} is not declared under facts")

    for key in ("triggers", "skip", "gates", "checks"):
        items = [(g["path"], g) for g in gates] if key == "gates" else [
            (f"{key}[{i}]", item) for i, item in enumerate(data.get(key, []))
        ]
        for where, item in items:
            if isinstance(item, dict) and "when" in item:
                when(f"{where}.when", item["when"])

    # 7. every pre_pr stage is reachable
    reachable = set()
    for t in data.get("triggers", []):
        if isinstance(t, dict):
            reachable.update(t.get("then", []) or [])
    for s in stages:
        if isinstance(s, dict):
            reachable.update(s.get("next", []) or [])
    for a in data.get("asks", []):
        if isinstance(a, dict):
            reachable.add(a.get("to"))
    for i, s in enumerate(stages):
        if isinstance(s, dict) and s.get("pre_pr") and s.get("id") not in reachable:
            report.error(
                f"stages[{i}]",
                f"[unreachable] pre_pr stage {s['id']!r} is not reachable from any trigger, ask or next",
            )

    # 8. skip rules
    per_stage: dict[str, list[dict]] = {}
    for item in data.get("skip", []):
        if isinstance(item, dict) and "stage" in item:
            per_stage.setdefault(item["stage"], []).append(item)
    for sid, rules in per_stage.items():
        nevers = [r for r in rules if r.get("never")]
        whens = [r for r in rules if "when" in r]
        if len(nevers) > 1:
            report.error("skip", f"[skip-never] stage {sid!r} has more than one never: true rule")
        if nevers and whens:
            report.error("skip", f"[skip-never] stage {sid!r} has both a never rule and a when rule")

    # 9. hotspots
    hot = data.get("hotspots", []) or []
    for dup in _dupes([h.get("id") for h in hot if isinstance(h, dict)]):
        report.error("hotspots", f"[hotspot-id] duplicate hotspot id {dup!r}")
    for i, h in enumerate(hot):
        if not isinstance(h, dict):
            continue
        label = h.get("id", i)
        if not h.get("paths"):
            report.warn(f"hotspots[{i}]", f"hotspot {label!r} has no paths")
        if not h.get("vectors"):
            report.warn(f"hotspots[{i}]", f"hotspot {label!r} has no vectors")
        if root is not None:
            for v in h.get("vectors", []) or []:
                if not _exists(root / v):
                    report.error(f"hotspots[{i}].vectors", f"[vector-missing] {v} does not exist under {root}")

    # 10. platforms and repos
    repos = [r for r in data.get("repos", []) if isinstance(r, dict)]
    repo_platforms = {r.get("platform") for r in repos if r.get("platform")}
    for p in (data.get("platforms") or {}).get("order", []) or []:
        if p not in repo_platforms:
            report.error("platforms.order", f"[platform] {p!r} matches no repo platform")
    for i, r in enumerate(repos):
        if r.get("kind") not in ("stale", "secret") and not r.get("base_branch"):
            report.error(f"repos[{i}]", f"[base-branch] repo {r.get('id')!r} has no base_branch")
    for dup in _dupes([r.get("id") for r in repos]):
        report.error("repos", f"[repo-id] duplicate repo id {dup!r}")

    # 11. warnings
    limits = data.get("limits") or {}
    if "specs_in_progress" in limits and limits["specs_in_progress"] is None:
        report.warn("limits.specs_in_progress", "null: no cap on specs in progress")

    if data.get("version") == 2:
        v2_checks(data, report, root)


def v2_checks(data: dict, report: Report, root: Path | None = None) -> None:
    """Checks that version 1 files never got, so their output stays as in v0.3.0."""
    stages = data.get("stages", [])
    stage_set = {s.get("id") for s in stages if isinstance(s, dict)}

    # 12. on_fail returns to a stage that runs earlier
    for i, s in enumerate(stages):
        if not isinstance(s, dict) or "on_fail" not in s:
            continue
        target = s["on_fail"]
        if target not in stage_set:
            report.error(f"stages[{i}].on_fail", f"[stage-ref] on_fail refers to unknown stage {target!r}")
        elif target not in runs_before(data, s.get("id")):
            report.error(
                f"stages[{i}].on_fail",
                f"[on-fail] {target!r} does not run before {s.get('id')!r} through needs or next",
            )

    # 13. checks[].stage and the deprecated stages[].checks agree
    checks = [c for c in data.get("checks", []) if isinstance(c, dict)]
    stage_of = {c.get("id"): c.get("stage") for c in checks}
    for i, s in enumerate(stages):
        if not isinstance(s, dict) or "checks" not in s:
            continue
        listed = s.get("checks") or []
        for c in listed:
            if c in stage_of and stage_of[c] != s.get("id"):
                report.error(
                    f"stages[{i}].checks",
                    f"[check-stage] check {c!r} is listed here but its stage is {stage_of[c]!r}",
                )
        for c in checks:
            if c.get("stage") == s.get("id") and c.get("id") not in listed:
                report.error(
                    f"stages[{i}].checks",
                    f"[check-stage] check {c.get('id')!r} has stage {s.get('id')!r} but is not listed here",
                )

    # 14. platform keys are declared platforms
    order = (data.get("platforms") or {}).get("order")
    if order:
        for k in ((data.get("slices") or {}).get("seams") or {}):
            if k not in order and not k.startswith("x-"):
                report.error("slices.seams", f"[platform] {k!r} is not in platforms.order")
        for i, h in enumerate(data.get("hotspots", []) or []):
            for k in ((h.get("paths") or {}) if isinstance(h, dict) else {}):
                if k not in order and not k.startswith("x-"):
                    report.error(f"hotspots[{i}].paths", f"[platform] {k!r} is not in platforms.order")
        for k in ((data.get("platforms") or {}).get("paths") or {}):
            if k not in order and not k.startswith("x-"):
                report.error("platforms.paths", f"[platform] {k!r} is not in platforms.order")

    # 15. a when skip rule on a stage reached only as an ask's entry never applies
    reached = set()
    for t in data.get("triggers", []):
        if isinstance(t, dict):
            reached.update(t.get("then", []) or [])
    for s in stages:
        if isinstance(s, dict):
            reached.update(s.get("next", []) or [])
    for i, r in enumerate(data.get("skip", [])):
        if isinstance(r, dict) and "when" in r and r.get("stage") not in reached:
            report.warn(
                f"skip[{i}]",
                f"never applies: {r.get('stage')!r} is reached only as an ask's entry, and plan never skips that",
            )

    # 16. repos[].guard sits on an orchestrator repo and lists repo-relative paths
    for i, r in enumerate(data.get("repos", []) or []):
        if not isinstance(r, dict) or "guard" not in r:
            continue
        if r.get("kind") != "orchestrator":
            report.error(
                f"repos[{i}].guard",
                f"[guard-kind] guard applies only to a kind: orchestrator repo; {r.get('id')!r} is kind {r.get('kind')!r}",
            )
        for j, entry in enumerate((r.get("guard") or {}).get("allow") or []):
            if not entry or entry.startswith("/") or ".." in entry:
                report.error(
                    f"repos[{i}].guard.allow[{j}]",
                    f"[guard-allow] {entry!r} must be a repo-relative path: not empty, not absolute, no '..'",
                )
        allow_env = (r.get("guard") or {}).get("allow_env")
        if allow_env == "FACTORY_GUARD_ALLOW":
            report.error(
                f"repos[{i}].guard.allow_env",
                "[guard-allow-env] FACTORY_GUARD_ALLOW is the guard's own escape hatch; name a variable of the project's",
            )
        elif allow_env in GENERIC_SHELL_VARIABLES:
            report.warn(
                f"repos[{i}].guard.allow_env",
                f"{allow_env} is a shell variable, not a project flag; when it is 1 the checkout rule is off",
            )

    # 17. a derive rule names exactly one source, and that source can fire
    homes = list(glob_homes(data))
    platform_keys = {h[1] for _, _, h in homes if h[0] == "platforms"}
    for name, spec in (data.get("facts") or {}).items():
        rule = spec.get("derive") if isinstance(spec, dict) else None
        if not isinstance(rule, dict):
            continue
        where = f"facts.{name}.derive"
        if ("from" in rule) == ("paths" in rule):
            report.error(where, "[derive] give exactly one of from and paths")
        elif rule.get("from") == "hotspots" and not any(h[0] == "hotspots" for _, _, h in homes):
            report.warn(where, "[derive] can never be true: no hotspot has paths")
        elif rule.get("from") == "platforms" and len(platform_keys) < 2:
            report.warn(where, f"[derive] can never be true: platforms.paths names {len(platform_keys)} platform(s), "
                               "and the rule needs changed files on two")

    # 18. each path glob matches a file under the root
    if root is not None:
        glob_dead_checks(data, report, root)

    # 19. stages[].uses entries are non-blank and warn on duplicates
    for i, s in enumerate(stages):
        if not isinstance(s, dict):
            continue
        seen_uses: set[str] = set()
        for j, entry in enumerate(s.get("uses") or []):
            if not entry.strip():
                report.error(
                    f"stages[{i}].uses[{j}]",
                    f"[stage-uses] entry {entry!r} must not be blank",
                )
            elif entry in seen_uses:
                report.warn(
                    f"stages[{i}].uses[{j}]",
                    f"[stage-uses] duplicate entry {entry!r}",
                )
            else:
                seen_uses.add(entry)

GENERIC_SHELL_VARIABLES = ("SHLVL", "PATH", "HOME", "PWD", "USER", "SHELL", "TERM", "LANG")
GATES_MOVED = "[gates-moved] gates is not a v2 key; declare each gate under its stage (factory migrate does this)"
V1_NOTE = "note: version 1 is read until v0.5.0; run factory migrate"


def check_config(data: Doc, root: Path | None) -> Report:
    report = Report()
    report.errors += data.duplicates
    version = schema_version(data)
    checked: dict = data
    if version != 1 and "gates" in data:
        # One finding instead of a schema error per gate.
        report.error("gates", GATES_MOVED)
        checked = {k: v for k, v in data.items() if k != "gates"}
    schema_errors(checked, load_schema(version), report)
    # Semantic checks assume the structure; skip them when the schema already failed.
    if not report.errors:
        semantic_checks(data, report, root)
    return report


def project_folder(path: Path) -> Path:
    """The folder a config's repo paths resolve against: the one holding factory.yml, docs/factory.yml or
    factory/factory.yml, as the guard hook finds it."""
    folder = path.resolve().parent
    if path.name == "factory.yml" and folder.name in ("docs", "factory"):
        return folder.parent
    return folder


def same_folder_check(data: Doc, path: Path, report: Report) -> None:
    """Two repos whose paths are one existing folder (a case variant on a case-insensitive volume, a
    symlink): the guard hook could not tell which one owns a path in it."""
    base = project_folder(path)
    seen: dict = {}
    for i, r in enumerate(data.get("repos", []) or []):
        if not isinstance(r, dict) or not isinstance(r.get("path"), str):
            continue
        try:
            st = os.stat(base / r["path"])
        except (OSError, ValueError):
            continue
        key = (st.st_dev, st.st_ino)
        if key in seen:
            report.error(
                f"repos[{i}].path",
                f"[guard-same-folder] repos {seen[key]!r} and {r.get('id')!r} are the same folder "
                f"({base / r['path']}); the guard hook cannot tell which one owns a path in it",
            )
        else:
            seen[key] = r.get("id")


def validate_file(path: Path, root: Path | None, strict: bool, out=None, err=None) -> int:
    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err
    data = load_config(path)  # exits 2 on parse, 3 on version
    if data.get("version") == 1:
        err.write(f"{path}: {V1_NOTE}\n")
    report = check_config(data, root)
    same_folder_check(data, path, report)
    for n in report.notes:
        err.write(f"{path}: note: {n}\n")
    for w in report.warnings:
        err.write(f"{path}: warning: {w}\n")
    for e in report.errors:
        err.write(f"{path}: error: {e}\n")
    if report.errors:
        err.write(f"{path}: {len(report.errors)} finding(s)\n")
        return FINDINGS
    if strict and report.warnings:
        err.write(f"{path}: {len(report.warnings)} warning(s) with --strict\n")
        return FINDINGS
    out.write(f"{path}: ok ({len(data['stages'])} stages, {len(report.warnings)} warning(s))\n")
    return OK


# --------------------------------------------------------------------------
# Shared helpers for commands that read a valid config
# --------------------------------------------------------------------------


def load_valid(path: Path) -> dict:
    """Load a config and refuse it (exit 1) unless it validates."""
    data = load_config(path)
    report = check_config(data, None)
    if report.errors:
        for e in report.errors:
            sys.stderr.write(f"{path}: error: {e}\n")
        raise FactoryError(f"{path} does not validate; run `factory validate {path}`", FINDINGS)
    for s in data["stages"]:
        s.setdefault("name", s["id"])
    return data


def stage_map(data: dict) -> dict[str, dict]:
    return {s["id"]: s for s in data["stages"]}


def read_text(path: Path) -> str:
    return read_text_file(path)


def matches(when: dict | None, facts: dict[str, bool]) -> bool:
    return all(facts.get(k, False) == v for k, v in (when or {}).items())


