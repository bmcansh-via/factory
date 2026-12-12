"""migrate subcommand: version 1 to version 2, preserving comments and layout."""
from __future__ import annotations

import difflib
import re
import sys
from pathlib import Path

from .common import Doc, FINDINGS, FactoryError, OK, load_config, pairs, resolve_config, yaml
from .validate import check_config, read_text

# --------------------------------------------------------------------------
# migrate: version 1 to version 2, line by line so comments and layout stay
# --------------------------------------------------------------------------


class MigrateError(FactoryError):
    def __init__(self, message: str):
        super().__init__(message, FINDINGS)


def _last_line(node) -> int:
    """0-based line of the last character a node holds."""
    if isinstance(node, yaml.ScalarNode):
        end = node.end_mark
        line = end.line - 1 if end.column == 0 and end.line > node.start_mark.line else end.line
        return line
    if node.flow_style:
        return node.end_mark.line
    children = node.value if isinstance(node, yaml.SequenceNode) else [n for pair in node.value for n in pair]
    return max([node.start_mark.line] + [_last_line(c) for c in children])


def _pairs(node) -> dict:
    return {k.value: (k, v) for k, v in node.value}


def _blank(line: str) -> bool:
    return not line.strip()


def _comment(line: str) -> bool:
    return line.lstrip().startswith("#")


def _v2_in_memory(data: dict) -> dict:
    """What migrate's output must parse to: the same content, gates under their stages."""
    out = {k: v for k, v in data.items() if k != "gates"}
    out["version"] = 2
    stages = []
    for s in data["stages"]:
        s = dict(s)
        if s.get("name") == s["id"]:
            del s["name"]
        own = [
            {k: v for k, v in g.items() if k != "stage" and not (k == "approver" and v == "human")}
            for g in data.get("gates") or [] if g["stage"] == s["id"]
        ]
        if own:
            s["gates"] = own
        stages.append(s)
    out["stages"] = stages
    return out


def _need(pairs: dict, key: str, node, what: str):
    """The (key, value) nodes of a key written out in a mapping; refuse one that comes from a merge key."""
    if key not in pairs:
        raise MigrateError(f"line {node.start_mark.line + 1}: {what} takes {key!r} from a merge key; write the key out first")
    return pairs[key]


def migrate_text(text: str, data: dict) -> str:
    """Return the version 2 text of a valid version 1 file."""
    lines = text.split("\n")
    root = yaml.compose(text, Loader=yaml.SafeLoader)
    top = _pairs(root)
    drop: set[int] = set()
    replace: dict[int, str] = {}
    insert: dict[int, list[str]] = {}

    def drop_key(item, key_node, value_node):
        """Drop a key's lines from a block mapping; a dropped dash moves to the next kept line."""
        first, last = key_node.start_mark.line, _last_line(value_node)
        drop.update(range(first, last + 1))
        if first == item.start_mark.line and lines[first].lstrip().startswith("-"):
            dash_col = len(lines[first]) - len(lines[first].lstrip())
            for i in range(last + 1, _last_line(item) + 1):
                if i not in drop and not _blank(lines[i]) and not _comment(lines[i]):
                    line = replace.get(i, lines[i])
                    replace[i] = line[:dash_col] + "- " + line[dash_col + 2:]
                    break

    # 1. the version line
    vnode = _need(top, "version", root, "the file")[1]
    line = lines[vnode.start_mark.line]
    replace[vnode.start_mark.line] = line[:vnode.start_mark.column] + "2" + line[vnode.end_mark.column:]

    # 4. a stage's name line when it equals the id
    stage_nodes = {}
    for item in _need(top, "stages", root, "the file")[1].value:
        pairs = _pairs(item)
        sid = _need(pairs, "id", item, "a stage")[1].value
        stage_nodes[sid] = item
        name = pairs.get("name")
        if not item.flow_style and name and name[1].value == sid:
            drop_key(item, *name)

    # 2, 3, 5. move each gate under its stage
    if "gates" in top:
        key, seq = top["gates"]
        header = key.start_mark.line
        if seq.flow_style and seq.value:
            raise MigrateError(f"line {header + 1}: gates is a flow sequence; write it in block style first")
        if not re.match(r"^gates:\s*(#.*)?$", lines[header]) and not seq.flow_style:
            raise MigrateError(f"line {header + 1}: gates is not a top-level block key")
        end = header
        start = header + 1
        moved: dict[str, list[str]] = {}
        for item in seq.value:
            pairs = _pairs(item)
            gid = pairs["id"][1].value if "id" in pairs else "?"
            if item.flow_style:
                raise MigrateError(f"line {item.start_mark.line + 1}: gate {gid!r} is a flow mapping; write it in block style first")
            sid = _need(pairs, "stage", item, f"gate {gid!r}")[1].value
            target = stage_nodes[sid]
            if target.flow_style:
                raise MigrateError(f"line {target.start_mark.line + 1}: stage {sid!r} is a flow mapping; write it in block style first")
            first, last = item.start_mark.line, _last_line(item)
            if not lines[first].lstrip().startswith("-"):
                raise MigrateError(f"line {first + 1}: gate {gid!r} has its dash on a line of its own; move its first key onto the dash line first")
            gone = [k.value == "stage" or (k.value == "approver" and v.value == "human") for k, v in item.value[:2]]
            if len(gone) == 2 and all(gone):
                raise MigrateError(f"line {first + 1}: gate {gid!r} starts with the two keys migrate drops (stage, approver: human); move another key to the top first")
            # comment lines above the gate move with it; blank lines between gates go
            body = [i for i in range(start, first) if _comment(lines[i])] + list(range(first, last + 1))
            for k, v in item.value:
                if k.value == "stage" or (k.value == "approver" and v.value == "human"):
                    drop_key(item, k, v)
            key_col = _pairs(target)["id"][0].start_mark.column
            dash_col = len(lines[first]) - len(lines[first].lstrip())
            shift = key_col + 2 - dash_col
            out = moved.setdefault(sid, [])
            for i in body:
                if i in drop:
                    continue
                text_i = replace.get(i, lines[i])
                if _blank(text_i):
                    out.append("")
                elif shift >= 0:
                    out.append(" " * shift + text_i)
                elif text_i[:-shift].strip():
                    raise MigrateError(f"line {i + 1}: cannot indent gate {gid!r} under stage {sid!r}")
                else:
                    out.append(text_i[-shift:])
            drop.update(range(start, last + 1))
            start, end = last + 1, last
        if not seq.value:  # `gates: []`, possibly split over lines
            end = seq.end_mark.line
        drop.update(range(header, end + 1))
        if end + 1 < len(lines) and _blank(lines[end + 1]):
            drop.add(end + 1)
        for sid, glines in moved.items():
            target = stage_nodes[sid]
            key_col = _pairs(target)["id"][0].start_mark.column
            insert[_last_line(target)] = [" " * key_col + "gates:"] + glines

    out: list[str] = []
    for i, line in enumerate(lines):
        if i not in drop:
            out.append(replace.get(i, line))
        out += insert.get(i, [])
    new = "\n".join(out)
    if text.endswith("\n") and not new.endswith("\n"):
        new += "\n"
    return new


def cmd_migrate(args) -> int:
    path = resolve_config(args.path)
    data = load_config(path)  # exits 2 on parse, 3 on version
    text = read_text(path)
    if data.get("version") == 2:
        report = check_config(data, None)
        if report.errors:
            for e in report.errors:
                sys.stderr.write(f"{path}: error: {e}\n")
            hint = "; to move top-level gates, set version: 1 and run factory migrate again" if "gates" in data else ""
            raise MigrateError(f"{path} is already version 2 and does not validate{hint}")
        sys.stderr.write(f"{path}: already version 2, nothing to do\n")
        if not args.write and not args.check:
            sys.stdout.write(text)
        return OK
    report = check_config(data, None)
    if report.errors:
        for e in report.errors:
            sys.stderr.write(f"{path}: error: {e}\n")
        raise MigrateError(f"{path} does not validate; fix it before migrating")
    new = migrate_text(text, data)
    try:
        after = Doc(yaml.safe_load(new))
    except yaml.YAMLError as exc:
        sys.stderr.write(f"{path}: migrated text: error: {exc}\n")
        raise MigrateError(f"{path}: the migrated text does not parse; file left unchanged") from exc
    after.duplicates = []
    report = check_config(after, None)
    if report.errors:
        for e in report.errors:
            sys.stderr.write(f"{path}: migrated text: error: {e}\n")
        raise MigrateError(f"{path}: the migrated text does not validate as version 2; file left unchanged")
    if dict(after) != _v2_in_memory(data):
        raise MigrateError(f"{path}: the migrated text does not hold the same content; file left unchanged")
    diff = [l for l in difflib.unified_diff(text.split("\n"), new.split("\n"), lineterm="", n=0) if not l.startswith(("---", "+++", "@@"))]
    added = sum(l.startswith("+") for l in diff)
    removed = sum(l.startswith("-") for l in diff)
    summary = f"{path}: version 1 to 2 (+{added} −{removed} lines)"
    if args.check:
        sys.stderr.write(f"{summary}; run factory migrate --write\n")
        return FINDINGS
    if args.write:
        try:
            path.write_text(new, encoding="utf-8")
        except OSError as exc:
            raise FactoryError(f"cannot write {path}: {exc.strerror}") from exc
        print(summary)
        return OK
    sys.stdout.write(new)
    return OK


