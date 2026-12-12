"""next subcommand: replay a run log through transition rules."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from .common import (
    FINDINGS,
    FactoryError,
    OK,
    SCHEMA_DIR,
    USAGE,
    VERSION,
    best_match,
    load_config,
    resolve_config,
)
from .plan import build_plan, declared_facts
from .scorecard import StrictValidator, plugin_version, warn
from .validate import check_config, gates_of, json_path, matches, stage_map

# --------------------------------------------------------------------------
# next: a run log, replayed through the transition rules, and the one step it allows
# --------------------------------------------------------------------------

RUN_LOG_SCHEMA = "run-log.v1.schema.json"
RUN_LOG_VERSION = 1
RUN_EVENTS = ("start", "stage", "gate", "rescope", "fact", "external")
STAGE_RESULTS = ("started", "passed", "failed")
GATE_ANSWERS = ("raised", "approved", "rejected", "overridden")
EXTERNAL_STATUSES = ("ok", "passed", "failed", "info")
EXTERNAL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
EXTERNAL_PAYLOAD_MAX_BYTES = 65536
NEXT_USAGE = """\
Read a run log and the pinned factory.yml it started with, and print the one next step:
run, loop, rescope, wait, stop or done.

  factory next --run FILE [--config PATH] [--json [--since N]]
  factory next --run FILE [--config PATH] start --ask ID [--fact NAME=true|false ...] [--platforms A,B]
  factory next --run FILE [--config PATH] record (--stage ID --result started|passed|failed
      | --gate ID=raised|approved|rejected|overridden | --rescope STAGE | --fact NAME=true|false ...
      | --external TOPIC [--key KEY] [--status ok|passed|failed|info] [--data JSON])
  factory next --run FILE [--config PATH] scorecard-args [--aborted]

Only start and record write, and only to the run log, one line per call. Exit codes: 0 go on;
1 wait on a human, stop, or a refused event; 2 usage, IO, a config that does not validate or
is not the one the run started with, or a log that does not replay; 3 unsupported version."""
_run_log_schema = None


class Refused(Exception):
    """An event the transition rules do not allow now. `record` exits 1 on one; a log that
    holds one does not replay (exit 2)."""


def run_log_problem(event: dict) -> str | None:
    """How `event` fails run-log.v1.schema.json, or None when it fits."""
    global _run_log_schema
    if _run_log_schema is None:
        _run_log_schema = json.loads((SCHEMA_DIR / RUN_LOG_SCHEMA).read_text(encoding="utf-8"))
    schema = _run_log_schema
    kind = event.get("event")
    if kind in RUN_EVENTS:  # check against that event's entry, so the error names the field
        schema = {k: v for k, v in schema.items() if k != "oneOf"} | {"$ref": f"#/$defs/{kind}"}
    err = best_match(StrictValidator(schema).iter_errors(event))
    return None if err is None else f"{json_path(err.absolute_path)}: {err.message}"


def next_config(arg: str | None) -> tuple[Path, str]:
    """The config file and the SHA-256 of its bytes. Reads nothing else."""
    path = resolve_config(arg)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise FactoryError(f"cannot read {path}: {exc.strerror}") from exc
    return path, hashlib.sha256(raw).hexdigest()


def next_load(path: Path) -> dict:
    """A config next can follow: exit 3 on an unsupported version or version 1, 2 when it does
    not validate (as for a run record, not 1 as in plan)."""
    data = load_config(path)
    if data.get("version") == 1:
        raise FactoryError(f"{path}: version 1 has no on_fail, so factory next cannot follow its loops; "
                           f"convert it with `factory migrate {path} --write`", VERSION)
    report = check_config(data, None)
    if report.errors:
        for e in report.errors:
            sys.stderr.write(f"{path}: error: {e}\n")
        raise FactoryError(f"{path} does not validate; factory next needs one that does (`factory validate {path}`)")
    for s in data["stages"]:
        s.setdefault("name", s["id"])
    return data


def fact_pairs(data: dict, raw: list[str] | None) -> dict[str, bool]:
    """The --fact pairs as given, checked against facts; a repeated name keeps its last value."""
    out: dict[str, bool] = {}
    for item in raw or []:
        name, sep, value = item.partition("=")
        if not sep or value not in ("true", "false"):
            raise FactoryError(f"--fact expects name=true or name=false, got {item!r}")
        if name not in data["facts"]:
            raise FactoryError(f"--fact {name}: not declared under facts ({', '.join(data['facts']) or 'none'})")
        out[name] = value == "true"
    return out


def next_platforms(data: dict, platforms: list[str], what: str) -> list[str]:
    known = (data.get("platforms") or {}).get("order")
    if not known:
        return platforms
    bad = [p for p in platforms if p not in known]
    if bad:
        raise FactoryError(f"{what} {','.join(bad)}: not in platforms.order ({', '.join(known)})")
    return sorted(platforms, key=known.index)


def open_run_log(path: Path, write: bool):
    """The log, open and locked on its own descriptor: shared to read, exclusive to append.
    Never creates it."""
    try:
        fh = open(path, "r+b" if write else "rb")
    except FileNotFoundError:
        raise FactoryError(f"cannot read {path}: no such file; `factory next --run {path} start` writes it") from None
    except OSError as exc:
        raise FactoryError(f"cannot read {path}: {exc.strerror}") from exc
    try:
        fcntl.flock(fh, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
    except OSError as exc:
        fh.close()
        raise FactoryError(f"cannot lock {path}: {exc.strerror}") from exc
    return fh


def parse_run_log(path: Path, raw: bytes) -> list[dict]:
    """The events of a run log, each checked for shape and against the schema. Replaying them
    is separate (`replay_run`)."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise FactoryError(f"{path}: not valid UTF-8 ({exc.reason})") from exc
    if not text:
        raise FactoryError(f"{path}: empty; `factory next --run {path} start` writes line 1")
    lines = text.split("\n")
    if lines[-1]:
        raise FactoryError(f"{path}:{len(lines)}: the line has no newline at its end; a write was cut short")
    events = []
    for n, line in enumerate(lines[:-1], 1):
        where = f"{path}:{n}"
        try:
            ev = json.loads(line)
        except ValueError:
            ev = None
        if not isinstance(ev, dict):
            raise FactoryError(f"{where}: not a JSON object")
        kind = ev.get("event")
        if n == 1:
            if kind != "start":
                raise FactoryError(f"{where}: the first event is {kind!r}, not start")
            version = ev.get("log_version")  # a missing one is left to the schema check (exit 2)
            if type(version) is int and version != RUN_LOG_VERSION:
                raise FactoryError(f"{where}: log_version {version}; this factory reads log_version {RUN_LOG_VERSION}",
                                   VERSION)
            if "log_version" in ev and type(version) is not int:
                raise FactoryError(f"{where}: log_version {json.dumps(version)} is not a whole number")
        elif kind == "start":
            raise FactoryError(f"{where}: a second start event; one log holds one run")
        if kind not in RUN_EVENTS:
            raise FactoryError(f"{where}: unknown event {kind!r} ({', '.join(RUN_EVENTS)})")
        seq = ev.get("seq")
        if type(seq) is not int or seq != n:
            raise FactoryError(f"{where}: seq {seq!r} out of order; line {n} has seq {n}")
        problem = run_log_problem(ev)
        if problem:
            raise FactoryError(f"{where}: does not fit {RUN_LOG_SCHEMA}: {problem}")
        events.append(ev)
    return events


def check_pin(config: Path, digest: str, first: dict) -> None:
    then = first["factory_sha256"]
    if then != digest:
        raise FactoryError(f"{config} is not the file this run started with ({then[:12]} then, {digest[:12]} now); "
                           "pass the pinned copy")


def action_text(act: dict) -> str:
    """`run stage=x attempt=1 of=2 state=ready`: the JSON fields, with attempts and rescopes as `of`."""
    parts = [act["action"]]
    for key, value in act.items():
        if key != "action":
            parts.append(f"{'of' if key in ('attempts', 'rescopes') else key}={value}")
    return " ".join(parts)


class RunState:
    """A run rebuilt from its log by replaying each event through the transition rules.
    Nothing here is stored."""

    def __init__(self, data: dict, start: dict):
        self.data = data
        self.stages = stage_map(data)
        self.order = [s["id"] for s in data["stages"]]
        self.gates = {g["id"]: g for g in gates_of(data)}
        strikes = data["limits"]["two_strikes"]
        self.m, self.r = strikes["attempts"], strikes["rescopes"]
        asks = [a["id"] for a in data["asks"]]
        if start["ask"] not in asks:
            raise FactoryError(f"ask {start['ask']!r}: not an ask in factory.yml ({', '.join(asks)})")
        self.ask = start["ask"]
        self.platforms = next_platforms(data, list(start["platforms"]), "platform")
        self.given: dict[str, bool] = {}
        self.set_facts(start["facts"])
        self.passed: set[str] = {"start"} if "start" in self.stages else set()
        self.running: str | None = None
        self.sent_back: dict[str, str] = {}  # target -> the later stage that sent work back to it
        self.fails: dict[str, int] = {}  # per target, since its last rescope
        self.rescopes: dict[str, int] = {}
        self.reached_from: dict[str, str] = {}  # per target: the stage whose failure took fails to m
        self.cleared: set[str] = set()
        self.raised: set[str] = set()
        self.rejected_before: str | None = None
        # what scorecard-args reports
        self.started: list[str] = []
        self.failed: dict[str, int] = {}
        self.strikes: dict[str, int] = {}
        self.answers: dict[str, list[str]] = {}

    def check_fact_names(self, facts: dict) -> None:
        unknown = [k for k in facts if k not in self.data["facts"]]
        if unknown:
            raise FactoryError(f"fact {', '.join(unknown)}: not declared under facts "
                               f"({', '.join(self.data['facts']) or 'none'})")

    def plan_with(self, facts: dict) -> tuple[dict, dict, list[str], list[str]]:
        """The given facts, all facts, kept and skipped once `facts` are added; changes nothing."""
        given = {**self.given, **facts}
        merged = {**declared_facts(self.data), **given}
        plan = build_plan(self.data, self.ask, merged, self.platforms)
        return given, merged, plan["kept"], plan["skipped"]

    def set_facts(self, facts: dict) -> None:
        self.check_fact_names(facts)
        self.given, self.facts, self.kept, self.skipped = self.plan_with(facts)

    def target(self, sid: str, kept: list[str] | None = None) -> str:
        to = self.stages[sid].get("on_fail")
        return to if to in (self.kept if kept is None else kept) else sid

    def applicable_gates(self) -> list[dict]:
        return [g for g in gates_of(self.data) if g["stage"] in self.kept and matches(g.get("when"), self.facts)]

    def next_stage(self) -> str | None:
        return next((s for s in self.kept if s not in self.passed), None)

    def action(self) -> dict:
        targets = [t for t in self.order if t in self.kept]  # a count left behind by a fact event is not read
        for t in targets:
            if self.fails.get(t, 0) >= self.m and self.rescopes.get(t, 0) >= self.r:
                return {"action": "stop", "stage": t, "from": self.reached_from[t], "reason": "strikes-exhausted"}
        if self.rejected_before:
            g = self.gates[self.rejected_before]
            return {"action": "stop", "gate": g["id"], "stage": g["stage"], "reason": "gate-rejected"}
        for t in targets:
            if self.fails.get(t, 0) >= self.m:
                return {"action": "rescope", "stage": t, "from": self.reached_from[t],
                        "left": self.r - self.rescopes.get(t, 0), "rescopes": self.r}
        x = self.next_stage()
        upto = self.kept.index(x) if x else len(self.kept)
        gates = self.applicable_gates()
        waiting = (
            next((g for g in gates if g["at"] == "on-finding" and g["id"] in self.raised), None)
            or next((g for g in gates if g["at"] == "after" and g["stage"] in self.passed
                     and self.kept.index(g["stage"]) < upto and g["id"] not in self.cleared), None)
            or next((g for g in gates if g["at"] == "before" and g["stage"] == x and g["id"] not in self.cleared), None)
        )
        if waiting:
            return {"action": "wait", "gate": waiting["id"], "stage": waiting["stage"], "at": waiting["at"],
                    "approver": waiting["approver"]}
        if x is None:
            return {"action": "done"}
        if self.running != x and x in self.sent_back:
            return {"action": "loop", "from": self.sent_back[x], "to": x,
                    "attempt": self.fails.get(self.target(x), 0) + 1,
                    "attempts": self.m}
        return {"action": "run", "stage": x, "attempt": self.fails.get(self.target(x), 0) + 1, "attempts": self.m,
                "state": "running" if self.running == x else "ready"}

    def send_back(self, sid: str, target: str) -> None:
        """From `sid` to its target: every kept stage between them is not passed and not running,
        and their gates are asked again."""
        i, j = sorted((self.kept.index(target), self.kept.index(sid)))
        span = self.kept[i:j + 1]
        for s in span:
            self.passed.discard(s)
            self.sent_back.pop(s, None)
            if self.running == s:
                self.running = None
        for gid, g in self.gates.items():
            if g["stage"] in span:
                self.cleared.discard(gid)
                self.raised.discard(gid)
        if target != sid:
            self.sent_back[target] = sid

    def apply(self, ev: dict) -> None:
        """Apply one event, or raise Refused and change nothing. An id the config lacks raises
        FactoryError (exit 2) before any rule is consulted."""
        kind = ev["event"]
        if kind in ("stage", "rescope") and ev["stage"] not in self.stages:
            raise FactoryError(f"stage {ev['stage']!r}: not a stage in factory.yml ({', '.join(self.stages)})")
        if kind == "gate" and ev["gate"] not in self.gates:
            raise FactoryError(f"gate {ev['gate']!r}: not a gate in factory.yml ({', '.join(self.gates) or 'none'})")
        if kind == "fact":
            self.check_fact_names(ev["facts"])
        act = self.action()
        if act["action"] == "stop":
            raise Refused("the run has stopped; another try needs a new run log")
        if act["action"] == "done":
            raise Refused("the run is done")
        if kind == "stage":
            self._stage(ev["stage"], ev["result"], act)
        elif kind == "rescope":
            t = ev["stage"]
            if not (act["action"] == "rescope" and act["stage"] == t):
                raise Refused(f"no rescope of {t} is offered")
            self.rescopes[t] = self.rescopes.get(t, 0) + 1
            self.fails[t] = 0
        elif kind == "gate":
            self._gate(self.gates[ev["gate"]], ev["outcome"], act)
        elif kind == "fact":
            if self.running:
                raise Refused(f"{self.running} is running; record a fact between stages")
            kept = self.plan_with(ev["facts"])[2]
            moved = [s for s in self.order if self.failed.get(s) and self.target(s) != self.target(s, kept)]
            if moved:
                raise Refused(f"it would move the on_fail target of {', '.join(moved)}, which already failed, "
                              "and split its strike count")
            self.set_facts(ev["facts"])
        elif kind == "external":
            # Recorded on the run's timeline while open; changes no stage, gate or strike state.
            pass

    def _stage(self, sid: str, result: str, act: dict) -> None:
        if result == "started":
            if not ((act["action"] == "run" and act["stage"] == sid and act["state"] == "ready")
                    or (act["action"] == "loop" and act["to"] == sid)):
                if sid not in self.kept:
                    raise Refused(f"{sid} is not in this run's plan")
                if self.running == sid:
                    raise Refused(f"{sid} is already running")
                raise Refused(f"{sid} is not the next step")
            self.running = sid
            self.sent_back.pop(sid, None)
            if sid not in self.started:
                self.started.append(sid)
            return
        if self.running != sid:
            raise Refused(f"{sid} is not running")
        if act["action"] == "wait":
            raise Refused(f"gate {act['gate']} is waiting for an answer")
        self.running = None
        if result == "passed":
            self.passed.add(sid)
            return
        t = self.target(sid)
        self.failed[sid] = self.failed.get(sid, 0) + 1
        self.fails[t] = self.fails.get(t, 0) + 1
        if self.fails[t] == self.m:
            self.strikes[t] = self.strikes.get(t, 0) + 1
            self.reached_from[t] = sid
        self.send_back(sid, t)

    def _gate(self, g: dict, outcome: str, act: dict) -> None:
        gid, at = g["id"], g["at"]
        if outcome == "raised":
            if at != "on-finding":
                raise Refused(f"{gid} is a {at} gate; only an on-finding gate is raised")
            if g["stage"] not in self.kept or not matches(g.get("when"), self.facts):
                raise Refused(f"{gid} does not apply to this run")
            if self.running != g["stage"]:
                raise Refused(f"{g['stage']} is not running")
            self.raised.add(gid)
            self.cleared.discard(gid)
            return
        if not (act["action"] == "wait" and act["gate"] == gid):
            raise Refused(f"{gid} is not waiting for an answer")
        self.answers.setdefault(gid, []).append(outcome)
        self.raised.discard(gid)
        if outcome in ("approved", "overridden"):
            self.cleared.add(gid)
        elif at == "before":
            self.rejected_before = gid
        else:  # after, on-finding: the work goes back; fails does not change
            self.send_back(g["stage"], self.target(g["stage"]))

    def scorecard_args(self, act: dict) -> list[str]:
        status = {"done": "completed", "stop": "failed"}.get(act["action"], "aborted")
        stages = (["start"] if "start" in self.stages else []) + [s for s in self.started if s != "start"]
        out = ["--status", status, "--stages", ",".join(stages)]
        skipped = [s for s in self.order if s in self.skipped and s not in self.started]
        if skipped:
            out += ["--skipped", ",".join(skipped)]
        for gid in self.gates:
            if self.answers.get(gid):
                out += ["--gate", f"{gid}={','.join(self.answers[gid])}"]
        ended = act["from"] if act.get("reason") == "strikes-exhausted" else None
        for s in self.order:
            n = self.failed.get(s, 0) - (1 if s == ended else 0)
            if n > 0:
                out += ["--loop", f"{s}={n}"]
        for t in self.order:
            if self.strikes.get(t):
                out += ["--strike", f"{t}={self.strikes[t]}"]
        return out


def replay_run(path: Path, events: list[dict], data: dict, trace: list[dict] | None = None) -> RunState:
    try:
        run = RunState(data, events[0])
    except FactoryError as exc:
        raise FactoryError(f"{path}:1: {exc}", exc.code) from exc
    if trace is not None:
        trace.append({"seq": events[0]["seq"], "event": events[0], "next": run.action()})
    for n, ev in enumerate(events[1:], 2):
        try:
            run.apply(ev)
        except Refused as exc:
            raise FactoryError(f"{path}:{n}: {exc}") from exc
        except FactoryError as exc:
            raise FactoryError(f"{path}:{n}: {exc}", exc.code) from exc
        if trace is not None:
            trace.append({"seq": ev["seq"], "event": ev, "next": run.action()})
    return run


def record_event(args, data: dict) -> tuple[dict, str]:
    """The one event a `record` call gives, and how the refusal line names it."""
    ext_given = (args.external is not None or args.key is not None
                 or args.status is not None or args.data is not None)
    forms = [flag for flag, given in (("--stage", args.stage is not None or args.result is not None),
                                      ("--gate", args.gate is not None), ("--rescope", args.rescope is not None),
                                      ("--fact", bool(args.fact)), ("--external", ext_given)) if given]
    if len(forms) != 1:
        raise FactoryError("record takes one event: --stage ID --result R, --gate ID=OUTCOME, --rescope STAGE, "
                           "--fact NAME=true|false ..., or --external TOPIC"
                           + (f"; got {' and '.join(forms)}" if forms else ""))
    if forms[0] == "--stage":
        if args.stage is None or args.result is None:
            raise FactoryError("--stage and --result go together")
        return {"event": "stage", "stage": args.stage, "result": args.result}, f"--stage {args.stage} --result {args.result}"
    if forms[0] == "--gate":
        gid, sep, outcome = args.gate.partition("=")
        if not sep or not gid or outcome not in GATE_ANSWERS:
            raise FactoryError(f"--gate expects ID={'|'.join(GATE_ANSWERS)}, got {args.gate!r}")
        return {"event": "gate", "gate": gid, "outcome": outcome}, f"--gate {args.gate}"
    if forms[0] == "--rescope":
        return {"event": "rescope", "stage": args.rescope}, f"--rescope {args.rescope}"
    if forms[0] == "--external":
        if not args.external or not EXTERNAL_ID_RE.match(args.external):
            raise FactoryError("--external TOPIC must match ^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
        status = args.status or "info"
        if args.data is None:
            payload = {}
        else:
            try:
                payload = json.loads(args.data)
            except ValueError as exc:
                raise FactoryError(f"--data is not valid JSON: {exc}") from exc
            if not isinstance(payload, dict):
                raise FactoryError("--data must be a JSON object")
            if len(json.dumps(payload, separators=(",", ":")).encode("utf-8")) > EXTERNAL_PAYLOAD_MAX_BYTES:
                raise FactoryError(f"--data exceeds {EXTERNAL_PAYLOAD_MAX_BYTES} bytes")
        ev: dict = {"event": "external", "topic": args.external, "status": status, "payload": payload}
        shown = f"--external {args.external}"
        if args.key is not None:
            if not EXTERNAL_ID_RE.match(args.key):
                raise FactoryError("--key must match ^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
            ev["key"] = args.key
            shown += f" --key {args.key}"
        return ev, shown
    facts = fact_pairs(data, args.fact)
    return {"event": "fact", "facts": facts}, " ".join(f"--fact {k}={str(v).lower()}" for k, v in facts.items())


def version_warning(path: Path, first: dict) -> None:
    then, now = first.get("factory_version"), plugin_version()
    if then != now:
        warn([f"{path}:1: the run started with factory {then or 'unknown'}; this is {now or 'unknown'}"])


def next_start(args) -> int:
    path = Path(args.run)
    config, digest = next_config(args.config)
    data = next_load(config)
    asks = [a["id"] for a in data["asks"]]
    if args.ask not in asks:
        raise FactoryError(f"--ask {args.ask}: unknown ask ({', '.join(asks)})")
    given = fact_pairs(data, args.fact)
    platforms = next_platforms(data, list(dict.fromkeys(p for p in (args.platforms or "").split(",") if p)), "--platforms")
    first = {"seq": 1, "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "event": "start",
             "log_version": RUN_LOG_VERSION, "project": data["project"], "ask": args.ask, "facts": given,
             "platforms": platforms, "factory_sha256": digest}
    version = plugin_version()
    if version:
        first["factory_version"] = version
    problem = run_log_problem(first)
    if problem:
        raise FactoryError(f"refusing to write a start event that does not fit {RUN_LOG_SCHEMA}: {problem}")
    RunState(data, first)  # the plan builds
    try:  # every check has passed; only now may the log come into being
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    except OSError as exc:
        raise FactoryError(f"cannot write {path}: {exc.strerror}") from exc
    with os.fdopen(fd, "r+b") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX)
        except OSError as exc:
            raise FactoryError(f"cannot lock {path}: {exc.strerror}") from exc
        raw = fh.read()
        if raw:
            old = parse_run_log(path, raw)[0]
            differ = [name for name, then, now in (("ask", old["ask"], args.ask), ("facts", old["facts"], given),
                                                   ("platforms", old["platforms"], platforms),
                                                   ("factory.yml", old["factory_sha256"], digest)) if then != now]
            if differ:
                raise FactoryError(f"{path} holds another run (its {', '.join(differ)} differ); a new run needs a new log")
            sys.stdout.write("already started\n")
            return OK
        try:
            fh.write((json.dumps(first) + "\n").encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        except OSError as exc:
            raise FactoryError(f"cannot write {path}: {exc.strerror}") from exc
    sys.stdout.write(f"started seq 1  factory.yml {digest[:12]}\n")
    return OK


def cmd_next(args) -> int:
    if args.json and args.next_cmd:
        raise FactoryError(f"--json goes with `factory next` alone, not with {args.next_cmd}")
    if args.since is not None and (args.next_cmd or not args.json):
        raise FactoryError("--since goes with `factory next --json` alone")
    if args.next_cmd == "start":
        return next_start(args)
    path = Path(args.run)
    config, digest = next_config(args.config)
    write = args.next_cmd == "record"
    with open_run_log(path, write) as fh:
        events = parse_run_log(path, fh.read())
        check_pin(config, digest, events[0])
        data = next_load(config)
        version_warning(path, events[0])
        if write:
            ev, shown = record_event(args, data)
        trace: list[dict] | None = [] if args.since is not None else None
        run = replay_run(path, events, data, trace=trace)
        act = run.action()
        if args.next_cmd is None:
            if trace is not None:
                entries = [entry for entry in trace if entry["seq"] > args.since]
                sys.stdout.write(json.dumps({"tip": len(events), "entries": entries}) + "\n")
                return OK
            sys.stdout.write((json.dumps(act) if args.json else f"next: {action_text(act)}") + "\n")
            human = act["action"] == "wait" and act["approver"] == "human"
            return FINDINGS if human or act["action"] == "stop" else OK
        if args.next_cmd == "scorecard-args":
            finished = act["action"] in ("stop", "done")
            if args.aborted and finished:
                raise FactoryError(f"--aborted: the run is over (next: {action_text(act)}); "
                                   "scorecard-args gives its status without it")
            if not run.started:
                reason = "no stage ever started"
            elif not finished and not args.aborted:
                reason = "the run is open; pass --aborted to record it as aborted"
            else:
                sys.stdout.write(" ".join(run.scorecard_args(act)) + "\n")
                return OK
            sys.stdout.write(f"refused: scorecard-args: {reason}; next: {action_text(act)}\n")
            return FINDINGS
        try:
            run.apply(ev)
        except Refused as exc:
            sys.stdout.write(f"refused: {shown}: {exc}; next: {action_text(act)}\n")
            return FINDINGS
        event = {"seq": len(events) + 1, "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), **ev}
        problem = run_log_problem(event)
        if problem:
            raise FactoryError(f"refusing to write an event that does not fit {RUN_LOG_SCHEMA}: {problem}")
        try:
            fh.seek(0, os.SEEK_END)
            fh.write((json.dumps(event) + "\n").encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        except OSError as exc:
            raise FactoryError(f"cannot write {path}: {exc.strerror}") from exc
    sys.stdout.write(f"recorded seq {event['seq']}\n")
    return OK


