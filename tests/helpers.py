import contextlib
import io
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
FACTORY = REPO / "bin" / "factory"
LIB = REPO / "lib"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
DEFAULT = REPO / "skills" / "factory" / "references" / "factory.default.yml"
V1_DEFAULT = FIXTURES / "v1" / "default.yml"  # the default as v0.3.0 shipped it
GUARD_EXAMPLE = ("# The guard hook denies", "# A repo with never: edit or never: read is guarded too")
USES_EXAMPLE = ("# Any stage may list plugins", "# The stage keeps its own output contract")


def default_minus_hand_edits():
    """The shipped default without what was added to it by hand after migrate produced it: the
    on_fail and decided_by lines and the commented guard/uses examples. Only comment lines of an
    example are dropped, so a line in it that is not a comment still fails the comparison."""
    out, in_end = [], None
    for line in DEFAULT.read_text().splitlines(True):
        if in_end is None:
            for start, end in (GUARD_EXAMPLE, USES_EXAMPLE):
                if line.startswith(start):
                    in_end = end
                    break
        if in_end is not None and line.startswith("#"):
            if line.startswith(in_end):
                in_end = None
            continue
        in_end = None
        if line.strip() != "on_fail: implement" and not line.strip().startswith("decided_by: "):
            out.append(line)
    return "".join(out)


def _cli_main():
    if str(LIB) not in sys.path:
        sys.path.insert(0, str(LIB))
    from factory.cli import main
    return main


def run(*args, cwd=None, env=None):
    """Run bin/factory and return (exit code, stdout, stderr).

    Runs in-process when cwd and env are default so the full suite executes in seconds;
    uses a real subprocess whenever cwd or env is specified."""
    if cwd is None and env is None:
        out, err = io.StringIO(), io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = _cli_main()([*map(str, args)])
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
        return code, out.getvalue(), err.getvalue()
    proc = subprocess.run(
        [sys.executable, str(FACTORY), *map(str, args)],
        capture_output=True,
        text=True,
        cwd=cwd,
        env=env,
    )
    return proc.returncode, proc.stdout, proc.stderr
