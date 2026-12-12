"""derive subcommand: facts raised by changed file paths."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from .common import FactoryError, OK, resolve_config, unique_map
from .globs import _git, _is_dir, _repo_unread, _strip_dot_slash, _under, glob_compile, glob_homes, repo_rel
from .plan import parse_facts
from .validate import load_valid

def _changed_since(top: Path, ref: str) -> list[str]:
    proc = _git(["-C", str(top), "diff", "--relative", "--name-only", "-z", "--no-renames", "--no-color",
                 f"{ref}...HEAD", "--"])
    if proc is None:
        raise FactoryError("derive: cannot run git; is it installed?")
    if proc.returncode:
        text = os.fsdecode(proc.stderr)
        if "not a git repository" in text.lower():
            raise FactoryError(f"derive: {top} is not in a git work tree")
        msg = next((line.strip() for line in text.splitlines() if line.strip()), f"exit {proc.returncode}")
        raise FactoryError(f"derive: git diff {ref}...HEAD in {top} failed: {msg}")
    return [os.fsdecode(n) for n in proc.stdout.split(b"\0") if n]


def _check_ref(ref: str, flag: str) -> None:
    if not ref or ref.startswith("-"):
        raise FactoryError(f"{flag}: {ref!r} is not a ref; a ref cannot be empty or start with '-'")


def _derive_root(arg: str | None) -> Path:
    try:
        root = Path(arg) if arg is not None else Path.cwd()
        ok = root.is_dir()
    except OSError as exc:
        raise FactoryError(f"--root {arg or '.'}: {exc.strerror}") from exc
    if not ok:
        raise FactoryError(f"--root {root}: not a directory")
    return root


def _read_file_list(arg: str) -> list[str]:
    """The --files list: NUL-separated when the input holds a NUL (git diff -z),
    else one path per line. Each entry is normalised ('a//b', 'a/./b' are 'a/b')."""
    if arg == "-":
        name, stream = "stdin", getattr(sys.stdin, "buffer", None)
        if stream is None:
            raise FactoryError("--files -: stdin is closed")
        try:
            raw = stream.read()
        except OSError as exc:
            raise FactoryError(f"--files -: cannot read stdin: {exc.strerror}") from exc
    else:
        name = arg
        try:
            raw = Path(arg).read_bytes()
        except OSError as exc:
            raise FactoryError(f"--files: cannot read {arg}: {exc.strerror}") from exc
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise FactoryError(f"--files: cannot read {name}: not valid UTF-8 ({exc.reason})") from exc
    text = text.removeprefix("﻿")
    nul = "\0" in text
    entries = text.split("\0") if nul else text.split("\n")
    what = "entry" if nul else "line"
    out = []
    for n, entry in enumerate(entries, 1):
        if not nul:
            entry = entry.rstrip("\r")
        if not entry:
            continue
        segs = entry.split("/")
        if entry.startswith("/") or ".." in segs:
            raise FactoryError(f"--files {name} {what} {n}: {entry} is outside the root")
        if not nul and any(s.startswith('"') for s in segs):
            # git C-quotes a name with a quote, a newline or a non-ASCII byte unless -z is given;
            # the quoted text matches no glob, so the list would fail open.
            raise FactoryError(f"--files {name} {what} {n}: {entry} is quoted by git; "
                               "list the files with git diff --name-only -z")
        path = "/".join(s for s in segs if s not in ("", "."))
        if not path:
            raise FactoryError(f"--files {name} {what} {n}: {entry} names no file")
        out.append(path)
    return out


def changed_files(args, data: dict) -> list[str]:
    if args.files is not None:
        return _read_file_list(args.files)
    repos = [r for r in data.get("repos") or [] if isinstance(r, dict)]
    unread = [rel for r in repos if _repo_unread(r) and (rel := repo_rel(r.get("path"))) not in (None, ".")]
    # A path under a secret or never-read repo is neither listed, counted nor matched,
    # the way validate --root does not list those repos.
    return [f for f in _git_changed_files(args, repos) if not any(_under(f, rel) for rel in unread)]


def _git_changed_files(args, repos: list[dict]) -> list[str]:
    root = _derive_root(args.root)
    if args.base is not None:
        _check_ref(args.base, "--base")
        for r in repos:
            unread = _repo_unread(r)
            if unread and repo_rel(r.get("path")) == ".":
                raise FactoryError(f"--base: repo {r.get('id')} at the root is {unread}; derive does not read it")
        return _changed_since(root, args.base)
    by_id = {r.get("id"): r for r in repos}
    out: list[str] = []
    for rid, ref in unique_map(args.repo, "--repo", lambda value, what: value).items():
        _check_ref(ref, f"--repo {rid}")
        repo = by_id.get(rid)
        if repo is None:
            raise FactoryError(f"--repo {rid}: not a repo id ({', '.join(map(str, by_id)) or 'none'})")
        unread = _repo_unread(repo)
        if unread:
            raise FactoryError(f"--repo {rid}: the repo is {unread}; derive does not read it")
        rel = repo_rel(repo.get("path"))
        if rel is None:
            raise FactoryError(f"--repo {rid}: path {repo.get('path')!r} is not inside the root")
        top = root if rel == "." else root / rel
        if not _is_dir(top):
            raise FactoryError(f"--repo {rid}: {top} is not a directory")
        out += [f if rel == "." else f"{rel}/{f}" for f in _changed_since(top, ref)]
    return out


def _derive_hits(selected: list[tuple[str, str]], files: list[str]) -> list[dict]:
    hits = []
    for where, glob in selected:
        g = glob_compile(glob)
        matched = [f for f in files if g is not None and g.match(f)]
        if matched:
            hits.append({"where": where, "glob": glob, "file": matched[0], "files": len(matched)})
    return hits


def derive_facts(data: dict, files: list[str], explicit: dict[str, bool]) -> dict[str, dict]:
    """Each fact that has a rule or an explicit value: its value, source, the
    explicit value and the glob hits. A hit only raises; no hit prints nothing."""
    homes = list(glob_homes(data))
    out: dict[str, dict] = {}
    for name, spec in data["facts"].items():
        rule = spec.get("derive") if isinstance(spec, dict) else None
        given = explicit.get(name)
        hits: list[dict] = []
        if isinstance(rule, dict):
            if "paths" in rule:
                hits = _derive_hits([(w, g) for w, g, h in homes if h == ("fact", name)], files)
            elif rule.get("from") == "hotspots":
                hits = _derive_hits([(w, g) for w, g, h in homes if h[0] == "hotspots"], files)
            elif rule.get("from") == "platforms":
                hits = _derive_hits([(w, g) for w, g, h in homes if h[0] == "platforms"], files)
                if len({h["where"].split("[")[0] for h in hits}) < 2:
                    hits = []  # the rule needs files on two platforms
        elif given is None:
            continue
        if given is True:
            value, source = True, "explicit"
        elif given is False:
            value, source = (True, "raised") if hits else (False, "explicit")
        else:
            value, source = (True, "derived") if hits else (None, "none")
        out[name] = {"value": value, "source": source, "explicit": given, "hits": hits, "rule": rule is not None}
    return out


def cmd_derive(args) -> int:
    path = resolve_config(args.config)
    data = load_valid(path)
    parse_facts(data, args.fact)  # exits 2 on a bad or undeclared --fact
    explicit = {}
    for item in args.fact:
        name, _, value = item.partition("=")
        explicit[name] = value == "true"
    files = sorted(set(changed_files(args, data)))
    facts = derive_facts(data, files, explicit)
    argv: list[str] = []
    for name, f in facts.items():
        if f["value"] is not None:
            argv += ["--fact", f"{name}={'true' if f['value'] else 'false'}"]
    if args.json:
        payload = {
            "files": len(files),
            "args": argv,
            "raised": [n for n, f in facts.items() if f["source"] == "raised"],
            "facts": {n: {k: f[k] for k in ("value", "source", "explicit", "hits")} for n, f in facts.items()},
        }
        sys.stdout.write(json.dumps(payload, indent=2) + "\n")
        return OK
    why = []
    for name, f in facts.items():
        given = f["explicit"]
        told = "" if given is None else f"--fact {name}={'true' if given else 'false'}"
        if f["hits"] and f["value"]:
            lead = f"derive: {name}=true: " + ("raised from " + told + ": " if f["source"] == "raised" else "")
            why += [f"{lead}{h['file']} matches {h['where']} ({h['glob']})" for h in f["hits"]]
        elif not f["rule"]:
            why.append(f"derive: {name}={'true' if given else 'false'}: from {told}; no derive rule")
        elif given is not None:
            why.append(f"derive: {name}={'true' if given else 'false'}: from {told}; no match in {len(files)} changed file(s)")
        else:
            why.append(f"derive: {name}: no match in {len(files)} changed file(s)")
    for i in range(0, len(argv), 2):
        sys.stdout.write(f"{argv[i]} {argv[i + 1]}\n")
    if why:
        sys.stderr.write("\n".join(why) + "\n")
    return OK


