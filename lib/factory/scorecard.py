"""scorecard subcommand: append-only ramp log, streaks, and candidate (model, role) ramps."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from .common import (
    Draft202012Validator,
    FINDINGS,
    FactoryError,
    OK,
    ROOT,
    SCHEMA_DIR,
    USAGE,
    VERSION,
    best_match,
    load_config,
    load_roles,
    pairs,
    read_yaml,
    resolve_config,
    unique_map,
    validators,
)
from .plan import resolve_role
from .validate import _dupes, check_config, gates_of, json_path, stage_map

# --------------------------------------------------------------------------
# Scorecard: an append-only ramp log, counters derived from it
# --------------------------------------------------------------------------

SEVERITIES = ("none", "nit", "minor", "major", "blocker")
REVIEW_SEVERITIES = tuple(x for x in SEVERITIES if x != "none")
CATEGORY_RE = re.compile(r"[a-z0-9][a-z0-9_-]*")
STATUSES = ("completed", "failed", "aborted")
GATE_OUTCOMES = ("approved", "rejected", "overridden")
AMENDABLE = ("first_run_pass", "findings", "worst", "fix_rounds", "overridden", "note", "status", "role", "model")
RUN_AMENDABLE = ("stages", "skipped", "spec_changed")  # plus FIELD.KEY for each of RUN_MAPS
COUNT_MAPS = ("loops", "strikes", "wake_ups")
RUN_MAPS = ("gates", *COUNT_MAPS, "models")
# run-record flags: (argparse dest, flag)
RUN_FLAGS = (("skipped", "--skipped"), ("spec_changed", "--spec-changed"), ("gate", "--gate"), ("loop", "--loop"),
             ("strike", "--strike"), ("wake", "--wake"), ("role_model", "--role-model"), ("stage_lines", "--stage-lines"),
             ("review_finding", "--review-finding"))
POLICY_SCHEMA = "ramp-policy.v1.schema.json"
LOG_SCHEMA = "ramp-log.v1.schema.json"
_log_validator = None

# JSON Schema's "integer" accepts 4.0; policy values and log counts feed slices and sums, so only an
# int passes.
StrictValidator = validators.extend(Draft202012Validator, type_checker=Draft202012Validator.TYPE_CHECKER.redefine(
    "integer", lambda _checker, v: isinstance(v, int) and not isinstance(v, bool)))


def log_validator(kind: str | None = None, cls=Draft202012Validator) -> Draft202012Validator:
    """The whole log-event schema, or with a known `kind` just that kind's `$defs` entry, so an
    error names the field that failed instead of the top-level oneOf."""
    global _log_validator
    if _log_validator is None:
        _log_validator = json.loads((SCHEMA_DIR / LOG_SCHEMA).read_text(encoding="utf-8"))
    schema = _log_validator
    name = re.sub(r"-(.)", lambda m: m.group(1).upper(), kind) if isinstance(kind, str) else None
    if name in schema["$defs"]:
        schema = {k: v for k, v in schema.items() if k != "oneOf"} | {"$ref": f"#/$defs/{name}"}
    return cls(schema)


def check_event(event: dict) -> None:
    err = best_match(log_validator(event.get("kind"), StrictValidator).iter_errors(event))
    if err is not None:
        raise FactoryError(f"refusing to write a {event.get('kind')!r} event that does not fit {LOG_SCHEMA}: "
                           f"{json_path(err.absolute_path)}: {err.message}")


def _has_float(v) -> bool:
    if isinstance(v, dict):
        return any(_has_float(x) for x in v.values())
    if isinstance(v, list):
        return any(_has_float(x) for x in v)
    return isinstance(v, float)


def integer_floats(event: dict) -> list[str]:
    """A hand edit can leave 1.0 where the schema wants an integer. Read a whole float as the int
    it stands for, in place, and return one warning per float in an integer field."""
    if not _has_float(event):
        return []
    out = []
    for err in log_validator(event.get("kind"), StrictValidator).iter_errors(event):
        wanted = err.validator_value if isinstance(err.validator_value, list) else [err.validator_value]
        if err.validator != "type" or not isinstance(err.instance, float) or "integer" not in wanted:
            continue  # a float in a string, boolean or other field is not this warning's business
        path, value = list(err.absolute_path), err.instance
        field = json_path(path).removeprefix("$.")
        seq = event.get("seq")
        seq = int(seq) if isinstance(seq, float) and seq.is_integer() else seq
        if value.is_integer():
            parent = event
            for part in path[:-1]:
                parent = parent[part]
            parent[path[-1]] = int(value)
            out.append(f"seq {seq}: {field} is {value}, not an integer; read as {int(value)}")
        else:
            out.append(f"seq {seq}: {field} is {value}, not an integer")
    return out


def warn(lines: list[str]) -> None:
    for line in lines:
        sys.stderr.write(f"factory: warning: {line}\n")


def plugin_version() -> str | None:
    """`version` from .claude-plugin/plugin.json, the only place it is kept."""
    try:
        version = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8")).get("version")
    except (OSError, ValueError, AttributeError):
        return None
    return version if isinstance(version, str) and version else None


def default_state_dir() -> Path:
    env = os.environ.get("FACTORY_STATE_DIR")
    return Path(env) if env else Path.home() / ".claude" / "state" / "factory"


class Ramp:
    """The state dir: ramp-log.yml (append-only), ramp-step.yml, ramp.lock."""

    def __init__(self, directory: Path):
        self.dir = directory
        self.log_path = directory / "ramp-log.yml"
        self.step_path = directory / "ramp-step.yml"
        self.lock_path = directory / "ramp.lock"
        self._lock = None
        self.read_warnings: list[str] = []  # from the last events(): floats a hand edit left

    def __enter__(self):
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            self._lock = open(self.lock_path, "a")
            fcntl.flock(self._lock, fcntl.LOCK_EX)
        except OSError as exc:
            raise FactoryError(f"cannot lock {self.dir}: {exc.strerror}") from exc
        return self

    def __exit__(self, *exc):
        if self._lock:
            self._lock.close()  # closing releases the flock

    def events(self) -> list[dict]:
        if not self.log_path.exists():
            return []
        data = read_yaml(self.log_path)
        if data is None:
            return []
        if not isinstance(data, list) or not all(isinstance(e, dict) for e in data):
            raise FactoryError(f"{self.log_path}: expected a list of events")
        seqs = [e.get("seq") for e in data]
        if seqs != list(range(1, len(seqs) + 1)):
            raise FactoryError(f"{self.log_path}: seq values are not 1..N in order; the log was edited by hand")
        self.read_warnings = [w for e in data for w in integer_floats(e)]
        return data

    def append(self, event: dict) -> dict:
        events = self.events()
        event = {"seq": len(events) + 1, "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), **event}
        check_event(event)
        try:
            with open(self.log_path, "a", encoding="utf-8") as fh:
                fh.write("- " + json.dumps(event, sort_keys=False) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
        except OSError as exc:
            raise FactoryError(f"cannot write {self.log_path}: {exc.strerror}") from exc
        return event

    def step(self) -> dict | None:
        if not self.step_path.exists():
            return None
        data = read_yaml(self.step_path)
        if not isinstance(data, dict) or not isinstance(data.get("step"), int) or not isinstance(data.get("since_seq"), int):
            raise FactoryError(f"{self.step_path}: expected {{step: N, since_seq: M}}")
        return data

    def set_step(self, step: int, since_seq: int) -> None:
        tmp = self.step_path.with_suffix(".yml.tmp")
        try:
            tmp.write_text(json.dumps({"step": step, "since_seq": since_seq}) + "\n", encoding="utf-8")
            os.replace(tmp, self.step_path)
        except OSError as exc:
            raise FactoryError(f"cannot write {self.step_path}: {exc.strerror}") from exc


def read_policy(path: str, schema_name: str, what: str) -> dict:
    """A policy file checked against its schema: exit 3 on an unsupported version, 2 otherwise."""
    data = read_yaml(Path(path))
    if not isinstance(data, dict):
        raise FactoryError(f"{path}: the top level must be a mapping")
    if data.get("version") not in (1, None):
        raise FactoryError(f"{path}: unsupported policy version {data.get('version')!r}", VERSION)
    schema = json.loads((SCHEMA_DIR / schema_name).read_text(encoding="utf-8"))
    errs = sorted(StrictValidator(schema).iter_errors(data), key=lambda e: list(map(str, e.absolute_path)))
    if errs:
        for e in errs:
            sys.stderr.write(f"{path}: error: {json_path(e.absolute_path)}: {e.message}\n")
        raise FactoryError(f"{path} is not a valid {what}")
    return data


def load_policy(path: str | None) -> dict | None:
    if not path:
        return None
    data = read_policy(path, POLICY_SCHEMA, "ramp policy")
    lo, start, n = data.get("min_step", 0), data.get("start_step", data.get("min_step", 0)), len(data["steps"])
    for key, val in (("min_step", lo), ("start_step", start)):
        if val >= n:
            raise FactoryError(f"{path}: {key} {val} is not one of the {n} steps")
    if start < lo:
        raise FactoryError(f"{path}: start_step {start} is below min_step {lo}")
    return data


def effective_records(events: list[dict], since_seq: int = 0) -> list[dict]:
    """Records after since_seq with every amendment applied, in log order."""
    by_seq: dict[int, dict] = {}
    for e in events:
        if e.get("kind") == "record":
            by_seq[e["seq"]] = dict(e)
        elif e.get("kind") == "amend" and e.get("target") in by_seq:
            by_seq[e["target"]].update(e.get("set", {}))
    return [r for s, r in sorted(by_seq.items()) if s > since_seq]


def counted(records: list[dict]) -> list[dict]:
    """The records the ramp counts: task records (no `stages`) that were not aborted."""
    return [r for r in records if "stages" not in r and r.get("status", "completed") != "aborted"]


def is_clean(rec: dict, promote: dict) -> bool:
    return (
        rec.get("status", "completed") == "completed"
        and (rec["first_run_pass"] or not promote["first_run_pass"])
        and rec["fix_rounds"] <= promote["fix_rounds"]
        and SEVERITIES.index(rec["worst"]) <= SEVERITIES.index(promote["worst_at_most"])
        and not (rec["overridden"] and promote["override_breaks_streak"])
    )


def is_bad(rec: dict, demote: dict) -> bool:
    return rec["fix_rounds"] >= demote["fix_rounds_at_least"]


def trailing(records: list[dict], pred) -> int:
    n = 0
    for rec in reversed(records):
        if not pred(rec):
            break
        n += 1
    return n


def start_step(policy: dict | None) -> int:
    """The step a fresh log starts at: the policy's start_step, else its min_step, else 0."""
    if not policy:
        return 0
    return policy.get("start_step", policy.get("min_step", 0))


def candidate_key(args) -> tuple[str, str] | None:
    model = getattr(args, "model", None)
    role = getattr(args, "role", None)
    if bool(model) != bool(role):
        raise FactoryError("--model and --role must be given together to address a candidate ramp")
    return (model, role) if model and role else None


def candidate_step(events: list[dict], model: str, role: str) -> dict | None:
    """Latest {step, since_seq} for a candidate (model, role) ramp from step events."""
    found = None
    for e in events:
        if e.get("kind") == "step" and e.get("model") == model and e.get("role") == role:
            found = {"step": e["to"], "since_seq": e["seq"]}
    return found


def all_candidate_keys(events: list[dict]) -> list[tuple[str, str]]:
    keys = {(e["model"], e["role"]) for e in events if e.get("kind") == "step" and e.get("model") and e.get("role")}
    return sorted(keys)


def derive(ramp: Ramp, policy: dict | None, model: str | None = None, role: str | None = None) -> dict:
    events = ramp.events()
    if model is not None and role is not None:
        cst = candidate_step(events, model, role)
        st = cst or {"step": start_step(policy), "since_seq": 0}
        recs = [r for r in counted(effective_records(events, st["since_seq"]))
                if r.get("model") == model and r.get("role") == role]
        lb = latest_bench(events, model, role)
        out: dict = {
            "model": model, "role": role, "initialized": cst is not None,
            "step": st["step"], "since_seq": st["since_seq"], "records": len(recs),
            "clean_streak": None, "bad_streak": None, "promote_eligible": False, "demote_eligible": False,
            "latest_bench": ({
                "seq": lb["seq"], "project": lb["project"], "suite": lb["suite"],
                "incumbent": lb["incumbent"], "verdict": lb["verdict"],
                "wins": lb["wins"], "losses": lb["losses"], "ties": lb["ties"],
            } if lb else None),
        }
    else:
        st = ramp.step() or {"step": start_step(policy), "since_seq": 0}
        recs = counted(effective_records(events, st["since_seq"]))
        out = {"step": st["step"], "since_seq": st["since_seq"], "records": len(recs),
               "clean_streak": None, "bad_streak": None, "promote_eligible": False, "demote_eligible": False}
    if policy:
        steps = policy["steps"]
        if st["step"] >= len(steps):
            where = f"candidate ramp {model}/{role}" if model else str(ramp.step_path)
            raise FactoryError(f"{where}: step {st['step']} is not in the policy ({len(steps)} steps)")
        out["step_name"] = steps[st["step"]]
        pro, dem = policy.get("promote"), policy.get("demote")
        if pro:
            out["clean_streak"] = trailing(recs, lambda r: is_clean(r, pro))
            out["promote_eligible"] = out["clean_streak"] >= pro["streak"] and st["step"] + 1 < len(steps)
        if dem:
            out["bad_streak"] = trailing(recs, lambda r: is_bad(r, dem))
            out["demote_eligible"] = out["bad_streak"] >= dem["streak"] and st["step"] > policy.get("min_step", 0)
    return out


def change_step(ramp: Ramp, policy: dict, to: int, reason: str, by: str,
                model: str | None = None, role: str | None = None) -> None:
    if model is not None and role is not None:
        cur = candidate_step(ramp.events(), model, role) or {"step": start_step(policy), "since_seq": 0}
        ramp.append({"kind": "step", "from": cur["step"], "to": to, "reason": reason, "by": by,
                     "model": model, "role": role})
        sys.stdout.write(f"step ({model} / {role}): {cur['step']} -> {to} ({policy['steps'][to]}), by {by}: {reason}\n")
        return
    cur = ramp.step() or {"step": 0, "since_seq": 0}
    ev = ramp.append({"kind": "step", "from": cur["step"], "to": to, "reason": reason, "by": by})
    ramp.set_step(to, ev["seq"])
    sys.stdout.write(f"step: {cur['step']} -> {to} ({policy['steps'][to]}), by {by}: {reason}\n")


def ensure_started(ramp: Ramp, step: int = 0) -> None:
    if ramp.step() is None:
        ev = ramp.append({"kind": "step", "from": None, "to": step, "reason": "init", "by": "factory"})
        ramp.set_step(step, ev["seq"])


def number_arg(value: str) -> float:
    try:
        n = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not a number")
    if n != n or n in (float("inf"), float("-inf")):
        raise argparse.ArgumentTypeError(f"{value!r} is not a finite number")
    return n


def positive_int_arg(value: str) -> int:
    n = int_arg(value)
    if n < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return n


def int_arg(value: str) -> int:
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not an integer")
    if n < 0:
        raise argparse.ArgumentTypeError("must be 0 or more")
    return n


def check_record(rec: dict) -> None:
    if (rec["findings"] == 0) != (rec["worst"] == "none"):
        raise FactoryError("--findings and --worst disagree: 0 findings means worst none, and the reverse")


def id_list(raw: str, what: str, allow_empty: bool = False) -> list[str]:
    """A comma-separated list of ids: no blanks, no repeats."""
    items = [x.strip() for x in raw.split(",")] if raw.strip() else []
    if not items and not allow_empty:
        raise FactoryError(f"{what}: expected one or more ids, comma-separated")
    if any(not x for x in items):
        raise FactoryError(f"{what}: {raw!r} has an empty id")
    dup = _dupes(items)
    if dup:
        raise FactoryError(f"{what}: {', '.join(dup)} given twice")
    return items


def count_value(raw: str, what: str, zero: bool = False) -> int:
    if not re.fullmatch(r"[0-9]+", raw) or (int(raw) == 0 and not zero):
        raise FactoryError(f"{what}: expected a whole number of {0 if zero else 1} or more, got {raw!r}")
    return int(raw)


def gate_outcomes(raw: str, what: str) -> list[str]:
    out = [x.strip() for x in raw.split(",")]
    bad = [x for x in out if x not in GATE_OUTCOMES]
    if bad or not raw:
        raise FactoryError(f"{what}: outcomes are {', '.join(GATE_OUTCOMES)}, comma-separated; got {raw!r}")
    return out


def review_findings(items: list[str], what: str) -> list[dict]:
    """`PASS:CATEGORY:SEVERITY:COUNT` entries, in the order given. Each category and severity is
    given once per pass, so no entry hides another."""
    out: list[dict] = []
    for item in items:
        parts = item.split(":")
        if len(parts) != 4:
            raise FactoryError(f"{what}: expected PASS:CATEGORY:SEVERITY:COUNT, got {item!r}")
        num, category, severity, count = parts
        if not CATEGORY_RE.fullmatch(category):
            raise FactoryError(f"{what}: category is a slug of lowercase letters, digits, - and _, got {category!r}")
        if severity not in REVIEW_SEVERITIES:
            raise FactoryError(f"{what}: severity is one of {', '.join(REVIEW_SEVERITIES)}, got {severity!r}")
        entry = {"pass": count_value(num, f"{what} pass"), "category": category, "severity": severity,
                 "count": count_value(count, f"{what} count")}
        if any(e["pass"] == entry["pass"] and e["category"] == category and e["severity"] == severity for e in out):
            raise FactoryError(f"{what}: pass {entry['pass']} {category} {severity} given twice")
        out.append(entry)
    return out


def bool_value(raw: str, what: str) -> bool:
    if raw not in ("true", "false"):
        raise FactoryError(f"{what}: expected true or false")
    return raw == "true"


def read_stage_lines(path: Path, stages: dict[str, dict]) -> tuple[list[str], list[str]]:
    """Stages that ran, and stages skipped, from `stage: A → B (X skipped: reason)` lines.

    Reads what `factory plan` prints or what an orchestrator copies into its final report:
    names or ids, `→` or `->`, the skip note in brackets or parentheses, `; ` between skips,
    and a closing `stage: A (X skipped: ...)`. Other lines are ignored; a stage seen twice
    (a loop back) is listed once, where it first ran."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise FactoryError(f"cannot read {path}: {exc.strerror}") from exc
    except UnicodeDecodeError as exc:
        raise FactoryError(f"{path}: not UTF-8 text") from exc
    by_name: dict[str, str] = {}
    for sid, s in stages.items():
        by_name[sid] = sid
        by_name.setdefault(s.get("name", sid), sid)

    def lookup(name: str) -> str:
        if name not in by_name:
            raise FactoryError(f"{path}: stage {name!r} is not a stage id or name in factory.yml")
        return by_name[name]

    ran: list[str] = []
    skipped: list[str] = []
    for raw in text.splitlines():
        line = re.sub(r"^[-*]\s+", "", raw.strip()).strip().strip("`").strip()
        if not line.startswith("stage:"):
            continue
        body = line[len("stage:"):].strip()
        cut = re.search(r"[(\[]", body)
        if cut:
            close = body.rfind(")" if body[cut.start()] == "(" else "]")
            if close < cut.start() or body[close + 1:].strip():
                raise FactoryError(f"{path}: {raw.strip()!r}: the skip note must close the line, "
                                   "as in `stage: A → B (X skipped: reason)`")
            note, body = body[cut.start() + 1:close], body[:cut.start()].strip()
            names = re.findall(r"(?:^|;)\s*([^;:]+?) skipped\b", note)
            if note.strip() and not names:
                raise FactoryError(f"{path}: {raw.strip()!r}: the note names no skipped stage; "
                                   "write it as `<stage> skipped: <reason>`, as `factory plan` prints it")
            for name in names:
                if lookup(name.strip()) not in skipped:
                    skipped.append(lookup(name.strip()))
        for name in re.split(r"\s*(?:→|->)\s*", body):
            sid = lookup(name.strip())
            if sid not in ran:
                ran.append(sid)
    if not ran:
        raise FactoryError(f"{path}: no `stage:` lines")
    return ran, skipped


def record_config(arg: str | None, run: bool, who: str = "a run record") -> tuple[Path, str, dict] | None:
    """The config a record is stamped from: (path, sha256 of its bytes, data), or None.

    A run record needs one that validates. A task record never fails because of it, since
    v0.4.0 `record` did not open one: only an explicit --config that cannot be read exits 2."""
    try:
        path = resolve_config(arg)
    except FactoryError:
        if run or arg is not None:
            raise
        return None
    try:
        raw = path.read_bytes()
    except OSError as exc:
        if run or arg is not None:
            raise FactoryError(f"cannot read {path}: {exc.strerror}") from exc
        sys.stderr.write(f"factory: warning: {path} not used ({exc.strerror}); the record is written without project and factory_sha256\n")
        return None
    try:
        digest = hashlib.sha256(raw).hexdigest()
        data = load_config(path)
        report = check_config(data, None)
    except (OSError, FactoryError) as exc:
        problem = exc.strerror if isinstance(exc, OSError) else str(exc)
        if run:
            raise FactoryError(f"{who} needs a factory.yml that loads: {problem}") from exc
        sys.stderr.write(f"factory: warning: {path} not used ({problem}); the record is written without project and factory_sha256\n")
        return None
    if report.errors:
        if run:
            for e in report.errors:
                sys.stderr.write(f"{path}: error: {e}\n")
            raise FactoryError(f"{path} does not validate; {who} needs one that does (`factory validate {path}`)")
        sys.stderr.write(f"factory: warning: {path} does not validate ({len(report.errors)} errors); "
                         "the record is written without project and factory_sha256\n")
        return None
    for s in data["stages"]:
        s.setdefault("name", s["id"])
    return path, digest, data


def run_fields(args, data: dict, stage_lines: Path | None) -> dict:
    """The run-record fields, checked against the config."""
    stages = stage_map(data)
    if stage_lines is not None:
        ran, skipped = read_stage_lines(stage_lines, stages)
    else:
        ran = id_list(args.stages, "--stages")
        skipped = id_list(args.skipped, "--skipped", allow_empty=True) if args.skipped is not None else []
    for flag, ids in (("--stages", ran), ("--skipped", skipped)):
        unknown = [s for s in ids if s not in stages]
        if unknown:
            raise FactoryError(f"{flag}: {', '.join(unknown)} not a stage in factory.yml ({', '.join(stages)})")
    both = [s for s in skipped if s in ran]
    if both:
        raise FactoryError(f"{', '.join(both)} both ran and was skipped")
    gates: dict[str, list[str]] = {}
    for gid, raw in pairs(args.gate, "--gate"):
        gates.setdefault(gid, []).extend(gate_outcomes(raw, f"--gate {gid}"))
    known_gates = [g.get("id") for g in gates_of(data)]
    unknown = [g for g in gates if g not in known_gates]
    if unknown:
        raise FactoryError(f"--gate: {', '.join(unknown)} not a gate in factory.yml ({', '.join(map(str, known_gates)) or 'none'})")
    counts = {
        "loops": unique_map(args.loop, "--loop", count_value),
        "strikes": unique_map(args.strike, "--strike", count_value),
        "wake_ups": unique_map(args.wake, "--wake", count_value),
    }
    for field, flag in (("loops", "--loop"), ("strikes", "--strike"), ("wake_ups", "--wake")):
        outside = [k for k in counts[field] if k not in ran]
        if outside:
            raise FactoryError(f"{flag}: {', '.join(outside)} not in the stages that ran ({', '.join(ran)})")
    models = unique_map(args.role_model, "--role-model", lambda v, _w: v)
    roles = (set(load_roles()) | {r.get("id") for r in data.get("roles_extra") or [] if isinstance(r, dict)}) - {"human"}
    unknown = [r for r in models if r not in roles]
    if unknown:
        raise FactoryError(f"--role-model: {', '.join(unknown)} not a role a model can fill (human is not one)")
    used = []
    for sid in ran:
        role = resolve_role(stages, sid)
        if role != "human" and role not in used:
            used.append(role)
    missing = [r for r in used if r not in models]
    loops = counts["loops"]
    reviewed = review_findings(args.review_finding or [], "--review-finding")
    return {
        "first_run_pass": not loops and args.status == "completed", "fix_rounds": sum(loops.values()),
        "stages": ran, "stage_reached": ran[-1], "skipped": skipped, "gates": gates, **counts,
        "models": models, "spec_changed": args.spec_changed,
        **({"review_findings": reviewed} if reviewed else {}),
        "warnings": [f"no --role-model for {', '.join(missing)}; the model reads as unknown"] if missing else [],
    }


def build_record(args) -> tuple[dict, tuple[Path, str] | None]:
    """The record to append, checked; and the config file it was stamped from, if any."""
    if not args.task.strip():
        raise FactoryError("--task: expected an id")
    run = args.stages is not None or args.stage_lines is not None
    if run:
        for flag, value in (("--first-run", args.first_run), ("--fix-rounds", args.fix_rounds),
                            ("--role", args.role), ("--model", args.model)):
            if value is not None:
                raise FactoryError(f"{flag} is for a task record; a run record (--stages) derives fix rounds "
                                   "and first-run from --loop and --status, and takes models from --role-model")
        if args.stage_lines is not None and (args.stages is not None or args.skipped is not None):
            raise FactoryError("--stage-lines gives the stages and the skipped stages; drop --stages and --skipped")
    else:
        used = [flag for dest, flag in RUN_FLAGS if getattr(args, dest) not in (None, False)]
        if used:
            raise FactoryError(f"{', '.join(used)}: only a run record takes {'these' if len(used) > 1 else 'this'}; pass --stages")
        missing = [flag for flag, value in (("--first-run", args.first_run), ("--fix-rounds", args.fix_rounds)) if value is None]
        if missing:
            raise FactoryError(f"a task record needs {' and '.join(missing)}; a run record needs --stages")
    found = record_config(args.config, run)
    stamps = stamp_files(args.stamp_file or [])
    rec: dict = {"kind": "record", "task": args.task}
    warnings: list[str] = []
    if run:
        fields = run_fields(args, found[2], Path(args.stage_lines) if args.stage_lines is not None else None)
        warnings = fields.pop("warnings")
        rec.update(first_run_pass=fields.pop("first_run_pass"), findings=args.findings, worst=args.worst,
                   fix_rounds=fields.pop("fix_rounds"), overridden=args.overridden, status=args.status, **fields)
    else:
        rec.update(first_run_pass=args.first_run == "pass", findings=args.findings, worst=args.worst,
                   fix_rounds=args.fix_rounds, overridden=args.overridden, status=args.status)
        if args.role:
            rec["role"] = args.role
        if args.model:
            rec["model"] = args.model
    if found:
        rec["project"] = found[2]["project"]
        rec["factory_sha256"] = found[1]
    if stamps:
        rec["stamps"] = stamps
    version = plugin_version()
    if version:
        rec["factory_version"] = version
    if args.note:
        rec["note"] = args.note
    check_record(rec)
    return rec, ((found[0], found[1]) if found else None), warnings


def stamp_files(paths: list[str]) -> dict[str, str]:
    """basename -> sha256 per --stamp-file. Contents and directories are never stored."""
    out: dict[str, str] = {}
    for raw in paths:
        name = Path(raw).name
        if name in out:
            raise FactoryError(f"--stamp-file: two files named {name}; stamps are keyed by basename")
        try:
            out[name] = hashlib.sha256(Path(raw).read_bytes()).hexdigest()
        except OSError as exc:
            raise FactoryError(f"--stamp-file {raw}: cannot read it: {exc.strerror}") from exc
    return out


def amend_changes(current: dict, items: list[str]) -> dict:
    """The `set` of an amend event. A map or list is stored whole, so the shallow merge in
    effective_records stays correct; on a run record fix_rounds and first_run_pass follow
    loops and status."""
    run = "stages" in current
    changes: dict = {}
    maps: dict[str, dict] = {}
    allowed = ", ".join([*AMENDABLE, *RUN_AMENDABLE, "review_findings", *(f"{m}.<id>" for m in RUN_MAPS)])
    for item in items:
        key, sep, raw = item.partition("=")
        if not sep:
            raise FactoryError(f"--set expects FIELD=VALUE, got {item!r}")
        field, dot, sub = key.partition(".")
        what = f"--set {key}"
        if dot and field in RUN_MAPS and sub:
            if not run:
                raise FactoryError(f"{what}: only a run record has {field}")
            m = maps.setdefault(field, {k: (list(v) if isinstance(v, list) else v) for k, v in (current.get(field) or {}).items()})
            if field in COUNT_MAPS:
                n = count_value(raw, what, zero=True)
                if n:
                    m[sub] = n
                else:
                    m.pop(sub, None)
            elif field == "gates":
                m[sub] = gate_outcomes(raw, what)
            else:
                if sub == "human":
                    raise FactoryError(f"{what}: human is not a role a model can fill")
                if not raw:
                    raise FactoryError(f"{what}: expected a model")
                m[sub] = raw
        elif key == "review_findings":
            if not run:
                raise FactoryError(f"{what}: only a run record has {key}; a task record cannot become one")
            changes[key] = review_findings(raw.split(",") if raw else [], what)
        elif key in RUN_AMENDABLE:
            if not run:
                raise FactoryError(f"{what}: only a run record has {key}; a task record cannot become one")
            if key == "spec_changed":
                changes[key] = bool_value(raw, what)
            else:
                changes[key] = id_list(raw, what, allow_empty=key == "skipped")
        elif key in AMENDABLE:
            if run and key in ("fix_rounds", "first_run_pass"):
                raise FactoryError(f"{what}: derived on a run record; amend loops.<stage> or status")
            if run and key in ("role", "model"):
                raise FactoryError(f"{what}: a run record keeps a model per role; amend models.<role>")
            if key in ("first_run_pass", "overridden"):
                changes[key] = bool_value(raw, what)
            elif key in ("findings", "fix_rounds"):
                changes[key] = count_value(raw, what, zero=True)
            elif key == "worst":
                if raw not in SEVERITIES:
                    raise FactoryError(f"{what}: one of {', '.join(SEVERITIES)}")
                changes[key] = raw
            elif key == "status":
                if raw not in STATUSES:
                    raise FactoryError(f"{what}: one of {', '.join(STATUSES)}")
                changes[key] = raw
            elif key in ("role", "model") and not raw:
                raise FactoryError(f"{what}: expected a {'role id' if key == 'role' else 'model'}")
            else:
                changes[key] = raw
        else:
            raise FactoryError(f"--set {key}: amendable fields are {allowed}")
    changes.update(maps)
    if run:
        merged = {**current, **changes}
        if "stages" in changes:
            changes["stage_reached"] = changes["stages"][-1]
        for field in COUNT_MAPS:
            outside = [k for k in merged.get(field) or {} if k not in merged["stages"]]
            if outside:
                raise FactoryError(f"{field}.{outside[0]}: not in the record's stages ({', '.join(merged['stages'])})")
        both = [s for s in merged.get("skipped") or [] if s in merged["stages"]]
        if both:
            raise FactoryError(f"{', '.join(both)} would both have run and been skipped")
        if "loops" in changes or "status" in changes:
            loops = merged.get("loops") or {}
            changes["fix_rounds"] = sum(loops.values())
            changes["first_run_pass"] = not loops and merged.get("status", "completed") == "completed"
    return changes


def _format_status(state: dict, policy: dict | None) -> list[str]:
    lines = []
    if "model" in state and "role" in state:
        init_tag = "" if state.get("initialized") else " (not initialised)"
        lines.append(f"ramp: {state['model']} / {state['role']}{init_tag}")
    name = f" ({state['step_name']})" if "step_name" in state else ""
    lines += [f"step: {state['step']}{name}", f"records since last step change: {state['records']}"]
    if state.get("latest_bench"):
        lb = state["latest_bench"]
        lines.append(f"latest bench: {lb['verdict']} (seq {lb['seq']}, {lb['wins']}-{lb['losses']}-{lb['ties']} vs {lb['incumbent']})")
    if policy:
        if policy.get("promote"):
            lines.append(f"clean streak: {state['clean_streak']}/{policy['promote']['streak']}"
                         f"  promote eligible: {'yes' if state['promote_eligible'] else 'no'}")
        if policy.get("demote"):
            lines.append(f"bad streak: {state['bad_streak']}/{policy['demote']['streak']}"
                         f"  demote eligible: {'yes' if state['demote_eligible'] else 'no'}")
    else:
        lines.append("no --policy: counters only, no thresholds applied")
    return lines


def _maybe_auto_demote_candidate(ramp: Ramp, policy: dict | None, rec: dict) -> None:
    if not policy or not policy.get("demote") or policy["demote"]["needs_human"]:
        return
    if "stages" in rec:
        return
    m, r = rec.get("model"), rec.get("role")
    if not m or not r:
        return
    if candidate_step(ramp.events(), m, r) is None:
        return
    cstate = derive(ramp, policy, model=m, role=r)
    if cstate["demote_eligible"]:
        change_step(ramp, policy, cstate["step"] - 1, "demote (policy)", "factory", model=m, role=r)


def cmd_scorecard(args) -> int:
    policy = load_policy(args.policy)
    ramp = Ramp(Path(args.state_dir) if args.state_dir else default_state_dir())
    sub = args.sc_cmd
    if sub == "status":
        if args.all and (args.model or args.role):
            raise FactoryError("--all cannot be combined with --model or --role")
        ckey = candidate_key(args)
        if not ramp.log_path.exists() and not ramp.step_path.exists():
            if args.all:
                g = derive(ramp, policy)
                if args.json:
                    sys.stdout.write(json.dumps({"global": g, "candidates": []}) + "\n")
                else:
                    sys.stdout.write("\n".join(_format_status(g, policy)) + "\n")
                return OK
            return report_and_apply(ramp, policy, apply=False, as_json=args.json, ckey=ckey)
    built = build_record(args) if sub == "record" else None  # every check before the lock, so a refusal writes nothing
    with ramp:
        if sub == "init":
            ckey = candidate_key(args)
            if args.require_bench and not ckey:
                raise FactoryError("--require-bench requires --model and --role")
            if args.step is None:
                args.step = start_step(policy)
            if policy and args.step < policy.get("min_step", 0):
                raise FactoryError(f"--step {args.step}: below the policy's min_step {policy['min_step']}")
            if policy and args.step >= len(policy["steps"]):
                raise FactoryError(f"--step {args.step}: the policy has {len(policy['steps'])} steps")
            if ckey:
                model, role = ckey
                events = ramp.events()
                if candidate_step(events, model, role) is not None:
                    raise FactoryError(f"candidate ramp {model}/{role} is already initialised; use promote/demote to move the step")
                if args.require_bench or (policy and policy.get("require_bench")):
                    lb = latest_bench(events, model, role)
                    if not lb or lb.get("verdict") != "pass":
                        why = f"latest verdict is {lb['verdict']!r} (seq {lb['seq']})" if lb else "no bench verdict recorded"
                        raise FactoryError(
                            f"candidate {model} for role {role} requires a passing bench verdict before entering a ramp ({why})",
                            FINDINGS,
                        )
                ramp.append({"kind": "step", "from": None, "to": args.step, "reason": "init", "by": "factory",
                             "model": model, "role": role})
                sys.stdout.write(f"initialised candidate ramp {model} / {role} at step {args.step}\n")
                return OK
            if ramp.step() is not None:
                raise FactoryError(f"{ramp.dir} is already initialised; use promote/demote to move the step")
            ensure_started(ramp, args.step)
            sys.stdout.write(f"initialised at step {args.step}\n")
            return OK
        if sub == "record":
            rec, stamp, warnings = built
            events = ramp.events()
            for e in events:
                if e.get("kind") == "record" and e.get("task") == args.task:
                    raise FactoryError(f"task {args.task!r} is already recorded (seq {e['seq']}); use `scorecard amend {e['seq']}`")
            check_event({"seq": len(events) + 1, "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), **rec})
            ensure_started(ramp, start_step(policy))
            ev = ramp.append(rec)
            warn(warnings)
            if stamp:
                sys.stdout.write(f"factory.yml: {stamp[0]} {stamp[1][:12]}\n")
            for name, digest in (rec.get("stamps") or {}).items():
                sys.stdout.write(f"stamp: {name} {digest[:12]}\n")
            sys.stdout.write(f"recorded seq {ev['seq']}: {args.task}\n")
            _maybe_auto_demote_candidate(ramp, policy, ev)
            return report_and_apply(ramp, policy, apply=True)
        if sub == "amend":
            events = ramp.events()
            target = next((e for e in events if e["seq"] == args.seq and e.get("kind") == "record"), None)
            if not target:
                raise FactoryError(f"seq {args.seq} is not a record")
            merged = effective_records(events)  # all records, amendments applied
            current = next(r for r in merged if r["seq"] == args.seq)
            changes = amend_changes(current, args.set)
            updated = {**current, **changes}
            check_record(updated)
            ev = ramp.append({"kind": "amend", "target": args.seq, "set": changes, "reason": args.reason})
            sys.stdout.write(f"amended seq {args.seq} (log seq {ev['seq']})\n")
            _maybe_auto_demote_candidate(ramp, policy, updated)
            return report_and_apply(ramp, policy, apply=True)
        if sub in ("promote", "demote"):
            if not policy:
                raise FactoryError(f"{sub} needs --policy")
            ckey = candidate_key(args)
            if ckey:
                model, role = ckey
                if candidate_step(ramp.events(), model, role) is None:
                    raise FactoryError(f"candidate ramp {model}/{role} is not initialised; run `scorecard init --model {model} --role {role}`", FINDINGS)
                state = derive(ramp, policy, model=model, role=role)
            else:
                ensure_started(ramp, start_step(policy))
                state = derive(ramp, policy)
            rule = policy.get("promote" if sub == "promote" else "demote")
            if not rule:
                raise FactoryError(f"the policy has no {sub} rule")
            if not state[f"{sub}_eligible"]:
                raise FactoryError(f"not eligible to {sub}: see `scorecard status`", FINDINGS)
            needs = rule["needs_human"]
            if needs and not args.approved_by:
                raise FactoryError(f"the policy says {sub} needs a human: pass --approved-by NAME", FINDINGS)
            change_step(
                ramp, policy, state["step"] + (1 if sub == "promote" else -1),
                f"{sub} (policy)", args.approved_by or "factory",
                model=ckey[0] if ckey else None, role=ckey[1] if ckey else None,
            )
            return OK
        if sub == "status":
            if args.all:
                events = ramp.events()
                g = derive(ramp, policy)
                cands = [derive(ramp, policy, model=m, role=r) for m, r in all_candidate_keys(events)]
                warn(ramp.read_warnings)
                if args.json:
                    sys.stdout.write(json.dumps({"global": g, "candidates": cands}) + "\n")
                else:
                    blocks = ["\n".join(_format_status(g, policy))]
                    for c in cands:
                        blocks.append("\n".join(_format_status(c, policy)))
                    sys.stdout.write("\n\n".join(blocks) + "\n")
                return OK
            ckey = candidate_key(args)
            code = report_and_apply(ramp, policy, apply=False, as_json=args.json, ckey=ckey)
            warn(ramp.read_warnings)
            return code
    return USAGE  # pragma: no cover


def report_and_apply(ramp: Ramp, policy: dict | None, apply: bool, as_json: bool = False,
                     ckey: tuple[str, str] | None = None) -> int:
    model, role = ckey if ckey else (None, None)
    state = derive(ramp, policy, model=model, role=role)
    if apply and policy and state["demote_eligible"] and not policy["demote"]["needs_human"]:
        change_step(ramp, policy, state["step"] - 1, "demote (policy)", "factory", model=model, role=role)
        state = derive(ramp, policy, model=model, role=role)
    if as_json:
        sys.stdout.write(json.dumps(state) + "\n")
        return OK
    sys.stdout.write("\n".join(_format_status(state, policy)) + "\n")
    return OK



def bench_events(events: list[dict], project: str | None = None, candidate: str | None = None,
                 role: str | None = None) -> list[dict]:
    out = []
    for e in events:
        if e.get("kind") != "bench":
            continue
        if project and e.get("project") != project:
            continue
        if candidate and e.get("candidate") != candidate:
            continue
        if role and e.get("role") != role:
            continue
        out.append(e)
    return out


def latest_bench(events: list[dict], candidate: str, role: str, project: str | None = None) -> dict | None:
    hits = bench_events(events, project=project, candidate=candidate, role=role)
    return hits[-1] if hits else None


