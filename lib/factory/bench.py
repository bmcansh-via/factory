"""bench subcommand: manifest-driven historical replay bake-offs."""
from __future__ import annotations

import difflib
import hashlib
import io
import json
import os
import random
import re
import subprocess
import sys
import tarfile
import time
from datetime import datetime, timezone
from pathlib import Path

from .common import (
    FINDINGS,
    FactoryError,
    OK,
    SCHEMA_DIR,
    USAGE,
    VERSION,
    read_yaml,
    unique_map,
)
from .garden_html import _model_lab
from .globs import glob_compile
from .scorecard import (
    Ramp,
    StrictValidator,
    bench_events,
    check_event,
    default_state_dir,
    latest_bench,
    plugin_version,
    warn,
)
from .validate import _dupes, json_path

# --------------------------------------------------------------------------
# bench: manifest-driven historical replay bake-offs
# --------------------------------------------------------------------------

BENCH_MANIFEST_SCHEMA = "bench-manifest.v1.schema.json"
BENCH_VERDICTS = ("pass", "fail", "inconclusive")
BENCH_BASE_MSG = "bench-base"
DEFAULT_PROBE_TIMEOUT = 300
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def load_bench_manifest(path: Path) -> tuple[dict, str]:
    """Load and validate a bench manifest against bench-manifest.v1.schema.json.
    Exits 3 on an unsupported version, 2 on IO/parse/schema error."""
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise FactoryError(f"cannot read {path}: {exc.strerror}") from exc
    digest = hashlib.sha256(raw).hexdigest()
    data = read_yaml(path)
    if not isinstance(data, dict):
        raise FactoryError(f"{path}: the top level must be a mapping")
    if data.get("version") not in (1, None):
        raise FactoryError(f"{path}: unsupported bench manifest version {data.get('version')!r}", VERSION)
    schema = json.loads((SCHEMA_DIR / BENCH_MANIFEST_SCHEMA).read_text(encoding="utf-8"))
    errs = sorted(StrictValidator(schema).iter_errors(data), key=lambda e: list(map(str, e.absolute_path)))
    if errs:
        for e in errs:
            sys.stderr.write(f"{path}: error: {json_path(e.absolute_path)}: {e.message}\n")
        raise FactoryError(f"{path} is not a valid bench manifest")
    return data, digest


def bench_task(manifest: dict, task_id: str) -> dict:
    """Return a task dict from the manifest with `defaults` merged in."""
    defaults = manifest.get("defaults") or {}
    for raw in manifest.get("tasks") or []:
        if raw.get("id") == task_id:
            task = dict(raw)
            merged_limits = {**(defaults.get("limits") or {}), **(task.get("limits") or {})}
            if merged_limits:
                task["limits"] = merged_limits
            if "rubric" not in task and "rubric" in defaults:
                task["rubric"] = list(defaults["rubric"])
            merged_forbidden = list(dict.fromkeys([
                *(defaults.get("forbidden_patterns") or []),
                *(task.get("forbidden_patterns") or []),
            ]))
            if merged_forbidden:
                task["forbidden_patterns"] = merged_forbidden
            return task
    known = ", ".join(t["id"] for t in manifest.get("tasks") or [])
    raise FactoryError(f"--task {task_id}: not in manifest ({known})")


def bench_prompt(manifest_path: Path, task: dict) -> str:
    """Resolve a task's prompt text from `prompt` and/or `prompt_file`."""
    parts: list[str] = []
    if task.get("prompt"):
        parts.append(task["prompt"])
    if task.get("prompt_file"):
        pf = Path(task["prompt_file"])
        if not pf.is_absolute():
            pf = manifest_path.parent / pf
        try:
            text = pf.read_text(encoding="utf-8")
        except OSError as exc:
            raise FactoryError(f"task {task['id']}: cannot read prompt_file {pf}: {exc.strerror}") from exc
        except UnicodeDecodeError as exc:
            raise FactoryError(f"task {task['id']}: prompt_file {pf} is not UTF-8 text") from exc
        if not text.strip():
            raise FactoryError(f"task {task['id']}: prompt_file {pf} is empty")
        parts.append(text)
    return "\n\n".join(parts)


def bench_repo_path(task: dict, root: Path | None, overrides: dict[str, str]) -> Path:
    repo = task["repo"]
    if repo in overrides:
        return Path(overrides[repo])
    return (root / repo) if root else Path(repo)


def _git_run(repo: Path, *argv: str, binary: bool = False) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["git", "-C", str(repo), *argv],
            capture_output=True,
            text=not binary,
            check=False,
        )
    except OSError as exc:
        raise FactoryError(f"git failed in {repo}: {exc.strerror}") from exc


def _git_verify_commit(repo: Path, sha: str) -> str | None:
    if not repo.is_dir():
        return None
    proc = _git_run(repo, "rev-parse", "--verify", f"{sha}^{{commit}}")
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def _bench_base_commit(workdir: Path) -> str | None:
    proc = _git_run(workdir, "rev-list", "--max-parents=0", "HEAD")
    if proc.returncode != 0:
        return None
    roots = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if len(roots) != 1:
        return None
    msg = _git_run(workdir, "log", "-1", "--format=%s", roots[0])
    if msg.returncode != 0 or msg.stdout.strip() != BENCH_BASE_MSG:
        return None
    return roots[0]


def _bench_workdir_diff(workdir: Path) -> tuple[str, list[str]]:
    """Return (unified_diff, changed_files) relative to the bench-base root commit,
    capturing committed, staged, unstaged and untracked files without mutating the repo."""
    base = _bench_base_commit(workdir)
    if not base:
        raise FactoryError(f"{workdir}: not a bench checkout (missing {BENCH_BASE_MSG!r} root commit)")
    diff_proc = _git_run(workdir, "diff", "--no-ext-diff", base)
    if diff_proc.returncode != 0:
        raise FactoryError(f"{workdir}: git diff failed: {diff_proc.stderr.strip()}")
    names_proc = _git_run(workdir, "diff", "--name-only", base)
    tracked = [line.strip() for line in names_proc.stdout.splitlines() if line.strip()]
    untracked_proc = _git_run(workdir, "ls-files", "--others", "--exclude-standard")
    untracked = [line.strip() for line in untracked_proc.stdout.splitlines() if line.strip()]
    changed = list(dict.fromkeys([*tracked, *untracked]))
    parts = [diff_proc.stdout] if diff_proc.stdout else []
    for rel in untracked:
        fpath = workdir / rel
        if not fpath.is_file():
            continue
        try:
            content = fpath.read_text(encoding="utf-8")
            lines = content.splitlines(keepends=True)
            diff_lines = list(difflib.unified_diff([], lines, fromfile="/dev/null", tofile=f"b/{rel}"))
            if diff_lines:
                parts.append(f"diff --git a/{rel} b/{rel}\nnew file mode 100644\n" + "".join(diff_lines))
                if not parts[-1].endswith("\n"):
                    parts[-1] += "\n"
        except UnicodeDecodeError:
            parts.append(f"diff --git a/{rel} b/{rel}\nnew file mode 100644\nBinary files /dev/null and b/{rel} differ\n")
    return "".join(parts), changed


def _bench_audit_checkout(workdir: Path, task: dict | None = None, prompt_text: str | None = None) -> dict:
    """Audit a bench checkout for git isolation, contamination, limits, and allowed_paths."""
    if not workdir.is_dir():
        raise FactoryError(f"{workdir}: not a directory")
    findings: list[str] = []
    # 1. Git isolation checks
    inside = _git_run(workdir, "rev-parse", "--is-inside-work-tree")
    if inside.returncode != 0 or inside.stdout.strip() != "true":
        findings.append("[isolation-git] directory is not a git work tree")
        return {"workdir": str(workdir), "clean": False, "changed_files": [], "diff_bytes": 0, "findings": findings, "diff": ""}
    remotes = _git_run(workdir, "remote").stdout.strip()
    if remotes:
        findings.append(f"[isolation-remote] git remotes present: {', '.join(remotes.splitlines())}")
    for ref_name in ("FETCH_HEAD", "ORIG_HEAD"):
        if (workdir / ".git" / ref_name).exists():
            findings.append(f"[isolation-git-ref] .git/{ref_name} exists in isolated checkout")
    base = _bench_base_commit(workdir)
    if not base:
        findings.append(f"[isolation-history] root commit is not {BENCH_BASE_MSG!r}")
    # Check git log for leaked upstream SHAs
    if task:
        log_out = _git_run(workdir, "log", "--all", "--format=%H%n%B").stdout
        for sha_field in ("parent_sha", "target_sha"):
            sha_val = task.get(sha_field)
            if sha_val and (sha_val in log_out or sha_val[:7] in log_out):
                findings.append(f"[isolation-sha-leak] {sha_field} ({sha_val[:7]}) found in checkout git log")
    # 2. Prompt leak check (if prompt_text given)
    if task and prompt_text is not None:
        tsha = task.get("target_sha")
        if tsha and (tsha in prompt_text or tsha[:7] in prompt_text):
            findings.append(f"[contamination-prompt] target_sha ({tsha[:7]}) appears in task prompt")
        for pat in task.get("forbidden_patterns") or []:
            if pat in prompt_text:
                findings.append(f"[contamination-prompt] forbidden pattern {pat!r} appears in task prompt")
    # 3. Diff, limits, scope and contamination checks
    diff_text, changed_files = ("", [])
    if base:
        diff_text, changed_files = _bench_workdir_diff(workdir)
    diff_bytes = len(diff_text.encode("utf-8"))
    if task:
        limits = task.get("limits") or {}
        if "max_diff_bytes" in limits and diff_bytes > limits["max_diff_bytes"]:
            findings.append(f"[limit-diff-bytes] diff is {diff_bytes} bytes, limit is {limits['max_diff_bytes']}")
        if "max_files_changed" in limits and len(changed_files) > limits["max_files_changed"]:
            findings.append(f"[limit-files] {len(changed_files)} files changed, limit is {limits['max_files_changed']}")
        allowed = task.get("allowed_paths")
        if allowed:
            globs = [g for g in (glob_compile(pat) for pat in allowed) if g is not None]
            outside = [f for f in changed_files if not any(g.match(f) for g in globs)]
            if outside:
                findings.append(f"[scope-violation] changed files outside allowed_paths: {', '.join(outside)}")
        tsha = task.get("target_sha")
        if tsha and (tsha in diff_text or tsha[:7] in diff_text):
            findings.append(f"[contamination-diff] target_sha ({tsha[:7]}) appears in diff")
        for pat in task.get("forbidden_patterns") or []:
            if pat in diff_text:
                findings.append(f"[contamination-diff] forbidden pattern {pat!r} appears in diff")
    return {
        "workdir": str(workdir),
        "clean": not findings,
        "changed_files": changed_files,
        "diff_bytes": diff_bytes,
        "findings": findings,
        "diff": diff_text,
    }


def _safe_extract_tar(raw: bytes, dest: Path) -> None:
    """Extract a git archive tar stream into dest without allowing path traversal."""
    dest_resolved = dest.resolve()
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tf:
        members = tf.getmembers()
        for m in members:
            target = (dest_resolved / m.name).resolve()
            if target != dest_resolved and dest_resolved not in target.parents:
                raise FactoryError(f"archive member {m.name!r} escapes {dest}")
            if m.issym() or m.islnk():
                link_target = (target.parent / m.linkname).resolve() if not os.path.isabs(m.linkname) else Path(m.linkname).resolve()
                if link_target != dest_resolved and dest_resolved not in link_target.parents:
                    raise FactoryError(f"archive link {m.name!r} -> {m.linkname!r} escapes {dest}")
        tf.extractall(path=dest_resolved, members=members)


def _scrub_text(text: str, arm_name: str, workdir: Path) -> str:
    """Remove arm name and workdir paths from diffs/probe output before blinded packaging."""
    out = text
    for raw in (str(workdir.resolve()), str(workdir)):
        if raw:
            out = out.replace(raw, "<workdir>")
    if len(arm_name) >= 3:
        out = re.sub(re.escape(arm_name), "<arm>", out, flags=re.IGNORECASE)
    return out


def cmd_bench_validate(args) -> int:
    mpath = Path(args.manifest)
    data, digest = load_bench_manifest(mpath)
    root = Path(args.root) if args.root else None
    errors: list[str] = []
    warnings: list[str] = []
    seen_ids: set[str] = set()
    for raw in data["tasks"]:
        tid = raw["id"]
        if tid in seen_ids:
            errors.append(f"[duplicate-task] task id {tid!r} appears more than once")
        seen_ids.add(tid)
        task = bench_task(data, tid)
        rubric = task.get("rubric") or []
        if not rubric:
            warnings.append(f"[no-rubric] task {tid!r} has no rubric criteria")
        else:
            rdupes = _dupes([r["id"] for r in rubric])
            if rdupes:
                errors.append(f"[duplicate-rubric] task {tid!r} repeats rubric id(s): {', '.join(rdupes)}")
        if len(task["parent_sha"]) < 40:
            warnings.append(f"[short-sha] task {tid!r} parent_sha {task['parent_sha']!r} is shorter than 40 hex chars")
        if "timeout_seconds" not in (task.get("limits") or {}):
            warnings.append(f"[no-timeout] task {tid!r} has no limits.timeout_seconds")
        try:
            prompt_text = bench_prompt(mpath, task)
        except FactoryError as exc:
            errors.append(f"[prompt-file] {exc}")
            prompt_text = ""
        if prompt_text:
            tsha = task.get("target_sha")
            if tsha and (tsha in prompt_text or tsha[:7] in prompt_text):
                errors.append(f"[bench-leak] task {tid!r} prompt contains target_sha ({tsha[:7]})")
            for pat in task.get("forbidden_patterns") or []:
                if pat in prompt_text:
                    errors.append(f"[bench-leak] task {tid!r} prompt contains forbidden pattern {pat!r}")
        if root is not None:
            rpath = bench_repo_path(task, root, {})
            if not rpath.is_dir():
                errors.append(f"[repo-missing] task {tid!r}: repo {rpath} does not exist")
            elif _git_verify_commit(rpath, task["parent_sha"]) is None:
                errors.append(f"[sha-missing] task {tid!r}: parent_sha {task['parent_sha']} not found in {rpath}")
    failed = bool(errors) or (args.strict and bool(warnings))
    if args.json:
        sys.stdout.write(json.dumps({
            "manifest": str(mpath), "sha256": digest, "project": data["project"],
            "suite": data["suite"], "tasks": len(data["tasks"]),
            "errors": errors, "warnings": warnings,
        }) + "\n")
        return FINDINGS if failed else OK
    for w in warnings:
        sys.stderr.write(f"{mpath}: warning: {w}\n")
    for e in errors:
        sys.stderr.write(f"{mpath}: error: {e}\n")
    if failed:
        sys.stdout.write(f"bench validate: {len(errors)} error(s), {len(warnings)} warning(s)\n")
        return FINDINGS
    sys.stdout.write(f"bench validate: ok ({data['project']}/{data['suite']}, {len(data['tasks'])} tasks, {digest[:12]})\n")
    return OK


def cmd_bench_prepare(args) -> int:
    mpath = Path(args.manifest)
    data, digest = load_bench_manifest(mpath)
    task = bench_task(data, args.task)
    overrides = unique_map(args.repo, "--repo", lambda v, _w: v)
    root = Path(args.root) if args.root else None
    repo = bench_repo_path(task, root, overrides)
    resolved_sha = _git_verify_commit(repo, task["parent_sha"])
    if not resolved_sha:
        raise FactoryError(f"cannot resolve parent_sha {task['parent_sha']!r} in repo {repo}")
    out = Path(args.out)
    if out.exists():
        if not out.is_dir() or any(out.iterdir()):
            raise FactoryError(f"--out {out}: already exists and is not empty")
    else:
        out.mkdir(parents=True, exist_ok=True)
    archive = _git_run(repo, "archive", "--format=tar", resolved_sha, binary=True)
    if archive.returncode != 0:
        raise FactoryError(f"git archive failed in {repo}: {archive.stderr.decode('utf-8', 'replace').strip()}")
    _safe_extract_tar(archive.stdout, out)
    for git_args in (
        ("init", "-q"),
        ("config", "user.name", "bench"),
        ("config", "user.email", "bench@local"),
        ("config", "commit.gpgsign", "false"),
        ("add", "-A"),
        ("commit", "-q", "--no-verify", "--allow-empty", "-m", BENCH_BASE_MSG),
    ):
        proc = _git_run(out, *git_args)
        if proc.returncode != 0:
            raise FactoryError(f"git {' '.join(git_args)} failed in {out}: {proc.stderr.strip()}")
    base_commit = _git_run(out, "rev-parse", "HEAD").stdout.strip()
    prompt_text = bench_prompt(mpath, task)
    audit = _bench_audit_checkout(out, task=task, prompt_text=prompt_text)
    payload = {
        "project": data["project"], "suite": data["suite"], "task": task["id"],
        "manifest_sha256": digest, "parent_sha": resolved_sha, "base_commit": base_commit,
        "workdir": str(out), "clean": audit["clean"], "findings": audit["findings"],
    }
    if args.json:
        sys.stdout.write(json.dumps(payload) + "\n")
    else:
        sys.stdout.write(f"prepared {task['id']} at {out} (parent {resolved_sha[:12]}, base {base_commit[:12]})\n")
        for f in audit["findings"]:
            sys.stderr.write(f"bench audit: finding: {f}\n")
    return OK if audit["clean"] else FINDINGS


def cmd_bench_audit(args) -> int:
    workdir = Path(args.workdir)
    task = None
    prompt_text = None
    if bool(args.manifest) != bool(args.task):
        raise FactoryError("--manifest and --task must be given together")
    if args.manifest:
        mpath = Path(args.manifest)
        data, _digest = load_bench_manifest(mpath)
        task = bench_task(data, args.task)
        prompt_text = bench_prompt(mpath, task)
    res = _bench_audit_checkout(workdir, task=task, prompt_text=prompt_text)
    if args.out_diff:
        try:
            Path(args.out_diff).write_text(res["diff"], encoding="utf-8")
        except OSError as exc:
            raise FactoryError(f"cannot write {args.out_diff}: {exc.strerror}") from exc
    out_obj = {k: v for k, v in res.items() if k != "diff"}
    if args.json:
        sys.stdout.write(json.dumps(out_obj) + "\n")
    else:
        status = "clean" if res["clean"] else f"{len(res['findings'])} finding(s)"
        sys.stdout.write(f"bench audit: {status} ({len(res['changed_files'])} files, {res['diff_bytes']} diff bytes)\n")
        for f in res["findings"]:
            sys.stdout.write(f"  finding: {f}\n")
    return OK if res["clean"] else FINDINGS


def cmd_bench_probe(args) -> int:
    mpath = Path(args.manifest)
    data, _digest = load_bench_manifest(mpath)
    task = bench_task(data, args.task)
    workdir = Path(args.workdir)
    if not workdir.is_dir():
        raise FactoryError(f"--workdir {workdir}: not a directory")
    probe_cmd = task["probe_cmd"]
    timeout = args.timeout or (task.get("limits") or {}).get("probe_timeout_seconds") or DEFAULT_PROBE_TIMEOUT
    start = time.monotonic()
    timed_out = False
    try:
        proc = subprocess.run(
            probe_cmd,
            shell=isinstance(probe_cmd, str),
            cwd=workdir,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        returncode = proc.returncode
        stdout, stderr = proc.stdout, proc.stderr
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        returncode = -1
        stdout = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        stderr = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
    except OSError as exc:
        raise FactoryError(f"cannot run probe_cmd for {task['id']}: {exc.strerror}") from exc
    duration = round(time.monotonic() - start, 3)
    passed = (returncode == 0) and not timed_out
    result = {
        "project": data["project"], "suite": data["suite"], "task": task["id"],
        "passed": passed, "returncode": returncode, "timed_out": timed_out,
        "duration_seconds": duration, "stdout": stdout, "stderr": stderr,
    }
    if args.out:
        try:
            Path(args.out).write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        except OSError as exc:
            raise FactoryError(f"cannot write {args.out}: {exc.strerror}") from exc
    if args.json:
        sys.stdout.write(json.dumps(result) + "\n")
    else:
        verdict = "pass" if passed else ("timeout" if timed_out else f"fail (exit {returncode})")
        sys.stdout.write(f"bench probe {task['id']}: {verdict} ({duration:.2f}s)\n")
    return OK if passed else FINDINGS


def cmd_bench_package(args) -> int:
    mpath = Path(args.manifest)
    data, manifest_sha = load_bench_manifest(mpath)
    task = bench_task(data, args.task)
    arm_dirs = unique_map(args.arm, "--arm", lambda v, _w: Path(v))
    if len(arm_dirs) < 2:
        raise FactoryError("bench package requires at least two --arm NAME=DIR arguments")
    probe_files = unique_map(args.probe_file, "--probe-file", lambda v, _w: Path(v))
    unknown_probes = [k for k in probe_files if k not in arm_dirs]
    if unknown_probes:
        raise FactoryError(f"--probe-file: {', '.join(unknown_probes)} not in --arm names ({', '.join(arm_dirs)})")
    out = Path(args.out)
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise FactoryError(f"--out {out}: already exists and is not empty")
    arm_names = list(arm_dirs.keys())
    rng = random.Random(args.seed) if args.seed is not None else random.SystemRandom()
    rng.shuffle(arm_names)
    labels = [f"arm_{chr(ord('a') + i)}" if i < 26 else f"arm_{i + 1}" for i in range(len(arm_names))]
    mapping = dict(zip(labels, arm_names))
    prompt_text = bench_prompt(mpath, task)
    rubric = task.get("rubric") or []
    packet_arms = []
    for label, real_name in mapping.items():
        wdir = arm_dirs[real_name]
        if not wdir.is_dir():
            raise FactoryError(f"--arm {real_name}: {wdir} is not a directory")
        diff_text, changed_files = _bench_workdir_diff(wdir)
        scrubbed_diff = _scrub_text(diff_text, real_name, wdir)
        probe_data = None
        if real_name in probe_files:
            pfile = probe_files[real_name]
            try:
                raw_probe = json.loads(pfile.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise FactoryError(f"--probe-file {real_name}: cannot read JSON {pfile}: {exc}") from exc
            probe_data = {
                "passed": bool(raw_probe.get("passed")),
                "returncode": raw_probe.get("returncode"),
                "timed_out": bool(raw_probe.get("timed_out", False)),
                "duration_seconds": raw_probe.get("duration_seconds"),
                "stdout": _scrub_text(str(raw_probe.get("stdout", "")), real_name, wdir),
                "stderr": _scrub_text(str(raw_probe.get("stderr", "")), real_name, wdir),
            }
        packet_arms.append({
            "label": label,
            "changed_files": changed_files,
            "diff_bytes": len(scrubbed_diff.encode("utf-8")),
            "diff": scrubbed_diff,
            "probe": probe_data,
        })
    packet = {
        "version": 1,
        "project": data["project"],
        "suite": data["suite"],
        "task_id": task["id"],
        "role": task["role"],
        "prompt": prompt_text,
        "rubric": rubric,
        "arms": packet_arms,
    }
    packet_json_bytes = (json.dumps(packet, indent=2) + "\n").encode("utf-8")
    package_sha = hashlib.sha256(packet_json_bytes).hexdigest()
    # Render blinded markdown packet for cross-lab judge
    md_lines = [
        f"# Blinded Benchmark Evaluation: {task['id']}",
        "",
        f"- **Project:** `{data['project']}`",
        f"- **Suite:** `{data['suite']}`",
        f"- **Role:** `{task['role']}`",
        f"- **Package SHA-256:** `{package_sha[:12]}`",
        "",
        "## Task Prompt",
        "",
        prompt_text,
        "",
    ]
    if rubric:
        md_lines += ["## Rubric", ""]
        for item in rubric:
            w = item.get("weight", 1)
            md_lines.append(f"- **`{item['id']}`** (weight {w}): {item['description']}")
        md_lines.append("")
    for arm in packet_arms:
        md_lines += [f"## {arm['label']}", ""]
        md_lines.append(f"- **Changed files ({len(arm['changed_files'])}):** "
                        + (", ".join(f"`{f}`" for f in arm["changed_files"]) or "none"))
        if arm["probe"] is not None:
            p = arm["probe"]
            st = "PASS" if p["passed"] else ("TIMEOUT" if p["timed_out"] else f"FAIL (exit {p['returncode']})")
            md_lines.append(f"- **Probe:** {st} ({p['duration_seconds']}s)")
        md_lines += ["", "### Diff", "", "```diff", arm["diff"].rstrip("\n"), "```", ""]
        if arm["probe"] is not None and (arm["probe"]["stdout"] or arm["probe"]["stderr"]):
            md_lines += ["### Probe Output", "", "```text"]
            if arm["probe"]["stdout"]:
                md_lines.append(arm["probe"]["stdout"].rstrip("\n"))
            if arm["probe"]["stderr"]:
                md_lines.append("--- stderr ---")
                md_lines.append(arm["probe"]["stderr"].rstrip("\n"))
            md_lines += ["```", ""]
    arm_choices = " | ".join(f'"{l}"' for l in labels) + ' | "tie"'
    md_lines += [
        "## Required Verdict JSON",
        "",
        "Reply with a JSON object matching:",
        "```json",
        "{",
        f'  "winner": {arm_choices},',
        '  "judge_model": "<your-model-id>",',
        '  "scores": { ' + ", ".join(f'"{l}": {{}}' for l in labels) + " },",
        '  "rationale": "<concise justification>"',
        "}",
        "```",
        "",
    ]
    out.mkdir(parents=True, exist_ok=True)
    packet_json_path = out / "judge-packet.json"
    packet_md_path = out / "judge-packet.md"
    key_path = out / "blinding-key.json"
    packet_json_path.write_bytes(packet_json_bytes)
    packet_md_path.write_text("\n".join(md_lines), encoding="utf-8")
    key_obj = {
        "version": 1,
        "project": data["project"],
        "suite": data["suite"],
        "task_id": task["id"],
        "manifest_sha256": manifest_sha,
        "package_sha256": package_sha,
        "seed": args.seed,
        "mapping": mapping,
    }
    key_path.write_text(json.dumps(key_obj, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(key_path, 0o600)
    except OSError:
        pass
    summary = {
        "package_dir": str(out), "package_sha256": package_sha, "manifest_sha256": manifest_sha,
        "arms": len(labels), "packet_md": str(packet_md_path), "packet_json": str(packet_json_path),
        "blinding_key": str(key_path),
    }
    if args.json:
        sys.stdout.write(json.dumps(summary) + "\n")
    else:
        sys.stdout.write(f"packaged {task['id']} ({len(labels)} blinded arms) -> {out} ({package_sha[:12]})\n")
    return OK


def cmd_bench_score(args) -> int:
    pkg = Path(args.package)
    key_path = pkg / "blinding-key.json"
    pkt_path = pkg / "judge-packet.json"
    if not key_path.is_file() or not pkt_path.is_file():
        raise FactoryError(f"--package {pkg}: missing blinding-key.json or judge-packet.json")
    try:
        key = json.loads(key_path.read_text(encoding="utf-8"))
        pkt_bytes = pkt_path.read_bytes()
        pkt = json.loads(pkt_bytes.decode("utf-8"))
    except (OSError, ValueError) as exc:
        raise FactoryError(f"--package {pkg}: cannot read package files: {exc}") from exc
    actual_sha = hashlib.sha256(pkt_bytes).hexdigest()
    if actual_sha != key.get("package_sha256"):
        raise FactoryError(f"--package {pkg}: judge-packet.json sha256 mismatch (expected {key.get('package_sha256')}, got {actual_sha})")
    verdict_data = read_yaml(Path(args.verdict))
    if not isinstance(verdict_data, dict):
        raise FactoryError(f"--verdict {args.verdict}: expected a JSON or YAML object")
    mapping: dict[str, str] = key.get("mapping") or {}
    winner_blinded = verdict_data.get("winner")
    if winner_blinded != "tie" and winner_blinded not in mapping:
        allowed = ", ".join([*mapping.keys(), "tie"])
        raise FactoryError(f"--verdict {args.verdict}: winner {winner_blinded!r} must be one of {allowed}")
    winner_real = "tie" if winner_blinded == "tie" else mapping[winner_blinded]
    raw_scores = verdict_data.get("scores")
    unblinded_scores: dict[str, dict[str, float]] = {}
    weighted_totals: dict[str, float] = {}
    rubric_weights = {item["id"]: float(item.get("weight", 1.0)) for item in pkt.get("rubric") or []}
    if isinstance(raw_scores, dict):
        for label, crit_map in raw_scores.items():
            if label not in mapping:
                raise FactoryError(f"--verdict {args.verdict}: unknown arm {label!r} in scores")
            real = mapping[label]
            if not isinstance(crit_map, dict):
                raise FactoryError(f"--verdict {args.verdict}: scores[{label!r}] must be a mapping")
            cleaned: dict[str, float] = {}
            total = 0.0
            for cid, val in crit_map.items():
                if not isinstance(val, (int, float)) or isinstance(val, bool):
                    raise FactoryError(f"--verdict {args.verdict}: score for {label}.{cid} must be a number")
                cleaned[cid] = float(val)
                total += float(val) * rubric_weights.get(cid, 1.0)
            unblinded_scores[real] = cleaned
            weighted_totals[real] = round(total, 4)
    judge_model = verdict_data.get("judge_model")
    warnings: list[str] = []
    if isinstance(judge_model, str) and judge_model:
        jlab = _model_lab(judge_model)
        if jlab != "other":
            for real in mapping.values():
                if _model_lab(real) == jlab:
                    warnings.append(f"cross-lab warning: judge_model {judge_model!r} shares lab {jlab!r} with arm {real!r}")
    result = {
        "project": key["project"], "suite": key["suite"], "task_id": key["task_id"],
        "package_sha256": actual_sha, "manifest_sha256": key.get("manifest_sha256"),
        "winner": winner_real, "winner_blinded": winner_blinded,
        "judge_model": judge_model, "scores": unblinded_scores,
        "weighted_totals": weighted_totals, "rationale": verdict_data.get("rationale"),
        "warnings": warnings,
    }
    if args.out:
        try:
            Path(args.out).write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        except OSError as exc:
            raise FactoryError(f"cannot write {args.out}: {exc.strerror}") from exc
    warn(warnings)
    if args.json:
        sys.stdout.write(json.dumps(result) + "\n")
    else:
        sys.stdout.write(f"bench score {key['task_id']}: winner={winner_real} (blinded {winner_blinded})\n")
        for real, tot in sorted(weighted_totals.items()):
            sys.stdout.write(f"  {real}: {tot}\n")
    return OK


def cmd_bench_record(args) -> int:
    if args.manifest and args.manifest_sha256:
        raise FactoryError("pass --manifest or --manifest-sha256, not both")
    manifest_sha = args.manifest_sha256
    if args.manifest:
        _mdata, manifest_sha = load_bench_manifest(Path(args.manifest))
    if manifest_sha and not SHA256_RE.fullmatch(manifest_sha):
        raise FactoryError(f"--manifest-sha256: expected 64 lowercase hex chars, got {manifest_sha!r}")
    if args.package_sha256 and not SHA256_RE.fullmatch(args.package_sha256):
        raise FactoryError(f"--package-sha256: expected 64 lowercase hex chars, got {args.package_sha256!r}")
    tasks_total = args.tasks if args.tasks is not None else (args.wins + args.losses + args.ties)
    if tasks_total < 1:
        raise FactoryError("wins + losses + ties must be at least 1 (or pass --tasks N)")
    ev: dict = {
        "kind": "bench",
        "project": args.project,
        "suite": args.suite,
        "candidate": args.candidate,
        "incumbent": args.incumbent,
        "role": args.role,
        "verdict": args.verdict,
        "wins": args.wins,
        "losses": args.losses,
        "ties": args.ties,
        "tasks": tasks_total,
    }
    if args.probe_pass_candidate is not None:
        ev["probe_pass_candidate"] = args.probe_pass_candidate
    if args.probe_pass_incumbent is not None:
        ev["probe_pass_incumbent"] = args.probe_pass_incumbent
    if args.judge_model:
        ev["judge_model"] = args.judge_model
    if manifest_sha:
        ev["manifest_sha256"] = manifest_sha
    if args.package_sha256:
        ev["package_sha256"] = args.package_sha256
    version = plugin_version()
    if version:
        ev["factory_version"] = version
    if args.note:
        ev["note"] = args.note
    ramp = Ramp(Path(args.state_dir) if args.state_dir else default_state_dir())
    with ramp:
        events = ramp.events()
        check_event({"seq": len(events) + 1, "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), **ev})
        written = ramp.append(ev)
    if args.json:
        sys.stdout.write(json.dumps(written) + "\n")
    else:
        sys.stdout.write(
            f"recorded bench seq {written['seq']}: {args.candidate} vs {args.incumbent} "
            f"({args.role}): {args.verdict} ({args.wins}-{args.losses}-{args.ties})\n"
        )
    return OK


def cmd_bench_status(args) -> int:
    ramp = Ramp(Path(args.state_dir) if args.state_dir else default_state_dir())
    if not ramp.log_path.exists():
        if args.json:
            sys.stdout.write(json.dumps({"records": [], "latest": []}) + "\n")
        else:
            sys.stdout.write("no bench records\n")
        return OK
    events = ramp.events()
    warn(ramp.read_warnings)
    recs = bench_events(events, project=args.project, candidate=args.candidate, role=args.role)
    latest_map: dict[tuple[str, str, str], dict] = {}
    for r in recs:
        latest_map[(r["project"], r["candidate"], r["role"])] = r
    latest = [latest_map[k] for k in sorted(latest_map)]
    if args.json:
        sys.stdout.write(json.dumps({"records": recs, "latest": latest}) + "\n")
        return OK
    if not latest:
        sys.stdout.write("no matching bench records\n")
        return OK
    lines = ["seq  project  suite  candidate  incumbent  role  verdict  W-L-T"]
    for r in latest:
        lines.append(
            f"{r['seq']}  {r['project']}  {r['suite']}  {r['candidate']}  {r['incumbent']}  "
            f"{r['role']}  {r['verdict']}  {r['wins']}-{r['losses']}-{r['ties']}"
        )
    sys.stdout.write("\n".join(lines) + "\n")
    return OK


def cmd_bench(args) -> int:
    sub = args.bench_cmd
    if sub == "validate":
        return cmd_bench_validate(args)
    if sub == "prepare":
        return cmd_bench_prepare(args)
    if sub == "audit":
        return cmd_bench_audit(args)
    if sub == "probe":
        return cmd_bench_probe(args)
    if sub == "package":
        return cmd_bench_package(args)
    if sub == "score":
        return cmd_bench_score(args)
    if sub == "record":
        return cmd_bench_record(args)
    if sub == "status":
        return cmd_bench_status(args)
    return USAGE  # pragma: no cover


