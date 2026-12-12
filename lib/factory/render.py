"""render and check-doc subcommands."""
from __future__ import annotations

import difflib
import re
import sys
from pathlib import Path

from .common import FINDINGS, FactoryError, OK, USAGE, resolve_config
from .validate import gates_of, load_valid, read_text, stage_map

# --------------------------------------------------------------------------
# render and check-doc
# --------------------------------------------------------------------------

BLOCK_IDS = ("stages", "asks", "triggers", "skip", "review-gate", "gates", "loops")
OPEN_RE = re.compile(r"^<!-- factory:([a-z][a-z-]*) -->$")
CLOSE_RE = re.compile(r"^<!-- /factory:([a-z][a-z-]*) -->$")


def _verbatim(text: str) -> str:
    return text.rstrip("\n")


def _lines(items) -> list[str]:
    joined = "\n".join(items)
    return joined.split("\n") if joined else []


def _count(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def loop_lines(data: dict, kept: list[str] | None = None) -> list[str]:
    """One line per on_fail edge, in stage order; with `kept`, only edges whose
    two stages are both in that list, in its order."""
    stages = stage_map(data)
    strikes = data["limits"]["two_strikes"]
    bound = f"two strikes: {_count(strikes['attempts'], 'attempt')}, {_count(strikes['rescopes'], 'rescope')}"
    ids = kept if kept is not None else [s["id"] for s in data["stages"]]
    return [
        f"{stages[sid]['name']} fails → {stages[stages[sid]['on_fail']]['name']} ({bound})"
        for sid in ids
        if "on_fail" in stages[sid] and (kept is None or stages[sid]["on_fail"] in kept)
    ]


def render_block(block: str, data: dict) -> list[str]:
    stages = stage_map(data)
    if block == "stages":
        rows = ["| Stage | Does | Owner |", "|---|---|---|"]
        rows += [f"| {s['name']} | {_verbatim(s['does'])} | {_verbatim(s['owner'])} |" for s in data["stages"]]
        return rows
    if block == "asks":
        rows = ["| Ask | Goes to |", "|---|---|"]
        for a in data["asks"]:
            goes = a.get("goes_to_text") or stages[a["to"]]["name"]
            rows.append(f"| {_verbatim(a['text'])} | {_verbatim(goes)} |")
        return rows
    if block == "triggers":
        rows = ["| Trigger | Next stage |", "|---|---|"]
        rows += [f"| {_verbatim(t['text'])} | {_verbatim(t['next_text'])} |" for t in data["triggers"]]
        return rows
    if block == "skip":
        return _lines(f"- **{stages[r['stage']]['name']}** {_verbatim(r['text'])}" for r in data["skip"])
    if block == "review-gate":
        return _lines(f"- {_verbatim(c['text'])}" for c in data["checks"] if c["stage"] == "review")
    if block == "gates":
        return _lines(f"- {_verbatim(g['text'])}" for g in gates_of(data))
    if block == "loops":
        return [f"- {line}" for line in loop_lines(data)]
    raise FactoryError(f"unknown block {block!r}", USAGE)


def find_blocks(lines: list[str], doc: str) -> list[tuple[str, int, int]]:
    """Return (block id, open line index, close line index) for each marker pair."""
    found: list[tuple[str, int, int]] = []
    current: tuple[str, int] | None = None
    for i, line in enumerate(lines):
        m_open, m_close = OPEN_RE.match(line), CLOSE_RE.match(line)
        if m_open:
            if current:
                raise FactoryError(f"{doc}:{i + 1}: marker {m_open.group(1)!r} opens inside {current[0]!r}", FINDINGS)
            if m_open.group(1) not in BLOCK_IDS:
                raise FactoryError(f"{doc}:{i + 1}: unknown block {m_open.group(1)!r}", FINDINGS)
            if any(b[0] == m_open.group(1) for b in found):
                raise FactoryError(f"{doc}:{i + 1}: block {m_open.group(1)!r} appears twice", FINDINGS)
            current = (m_open.group(1), i)
        elif m_close:
            if not current or current[0] != m_close.group(1):
                raise FactoryError(f"{doc}:{i + 1}: closing marker {m_close.group(1)!r} has no matching opener", FINDINGS)
            found.append((current[0], current[1], i))
            current = None
    if current:
        raise FactoryError(f"{doc}:{current[1] + 1}: block {current[0]!r} is never closed", FINDINGS)
    return found


def block_diffs(doc: str, text: str, data: dict) -> tuple[list[str], list[tuple[str, int, int, list[str]]]]:
    """Compare each marked block with its rendering. Returns (diff text lines, changes)."""
    lines = text.split("\n")
    out: list[str] = []
    changes = []
    for block, start, end in find_blocks(lines, doc):
        have = lines[start + 1:end]
        want = render_block(block, data)
        if have != want:
            changes.append((block, start, end, want))
            out.append(f"block {block}: differs from factory.yml")
            out += list(
                difflib.unified_diff(have, want, f"{doc} (block {block})", "rendered from factory.yml", lineterm="")
            )
    return out, changes


def doc_arg(args, data: dict) -> str:
    """The doc argument, or render.doc from the config (relative to the current directory)."""
    doc = args.doc or (data.get("render") or {}).get("doc")
    if not doc:
        raise FactoryError(f"{args.cmd}: no DOC given and render.doc is not set")
    return doc


def cmd_render(args) -> int:
    data = load_valid(resolve_config(args.config))
    args.doc = doc_arg(args, data)
    doc = Path(args.doc)
    text = read_text(doc)
    lines = text.split("\n")
    if not find_blocks(lines, args.doc):
        sys.stderr.write(f"factory: {args.doc} has no <!-- factory:ID --> markers\n")
        return FINDINGS
    diff, changes = block_diffs(args.doc, text, data)
    if args.check:
        if diff:
            sys.stdout.write("\n".join(diff) + "\n")
            return FINDINGS
        print(f"{args.doc}: marked blocks match factory.yml")
        return OK
    # --write: replace from the bottom up so earlier indexes stay valid
    for block, start, end, want in sorted(changes, key=lambda c: -c[1]):
        lines[start + 1:end] = want
    if changes:
        try:
            doc.write_text("\n".join(lines), encoding="utf-8")
        except OSError as exc:
            raise FactoryError(f"cannot write {doc}: {exc.strerror}") from exc
        print(f"{args.doc}: rewrote {len(changes)} block(s): {', '.join(c[0] for c in sorted(changes, key=lambda c: c[1]))}")
    else:
        print(f"{args.doc}: unchanged")
    return OK


# -- extraction from a hand-written doc --------------------------------------


def _section(lines: list[str], *headings: str) -> tuple[int, list[str]]:
    for i, line in enumerate(lines):
        if line.strip() in headings:
            j = i + 1
            while j < len(lines) and not lines[j].startswith("## "):
                j += 1
            return i + 1, lines[i + 1:j]
    return 0, []


def _first_cells(lines: list[str], start: int, header: str) -> list[tuple[str, int]]:
    """First column of the first table whose header's first cell is `header`."""
    i = 0
    while i < len(lines):
        row = lines[i].strip()
        if row.startswith("|") and row[1:].split("|", 1)[0].strip() == header:
            cells = []
            j = i + 2  # skip the separator row
            while j < len(lines) and lines[j].strip().startswith("|"):
                cells.append((lines[j].strip()[1:].split("|", 1)[0].strip(), start + j + 1))
                j += 1
            return cells
        i += 1
    return []


def _compare(label: str, doc: str, doc_items: list[tuple[str, int]], yml_items: list[str], noun: str, out: list[str]) -> bool:
    names = [n for n, _ in doc_items]
    if names == yml_items:
        out.append(f"{label}: ok ({len(names)})")
        return True
    out.append(f"{label}: {doc} {len(names)}, factory.yml {len(yml_items)}")
    for name, line in doc_items:
        if name not in yml_items:
            out.append(f"- {name}  {doc}:{line}, missing from factory.yml")
    for name in yml_items:
        if name not in names:
            out.append(f"- {name}  factory.yml, missing from {doc}")
    if sorted(names) == sorted(yml_items):
        out.append(f"- {noun} are the same but in a different order")
    return False


def outside_checks(doc: str, lines: list[str], data: dict, out: list[str], count_gates: bool = True) -> bool:
    ok = True
    if count_gates:  # a marked gates block is compared as text instead
        start, body = _section(lines, "## Human checkpoints", "## Human gates")
        bullets = [b for b in body if b.startswith("- ")]
        gates = gates_of(data)
        if len(bullets) == len(gates):
            out.append(f"gates: ok ({len(bullets)})")
        else:
            ok = False
            out.append(f"gates: {doc} {len(bullets)} bullets, factory.yml {len(gates)} gates")
    hotspots = data.get("hotspots") or []
    paragraph = ""
    for i, line in enumerate(lines):
        if line.startswith("**Hotspots**"):
            j = i
            while j < len(lines) and lines[j].strip():
                j += 1
            paragraph = " ".join(" ".join(lines[i:j]).split())
            break
    missing = [h["name"] for h in hotspots if " ".join(h["name"].split()) not in paragraph]
    if not paragraph and hotspots:
        ok = False
        out.append("hotspots: no **Hotspots** paragraph found")
    elif missing:
        ok = False
        out += [f'hotspots: "{m}" not found in the Hotspots paragraph' for m in missing]
    else:
        out.append(f"hotspots: ok ({len(hotspots)})")
    return ok


def cmd_check_doc(args) -> int:
    data = load_valid(resolve_config(args.config))
    args.doc = doc_arg(args, data)
    text = read_text(Path(args.doc))
    lines = text.split("\n")
    out: list[str] = []
    ok = True
    count_gates = True
    if args.unmarked:
        stages = stage_map(data)
        s_start, s_body = _section(lines, "## Stages")
        ok &= _compare("stages", args.doc, _first_cells(s_body, s_start, "Stage"), [s["name"] for s in data["stages"]], "stages", out)
        ok &= _compare("asks", args.doc, _first_cells(lines, 0, "Ask"), [a["text"].strip() for a in data["asks"]], "asks", out)
        ok &= _compare("triggers", args.doc, _first_cells(lines, 0, "Trigger"), [t["text"].strip() for t in data["triggers"]], "triggers", out)
        k_start, k_body = _section(lines, "## Skip rules")
        skip_names = [
            (m.group(1), k_start + i + 1)
            for i, l in enumerate(k_body)
            if (m := re.match(r"^- \*\*(.+?)\*\*", l))
        ]
        ok &= _compare("skip", args.doc, skip_names, [stages[r["stage"]]["name"] for r in data["skip"]], "skip rules", out)
    else:
        if not find_blocks(lines, args.doc):
            sys.stderr.write(f"factory: {args.doc} has no <!-- factory:ID --> markers; use --unmarked to check a doc before adding them\n")
            return FINDINGS
        present = {b[0] for b in find_blocks(lines, args.doc)}
        count_gates = "gates" not in present
        missing = [b for b in data.get("render", {}).get("blocks", []) if b not in present]
        for b in missing:
            out.append(f"{args.doc}: block {b}: declared in render.blocks but has no marker pair")
        diff, _ = block_diffs(args.doc, text, data)
        if diff or missing:
            ok = False
            out += diff
        else:
            out.append("blocks: ok")
    ok &= outside_checks(args.doc, lines, data, out, count_gates)
    sys.stdout.write("\n".join(out) + "\n")
    return OK if ok else FINDINGS


