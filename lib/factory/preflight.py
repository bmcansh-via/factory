"""preflight subcommand: spec header lint and gate check inputs."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from .common import FINDINGS, FactoryError, OK, read_text_file, resolve_config, unique_map
from .plan import parse_facts
from .validate import load_valid, matches

# --------------------------------------------------------------------------
# preflight: the spec header lint, and whether each check of a gate has its input
# --------------------------------------------------------------------------

SPEC_LABELS = ("GOAL", "DONE MEANS", "NEVER", "OWNER")
_LABEL_ALT = "|".join(SPEC_LABELS)
HEADING_RE = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*))?$")  # matched against a right-stripped line
FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
FENCE_CLOSE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*$")
LABEL_LINE_RE = re.compile(rf"^({_LABEL_ALT}):(.*)$")
COLUMN_RE = re.compile(rf"^({_LABEL_ALT})(?: {{2,}}|\t)(.*)$")
PREFLIGHT_GATE_FLAGS = ("--config", "--stage", "--fact", "--input", "--files", "--strict")


def _spec_line(line: str) -> tuple:
    """Classify one line outside a code fence: ("label", LABEL, form, rest),
    ("heading", level, text), ("blank",) or ("text",)."""
    m = HEADING_RE.match(line.rstrip(" \t"))
    if m:
        text = m.group(2) or ""
        unclosed = text.rstrip("#")  # an optional closing run of #, after a space or alone
        if unclosed != text and (not unclosed or unclosed[-1] in " \t"):
            text = unclosed
        text = text.strip()
        bare = text[:-1].rstrip() if text.endswith(":") else text
        if bare in SPEC_LABELS:
            return ("label", bare, "heading", "")
        return ("heading", len(m.group(1)), text)
    for regex, form in ((LABEL_LINE_RE, "label"), (COLUMN_RE, "column")):
        m = regex.match(line)
        if m:
            return ("label", m.group(1), form, m.group(2))
    return ("blank",) if not line.strip() else ("text",)


def lint_spec_header(text: str) -> tuple[dict[str, str], list[str]]:
    """Check that GOAL, DONE MEANS, NEVER and OWNER open the spec, in that order,
    each with content. Returns the form each label was written in and the findings."""
    lines = text.removeprefix("\ufeff").split("\n")
    start = 0
    if lines and lines[0].rstrip() == "---":
        close = next((i for i in range(1, len(lines)) if lines[i].rstrip() in ("---", "...")), None)
        if close is not None:
            start = close + 1
    forms: dict[str, str] = {}
    findings: list[str] = []
    current: dict | None = None  # the section being read: label, has content
    title_seen = stopped = False
    fence: str | None = None

    def close_section():
        if current is not None and not current["content"]:
            findings.append(f"{current['label']} is empty")

    for n in range(start + 1, len(lines) + 1):
        line = lines[n - 1]
        if fence is not None:
            m = FENCE_CLOSE_RE.match(line)
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence):
                fence = None
            kind: tuple = ("text",)
        else:
            m = FENCE_OPEN_RE.match(line)
            if m:
                fence = m.group(1)
                kind = ("text",)
            else:
                kind = _spec_line(line)
        expected = SPEC_LABELS[len(forms)] if len(forms) < len(SPEC_LABELS) else None
        if expected is None:  # reading OWNER, which runs to the next heading
            if kind[0] == "heading" or (kind[0] == "label" and kind[2] == "heading"):
                break
            if kind[0] != "blank":
                current["content"] = True
            continue
        if kind[0] == "label":
            _, label, form, rest = kind
            if label != expected:
                findings.append(f"line {n}: expected {expected}, found {label}")
                stopped = True
                break
            close_section()
            forms[label] = form
            current = {"label": label, "content": bool(rest.strip())}
            continue
        if kind[0] == "heading":
            _, level, heading = kind
            bare = heading[:-1].rstrip() if heading.endswith(":") else heading
            if current is None and level == 1 and not title_seen and bare.upper() not in SPEC_LABELS:
                title_seen = True
                continue
            if bare.upper() in SPEC_LABELS:
                findings.append(f'line {n}: found heading "{heading}"; write {bare.upper()}')
            else:
                findings.append(f'line {n}: expected {expected}, found heading "{heading}"')
            stopped = True
            break
        if kind[0] == "blank":
            continue
        if current is None:
            if line.strip().startswith(expected):
                findings.append(f'line {n}: expected {expected}, found "{line.rstrip()}"; write "## {expected}", '
                                f'"{expected}: text" or "{expected}  text" at the start of the line')
            else:
                findings.append(f'line {n}: expected {expected}, found "{line.strip()}"')
            stopped = True
            break
        current["content"] = True
    if not stopped:
        close_section()
        findings += [f"{label} is missing" for label in SPEC_LABELS[len(forms):]]
    return forms, [f"[spec-header] {f}" for f in findings]


def _when_text(when: dict) -> str:
    return ", ".join(f"{k}={'true' if v else 'false'}" for k, v in when.items())


def _nonempty_file(path: str) -> bool:
    try:
        p = Path(path)
        return p.is_file() and p.stat().st_size > 0
    except OSError:
        return False


def _is_file(path: str) -> bool:
    try:
        return Path(path).is_file()
    except OSError:  # before 3.14, is_file raises on EACCES and ENAMETOOLONG
        return False


def preflight_checks(data: dict, stage: str, facts: dict[str, bool], inputs: dict[str, str],
                     files: str | None, spec: str, header_ok: bool) -> tuple[list[dict], list[str], list[str], list[str]]:
    """One row per check at `stage`, the stdout lines, the [input-missing] errors and
    the [undeclared] warnings. Reports whether each input exists; decides no check."""
    rows, out, errors, warnings = [], [], [], []
    for c in data.get("checks") or []:
        if c["stage"] != stage:
            continue
        cid, by = c["id"], c.get("decided_by")
        row = {"id": cid, "decided_by": by, "status": "ok", "input": None}
        rows.append(row)
        if not matches(c.get("when"), facts):
            row["status"] = "not-applicable"
            out.append(f"check {cid}: not applicable (when {_when_text(c['when'])})")
            continue
        if by is None:
            row["status"] = "undeclared"
            out.append(f"check {cid}: undeclared")
            warnings.append(f"[undeclared] check {cid} has no decided_by")
            continue
        if by == "evidence":
            given = inputs.get(cid)
            ok = given is not None and _nonempty_file(given)
            why = f"pass --input {cid}=PATH" if given is None else f"{given} is not a file larger than 0 bytes"
            shown = given
        elif by == "diff":
            given = files or None
            ok = given is not None and _is_file(given)
            why = "pass --files FILE" if given is None else f"{given} is not a file"
            shown = given
        else:  # reviewer
            given, ok, shown = spec, header_ok, "spec header"
            why = "the spec header has findings"
        row["input"] = given
        if ok:
            out.append(f"check {cid}: {by} ok ({shown})")
        else:
            row["status"] = "missing"
            out.append(f"check {cid}: {by} missing" + (f" ({given})" if given is not None and by != "reviewer" else ""))
            errors.append(f"[input-missing] check {cid} is decided by {by}; {why}")
    return rows, out, errors, warnings


def cmd_preflight(args) -> int:
    if args.header_only:
        given = {"--config": args.config is not None, "--stage": args.stage is not None, "--fact": bool(args.fact),
                 "--input": bool(args.input), "--files": args.files is not None, "--strict": args.strict}
        bad = [flag for flag in PREFLIGHT_GATE_FLAGS if given[flag]]
        if bad:
            raise FactoryError(f"preflight: --header-only reads no config, so it takes no {', '.join(bad)}")
    spec = args.spec
    forms, spec_findings = lint_spec_header(read_text_file(Path(spec)))
    spec_json = {"path": spec, "ok": not spec_findings, "forms": forms, "findings": spec_findings}
    out: list[str] = [f"{spec}: header ok" if not spec_findings else f"{spec}: header failed"]
    err: list[str] = [f"{spec}: error: {f}" for f in spec_findings]
    if spec_findings:
        err.append(f"{spec}: {len(spec_findings)} finding(s)")
    if args.header_only:
        code = FINDINGS if spec_findings else OK
        if args.json:
            sys.stdout.write(json.dumps({"ok": code == OK, "spec": spec_json}, indent=2) + "\n")
            return code
        sys.stdout.write("\n".join(out) + "\n")
        if err:
            sys.stderr.write("\n".join(err) + "\n")
        return code
    if not args.json:  # so a config or flag error below does not hide the header findings
        sys.stdout.write("\n".join(out) + "\n")
        if err:
            sys.stderr.write("\n".join(err) + "\n")
        sys.stdout.flush()
        sys.stderr.flush()
        out, err = [], []

    path = resolve_config(args.config)
    data = load_valid(path)
    facts = parse_facts(data, args.fact)
    stage = args.stage if args.stage is not None else "review"
    stage_ids = [s["id"] for s in data["stages"]]
    if stage not in stage_ids:
        raise FactoryError(f"--stage {stage}: not a stage ({', '.join(stage_ids)})")
    inputs = unique_map(args.input, "--input", lambda value, what: value)
    check_ids = [c["id"] for c in data.get("checks") or []]
    for cid in inputs:
        if cid not in check_ids:
            raise FactoryError(f"--input {cid}: not a check id ({', '.join(check_ids) or 'none'})")
    rows, lines, errors, warnings = preflight_checks(
        data, stage, facts, inputs, args.files, spec, not spec_findings)
    out += lines
    err += [f"{path}: warning: {w}" for w in warnings]
    err += [f"{path}: error: {e}" for e in errors]
    code = OK
    if errors:
        err.append(f"{path}: {len(errors)} finding(s)")
        code = FINDINGS
    elif args.strict and warnings:
        err.append(f"{path}: {len(warnings)} warning(s) with --strict")
        code = FINDINGS
    if spec_findings:
        code = FINDINGS
    if code == OK:
        out.append(f"preflight: ok ({len(rows)} checks at {stage}, {len(warnings)} warning(s))")
    if args.json:
        payload = {"ok": code == OK, "spec": spec_json, "stage": stage, "checks": rows, "warnings": warnings}
        sys.stdout.write(json.dumps(payload, indent=2) + "\n")
        return code
    if out:
        sys.stdout.write("\n".join(out) + "\n")
    if err:
        sys.stderr.write("\n".join(err) + "\n")
    return code


