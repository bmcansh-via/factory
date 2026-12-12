"""Factory path globs, git runner, and dead-glob checks."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

from .common import FactoryError

if TYPE_CHECKING:
    from .validate import Report

# --------------------------------------------------------------------------
# Path globs, and derive: facts raised by the paths a diff changed
# --------------------------------------------------------------------------


_STAR, _ANY = ("*",), ("?",)  # tokens; a literal is ("c", ch), a class ("[", negate, ranges)
_DSTAR = "**"


def _glob_class(glob: str, i: int) -> tuple[tuple | None, int]:
    """The class that opens at glob[i] == '[': its token and the index after it,
    or None when the bracket never closes, so the '[' is literal."""
    j = i + 1
    negate = j < len(glob) and glob[j] == "!"
    if negate:
        j += 1
    start = j
    if j < len(glob) and glob[j] == "]":  # a ']' first is a member
        j += 1
    while j < len(glob) and glob[j] != "]":
        j += 1
    if j >= len(glob):
        return None, i + 1
    body, ranges, k = glob[start:j], [], 0
    while k < len(body):
        if k + 2 < len(body) and body[k + 1] == "-":
            if body[k] <= body[k + 2]:  # a reversed range adds nothing
                ranges.append((body[k], body[k + 2]))
            k += 3
        else:
            ranges.append((body[k], body[k]))
            k += 1
    return ("[", negate, tuple(ranges)), j + 1


def _glob_tokens(seg: str) -> list[tuple]:
    out, i = [], 0
    while i < len(seg):
        c = seg[i]
        if c == "*":
            while i < len(seg) and seg[i] == "*":  # '**' inside a segment is '*'
                i += 1
            out.append(_STAR)
            continue
        if c == "?":
            out.append(_ANY)
        elif c == "[":
            cls, nxt = _glob_class(seg, i)
            if cls is not None:
                out.append(cls)
                i = nxt
                continue
            out.append(("c", c))
        else:
            out.append(("c", c))
        i += 1
    return out


def _token_matches(tok: tuple, ch: str) -> bool:
    if tok is _ANY:
        return ch != "/"
    if tok[0] == "c":
        return tok[1] == ch
    inside = any(lo <= ch <= hi for lo, hi in tok[2])
    return ch != "/" and inside != tok[1]  # a class never matches '/'


def _segment_match(tokens: list[tuple], text: str) -> bool:
    """One glob segment against one path segment. Two pointers, going back only
    to the last '*': O(len(tokens) * len(text)), with no backtracking blow-up."""
    t = s = 0
    star, mark = -1, 0
    while s < len(text):
        if t < len(tokens) and tokens[t] is _STAR:
            star, mark = t, s
            t += 1
        elif t < len(tokens) and _token_matches(tokens[t], text[s]):
            t += 1
            s += 1
        elif star >= 0:
            t, mark = star + 1, mark + 1
            s = mark
        else:
            return False
    while t < len(tokens) and tokens[t] is _STAR:
        t += 1
    return t == len(tokens)


class Glob:
    """A compiled factory path glob: per segment, '**' or a token list."""

    def __init__(self, segs: list):
        self.segs = segs

    def match(self, path: str) -> bool:
        """Walks the glob a segment at a time, keeping the set of path positions
        reached, so each '**' costs one pass over the path, not a backtrack."""
        parts = _strip_dot_slash(path).split("/")
        reach = [0]
        last = len(self.segs) - 1
        for n, seg in enumerate(self.segs):
            if seg is _DSTAR and n == last:
                # '.+' after the '/' before it: whatever is left, if it is not empty
                return any(p < len(parts) - 1 or (p == len(parts) - 1 and parts[p]) for p in reach)
            if seg is _DSTAR:
                # zero or more non-empty segments, each followed by a '/'
                out, seen = [], set()
                for p in reach:
                    while p not in seen:
                        seen.add(p)
                        out.append(p)
                        if p >= len(parts) - 1 or not parts[p]:
                            break
                        p += 1
                reach = sorted(out)
            else:
                reach = [p + 1 for p in reach if p < len(parts) and _segment_match(seg, parts[p])]
            if not reach:
                return False
        return len(parts) in reach

    def may_reach_under(self, directory: str) -> bool:
        """Whether some file under `directory` (root-relative) could match: the
        glob's leading segments fit the directory and segments are left over."""
        parts = [p for p in directory.split("/") if p not in ("", ".")]
        reach = {0}
        for seg in self.segs:
            if len(parts) in reach or seg is _DSTAR:
                return True
            reach = {p + 1 for p in reach if p < len(parts) and _segment_match(seg, parts[p])}
            if not reach:
                return False
        return False


def _strip_dot_slash(text: str) -> str:
    while text.startswith("./"):
        text = text[2:]
    return text


def glob_compile(glob: str) -> Glob | None:
    """A factory path glob, compiled; None when it can match nothing (a leading
    '/', a '..' segment). No glob is an error."""
    glob = _strip_dot_slash(glob)
    if not glob or glob.startswith("/"):
        return None
    if glob.endswith("/"):
        glob += "**"
    segs = glob.split("/")
    if ".." in segs:
        return None
    segs = [seg for n, seg in enumerate(segs) if not (seg == "**" and n and segs[n - 1] == "**")]  # '**/**' is '**'
    return Glob([_DSTAR if seg == "**" else _glob_tokens(seg) for seg in segs])


def glob_match(glob: str, path: str) -> bool:
    g = glob_compile(glob)
    return g is not None and g.match(path)


def glob_homes(data: dict):
    """(where, glob, home) for every glob a config holds, where `home` is
    ("hotspots", platform), ("platforms", platform) or ("fact", name). x- keys are skipped."""
    for i, h in enumerate(data.get("hotspots") or []):
        if not isinstance(h, dict) or not isinstance(h.get("paths"), dict):
            continue
        for p, globs in h["paths"].items():
            if str(p).startswith("x-") or not isinstance(globs, list):
                continue
            for j, g in enumerate(globs):
                yield f"hotspots[{i}].paths.{p}[{j}]", g, ("hotspots", p)
    plats = (data.get("platforms") or {}) if isinstance(data.get("platforms"), dict) else {}
    for p, globs in (plats.get("paths") or {}).items():
        if str(p).startswith("x-") or not isinstance(globs, list):
            continue
        for j, g in enumerate(globs):
            yield f"platforms.paths.{p}[{j}]", g, ("platforms", p)
    for name, spec in (data.get("facts") or {}).items():
        rule = spec.get("derive") if isinstance(spec, dict) else None
        if isinstance(rule, dict) and isinstance(rule.get("paths"), list):
            for j, g in enumerate(rule["paths"]):
                yield f"facts.{name}.derive.paths[{j}]", g, ("fact", name)


def repo_rel(path) -> str | None:
    """A repos[].path as a root-relative POSIX path ('.' for the root), or None
    when it is absolute or climbs out with '..'."""
    text = str(path or "").strip()
    parts = [s for s in text.split("/") if s not in ("", ".")]
    if text.startswith("/") or ".." in parts:
        return None
    return "/".join(parts) or "."


def _under(path: str, base: str) -> bool:
    return base == "." or path == base or path.startswith(base + "/")


def _repo_unread(repo: dict) -> str | None:
    if repo.get("kind") == "secret":
        return "kind: secret"
    if repo.get("never") == "read":
        return "never: read"
    return None


GIT_TIMEOUT = 60  # seconds one git command may take
# Variables that point git at one repo; a caller's would override the -C directory.
GIT_REPO_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_PREFIX", "GIT_NAMESPACE",
                "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")


def _git(argv: list[str]):
    """Run git with an argv list, without the caller's repo variables; None
    when git cannot be started."""
    env = {k: v for k, v in os.environ.items() if k not in GIT_REPO_ENV}
    try:
        return subprocess.run(["git", *argv], capture_output=True, stdin=subprocess.DEVNULL, env=env,
                              timeout=GIT_TIMEOUT)
    except subprocess.TimeoutExpired as exc:
        raise FactoryError(f"git {' '.join(argv)}: no answer in {GIT_TIMEOUT}s; stopped") from exc
    except OSError:
        return None


def _walk_files(top: Path, skip: set[str], unreadable: list[tuple[str, str]]) -> list[str]:
    """Every regular file under `top`, relative to it, not entering .git or a
    directory in `skip` (relative paths of other repos). A directory the walk
    cannot list goes in `unreadable` as (path, reason)."""
    out: list[str] = []

    def failed(err: OSError) -> None:
        unreadable.append((os.fsdecode(err.filename or top), err.strerror or str(err)))

    for here, dirs, names in os.walk(top, onerror=failed):
        rel = os.path.relpath(here, top)
        rel = "" if rel == "." else rel.replace(os.sep, "/") + "/"
        dirs[:] = sorted(d for d in dirs if d != ".git" and rel + d not in skip)
        for name in sorted(names):
            full = os.path.join(here, name)
            if os.path.isfile(full) and not os.path.islink(full):
                out.append(rel + name)
    return out


def _tree_files(top: Path, skip: set[str], unreadable: list[tuple[str, str]]) -> list[str]:
    """`git ls-files` when `top` is in a work tree (tracked files only), otherwise a walk."""
    proc = _git(["-C", str(top), "ls-files", "-z"])
    if proc is not None and proc.returncode == 0:
        return [os.fsdecode(n) for n in proc.stdout.split(b"\0") if n]
    return _walk_files(top, skip, unreadable)


def _is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def glob_dead_checks(data: dict, report: Report, root: Path) -> None:
    """[glob-dead]: a glob that matches no file of the repos under the root."""
    homes = [(where, glob) for where, glob, _ in glob_homes(data)]
    if not homes:
        return
    if not _is_dir(root):
        report.note(f"--root {root} is not a directory; {len(homes)} glob(s) not checked")
        return
    listed: dict[str, dict] = {}
    blocked: dict[str, tuple[dict, str]] = {}
    for r in data.get("repos") or []:
        rel = repo_rel(r.get("path")) if isinstance(r, dict) else None
        if rel is None:
            continue
        unread = _repo_unread(r)
        if unread:
            blocked.setdefault(rel, (r, f"is not read ({unread})"))
        else:
            listed.setdefault(rel, r)
    for rel in blocked:
        listed.pop(rel, None)
    every = set(listed) | set(blocked)
    files: set[str] = set()
    unreadable: list[tuple[str, str]] = []
    for rel, r in listed.items():
        top = root if rel == "." else root / rel
        if not _is_dir(top):
            blocked[rel] = (r, f"is not under {root}")
            continue
        nested = {o for o in every if o != rel and _under(o, rel)}
        inner = {o if rel == "." else o[len(rel) + 1:] for o in nested}
        for f in _tree_files(top, inner, unreadable):
            full = f if rel == "." else f"{rel}/{f}"
            if not any(_under(full, o) for o in nested):
                files.add(full)
    order = [repo_rel(r.get("path")) for r in data.get("repos") or [] if isinstance(r, dict)]
    owners = sorted(blocked, key=lambda rel: -len(rel.split("/")) if rel != "." else 0)
    unchecked: dict[str, int] = {}
    unlisted = [0] * len(unreadable)
    for where, glob in homes:
        g = glob_compile(glob)
        if g is not None and any(g.match(f) for f in files):
            continue
        segs = _strip_dot_slash(glob).split("/")
        owner = next((o for o in owners if o == "." or segs[: len(o.split("/"))] == o.split("/")), None)
        if owner is not None:
            unchecked[owner] = unchecked.get(owner, 0) + 1
            continue
        hidden = [n for n, (path, _) in enumerate(unreadable)
                  if g is not None and g.may_reach_under(os.path.relpath(path, root).replace(os.sep, "/"))]
        if hidden:
            unlisted[hidden[0]] += 1
            continue
        report.warn(where, f"[glob-dead] {glob} matches no file under {root}")
    for rel in sorted(unchecked, key=order.index):
        repo, why = blocked[rel]
        report.note(f"repo {repo.get('id')} ({repo.get('path')}) {why}; {unchecked[rel]} glob(s) not checked")
    for (path, why), count in zip(unreadable, unlisted):
        if count:
            report.note(f"cannot read {path} ({why}); {count} glob(s) not checked")


