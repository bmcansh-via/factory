"""The guard hook (hooks/guard.py) and `factory guard`.

Each test builds the example project: a git repo `alpha` holding tests/fixtures/guard/alpha.yml as
factory.yml, the folders app/, old-copy/ and vault/, a nested repo nested/, and a linked worktree
alpha-wt beside it. The hook runs as a subprocess under sys.executable with its own plugin data dir.
"""
import ast
import fcntl
import hashlib
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import DEFAULT, FIXTURES, REPO, V1_DEFAULT, run

GUARD = REPO / "hooks" / "guard.py"
GUARD_SH = REPO / "hooks" / "guard.sh"
HOOKS_JSON = REPO / "hooks" / "hooks.json"
ALPHA = FIXTURES / "guard" / "alpha.yml"
SYSTEM_PYTHON = "/usr/bin/python3"
DROP_ENV = ("FACTORY_GUARD_ALLOW", "ALPHA_ALLOW_EDITS", "CLAUDE_PROJECT_DIR", "CLAUDE_PLUGIN_DATA",
            "CLAUDE_PLUGIN_ROOT", "XDG_CACHE_HOME", "GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")
REQUIREMENTS_SHA = hashlib.sha256((REPO / "requirements.txt").read_bytes()).hexdigest()


def load_hook():
    """hooks/guard.py as a module, for the functions a subprocess cannot reach."""
    spec = importlib.util.spec_from_file_location("factory_guard_hook", GUARD)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def git(cwd, *args):
    subprocess.run(["git", "-c", "commit.gpgsign=false", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                    *args], cwd=cwd, check=True, capture_output=True)


class Project(unittest.TestCase):
    """The example project, a plugin data dir, and a hook runner."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(os.path.realpath(tmp.name))
        self.root = self.tmp / "alpha"
        self.wt = self.tmp / "alpha-wt"
        self.data = self.tmp / "plugin-data"
        self.root.mkdir()
        git(self.root, "init", "-q", "-b", "main")
        (self.root / ".gitignore").write_text("build/\n")
        (self.root / "README.md").write_text("alpha\n")
        shutil.copy(ALPHA, self.root / "factory.yml")
        git(self.root, "add", ".")
        git(self.root, "commit", "-q", "-m", "init")
        for folder, name in (("app", "main.txt"), ("old-copy", "a.txt"), ("vault", "key"), ("build", "out.txt")):
            (self.root / folder).mkdir()
            (self.root / folder / name).write_text("x\n")
        (self.root / "nested").mkdir()
        git(self.root / "nested", "init", "-q", "-b", "main")
        git(self.root, "worktree", "add", "-q", "-b", "wt", str(self.wt))

    def env(self, project=None, **extra):
        env = {k: v for k, v in os.environ.items() if k not in DROP_ENV}
        env["CLAUDE_PROJECT_DIR"] = str(project or self.root)
        env["CLAUDE_PLUGIN_DATA"] = str(self.data)
        env.update({k: str(v) for k, v in extra.items()})
        return env

    def hook(self, payload, project=None, args=(), flags=(), python=None, **extra):
        """Run guard.py; returns (exit code, stdout, stderr)."""
        text = payload if isinstance(payload, str) else json.dumps(payload)
        proc = subprocess.run([python or sys.executable, *flags, str(GUARD), *args], input=text,
                              capture_output=True, text=True, env=self.env(project, **extra),
                              cwd=str(project or self.root), timeout=30)
        return proc.returncode, proc.stdout, proc.stderr

    def call(self, tool, cwd=None, project=None, flags=(), python=None, extra=None, **tool_input):
        payload = {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": tool_input,
                   "cwd": str(cwd or project or self.root)}
        code, out, err = self.hook(payload, project=project, flags=flags, python=python, **(extra or {}))
        # The hook swallows its own exceptions, so an allow can hide a crash: tests that expect an
        # allow pair it with a deny from the same setup. Exit code and stderr catch the rest.
        self.assertEqual((code, err), (0, ""))
        return out

    def assertDenied(self, out, rule):
        lines = out.splitlines()
        self.assertEqual(len(lines), 1, out)
        decision = json.loads(lines[0])
        hso = decision["hookSpecificOutput"]
        self.assertEqual(hso["hookEventName"], "PreToolUse")
        self.assertEqual(hso["permissionDecision"], "deny")
        self.assertTrue(hso["permissionDecisionReason"].startswith(f"factory guard [{rule}]: "), hso)
        return hso["permissionDecisionReason"]

    def assertAllowed(self, out):
        self.assertEqual(out, "")

    def entries(self):
        cache = self.data / "guard"
        return sorted(cache.glob("*.json")) if cache.is_dir() else []


class Checkout(Project):
    def test_tracked_file_is_denied_with_the_spec_reason(self):
        reason = self.assertDenied(self.call("Write", file_path=str(self.root / "README.md"), content="x"), "checkout")
        self.assertEqual(
            reason,
            f"factory guard [checkout]: README.md is a file git tracks or would track in the main checkout of alpha "
            f"({self.root}). Change it in a linked worktree and land it by PR; do not make this write another way. "
            "To lift the rule, the user starts the session with FACTORY_GUARD_ALLOW=checkout or ALPHA_ALLOW_EDITS=1.",
        )

    def test_new_trackable_file_is_denied(self):
        self.assertDenied(self.call("Write", file_path=str(self.root / "new.txt")), "checkout")
        self.assertDenied(self.call("Write", file_path=str(self.root / "docs" / "deep" / "new.md")), "checkout")

    def test_relative_path_joins_the_cwd(self):
        self.assertDenied(self.call("Edit", file_path="README.md"), "checkout")
        self.assertAllowed(self.call("Edit", file_path="README.md", cwd=self.wt))

    def test_notebook_path(self):
        self.assertDenied(self.call("NotebookEdit", notebook_path=str(self.root / "nb.ipynb")), "checkout")

    def test_ignored_path_is_allowed(self):
        self.assertAllowed(self.call("Write", file_path=str(self.root / "build" / "out.txt")))

    def test_allow_list(self):
        for rel in ("notes/a.md", "notes/deep/b.md", "local.json"):
            self.assertAllowed(self.call("Write", file_path=str(self.root / rel)))
        for rel in ("local.json.bak", "notes2/a.md"):
            self.assertDenied(self.call("Write", file_path=str(self.root / rel)), "checkout")

    def test_nested_repo_is_allowed(self):
        self.assertAllowed(self.call("Write", file_path=str(self.root / "nested" / "x.txt")))

    def test_declared_repo_with_no_rule_is_allowed(self):
        self.assertAllowed(self.call("Write", file_path=str(self.root / "app" / "main.txt")))

    def test_linked_worktree(self):
        self.assertAllowed(self.call("Write", file_path=str(self.wt / "README.md")))
        self.assertAllowed(self.call("Write", file_path=str(self.wt / "README.md"), project=self.wt))

    def test_a_worktree_session_still_denies_a_main_checkout_edit(self):
        self.assertDenied(self.call("Write", file_path=str(self.root / "README.md"), project=self.wt), "checkout")

    def test_worktree_inside_the_checkout(self):
        git(self.root, "worktree", "add", "-q", "-b", "inner", str(self.root / "inner"))
        self.assertAllowed(self.call("Write", file_path=str(self.root / "inner" / "README.md")))

    def test_path_outside(self):
        self.assertAllowed(self.call("Write", file_path=str(self.tmp / "elsewhere" / "x.txt")))

    def test_sibling_folder_with_a_shared_prefix(self):
        (self.tmp / "alpha2").mkdir()
        self.assertAllowed(self.call("Write", file_path=str(self.tmp / "alpha2" / "README.md")))

    def test_escape_variables(self):
        path = str(self.root / "README.md")
        self.assertAllowed(self.call("Write", file_path=path, extra={"FACTORY_GUARD_ALLOW": "checkout"}))
        self.assertAllowed(self.call("Write", file_path=path, extra={"ALPHA_ALLOW_EDITS": "1"}))

    def test_bad_stdin(self):
        for payload in ("not json", "[]", "", json.dumps({"tool_name": "Write"}),
                        json.dumps({"tool_name": "Write", "tool_input": {"file_path": 3}})):
            code, out, err = self.hook(payload)
            self.assertEqual((code, out, err), (0, "", ""), payload)

    def test_a_tool_outside_the_matcher_passes(self):
        self.assertAllowed(self.call("WebFetch", url="https://example.invalid"))

    def test_the_git_directory(self):
        for rel in (".git/hooks/pre-commit", ".git/config"):
            reason = self.assertDenied(self.call("Write", file_path=str(self.root / rel)), "checkout")
            self.assertEqual(
                reason,
                f"factory guard [checkout]: {rel} is inside the git directory of alpha ({self.root / '.git'}). "
                "Change the repo through git commands, not by editing its git directory. To lift the rule, the user "
                "starts the session with FACTORY_GUARD_ALLOW=checkout or ALPHA_ALLOW_EDITS=1.",
            )
        self.assertDenied(self.call("Write", file_path=str(self.root / ".git" / "config"), project=self.wt),
                          "checkout")
        self.assertAllowed(self.call("Write", file_path=str(self.root / "nested" / ".git" / "config")))

    def test_a_folder_entry_does_not_match_a_file_of_that_name(self):
        self.assertAllowed(self.call("Write", file_path=str(self.root / "notes" / "a.md")))
        self.assertDenied(self.call("Write", file_path=str(self.root / "notes")), "checkout")

    def test_git_variables_in_the_environment_are_dropped(self):
        nested = self.root / "nested"
        for name, value in (("GIT_DIR", nested / ".git"), ("GIT_WORK_TREE", nested), ("GIT_COMMON_DIR", nested / ".git")):
            self.assertDenied(self.call("Write", file_path=str(self.root / "README.md"), extra={name: value}),
                              "checkout")


class Never(Project):
    def test_never_edit(self):
        target = str(self.root / "old-copy" / "a.txt")
        reason = self.assertDenied(self.call("Edit", file_path=target), "never-edit")
        self.assertEqual(
            reason,
            "factory guard [never-edit]: old-copy/a.txt is in repo old-copy, which factory.yml marks never: edit. "
            "To lift the rule, the user starts the session with FACTORY_GUARD_ALLOW=never-edit.",
        )
        self.assertDenied(self.call("Write", file_path=target), "never-edit")
        self.assertDenied(self.call("NotebookEdit", notebook_path=str(self.root / "old-copy" / "n.ipynb")), "never-edit")
        self.assertAllowed(self.call("Read", file_path=target))
        self.assertAllowed(self.call("Grep", pattern="x", path=str(self.root / "old-copy")))
        self.assertAllowed(self.call("Bash", command="cat old-copy/a.txt"))

    def test_never_read(self):
        key = str(self.root / "vault" / "key")
        reason = self.assertDenied(self.call("Read", file_path=key), "never-read")
        self.assertIn("vault/key is in repo vault, which factory.yml marks never: read.", reason)
        self.assertDenied(self.call("Grep", pattern="x", path="vault"), "never-read")
        self.assertDenied(self.call("Grep", pattern="x", cwd=self.root / "vault"), "never-read")
        self.assertDenied(self.call("Glob", pattern="*", path=str(self.root / "vault")), "never-read")
        self.assertDenied(self.call("Edit", file_path=key), "never-read")
        self.assertDenied(self.call("Write", file_path=str(self.root / "vault" / "new")), "never-read")
        self.assertDenied(self.call("NotebookEdit", notebook_path=str(self.root / "vault" / "n.ipynb")), "never-read")
        self.assertDenied(self.call("Bash", command="cat vault/key"), "never-read")

    def test_a_sibling_that_shares_the_name_prefix(self):
        self.assertAllowed(self.call("Read", file_path=str(self.root / "vault-notes.md")))
        self.assertDenied(self.call("Read", file_path=str(self.root / "vault" / "notes.md")), "never-read")

    def test_glob_pattern_prefix(self):
        self.assertDenied(self.call("Glob", pattern="vault/**/*"), "never-read")
        self.assertDenied(self.call("Glob", pattern=str(self.root / "vault" / "*")), "never-read")
        self.assertAllowed(self.call("Glob", pattern="**/key"))
        self.assertAllowed(self.call("Glob", pattern="va*/key"))

    def test_grep_rooted_above_the_repo_is_a_stated_miss(self):
        self.assertAllowed(self.call("Grep", pattern="x", path=str(self.root)))

    def test_shared_prefix_is_not_inside(self):
        (self.root / "vault-2").mkdir()
        self.assertAllowed(self.call("Read", file_path=str(self.root / "vault-2" / "key")))
        self.assertAllowed(self.call("Bash", command="cat vault-2/key"))

    def test_nested_declared_repo_wins(self):
        text = ALPHA.read_text().replace(
            "  - {id: vault, path: vault, kind: secret, never: read}\n",
            "  - {id: vault, path: vault, kind: secret, never: read}\n"
            "  - {id: vault-open, path: vault/open, kind: app, base_branch: main}\n"
            "  - {id: app-old, path: app/old, kind: stale, never: edit}\n",
        )
        (self.root / "factory.yml").write_text(text)
        self.assertAllowed(self.call("Read", file_path=str(self.root / "vault" / "open" / "x")))
        self.assertDenied(self.call("Read", file_path=str(self.root / "vault" / "key")), "never-read")
        self.assertAllowed(self.call("Write", file_path=str(self.root / "app" / "x")))
        self.assertDenied(self.call("Write", file_path=str(self.root / "app" / "old" / "x")), "never-edit")

    def test_a_rule_reached_through_the_main_checkout_from_a_worktree(self):
        self.assertFalse((self.wt / "vault").exists())
        reason = self.assertDenied(
            self.call("Read", file_path=str(self.root / "vault" / "key"), project=self.wt), "never-read")
        self.assertIn("vault/key is in repo vault", reason)
        self.assertDenied(self.call("Edit", file_path=str(self.root / "old-copy" / "a.txt"), project=self.wt),
                          "never-edit")


class Aliases(Project):
    """Other names for a repo directory: the rules follow the directory, not the spelling."""

    def test_case_variants(self):
        if not (self.root / "VAULT").exists():
            self.skipTest("case-sensitive volume")
        git(self.root / "old-copy", "init", "-q", "-b", "main")  # its own repo: the checkout rule passes it
        for path in ("VAULT/key", "Vault/KEY"):
            reason = self.assertDenied(self.call("Read", file_path=str(self.root / path)), "never-read")
            self.assertIn(" is in repo vault, ", reason)
        self.assertDenied(self.call("Grep", pattern="x", path=str(self.root / "Vault")), "never-read")
        self.assertDenied(self.call("Glob", pattern="VAULT/*"), "never-read")
        self.assertDenied(self.call("Bash", command="cat VAULT/key"), "never-read")
        self.assertDenied(self.call("Edit", file_path=str(self.root / "OLD-COPY" / "a.txt")), "never-edit")
        reason = self.assertDenied(self.call("Write", file_path=str(self.tmp / "ALPHA" / "README.md")), "checkout")
        self.assertIn("factory guard [checkout]: README.md is a file git tracks", reason)
        for path in (".GIT/config", ".Git/hooks/pre-commit"):
            reason = self.assertDenied(self.call("Write", file_path=str(self.root / path)), "checkout")
            self.assertIn(" is inside the git directory of alpha ", reason)

    def test_two_repos_on_one_folder_fail_validate(self):
        (self.root / "vault-link").symlink_to(self.root / "vault")
        text = (self.root / "factory.yml").read_text()
        (self.root / "factory.yml").write_text(text.replace(
            "  - {id: vault,", "  - {id: open, path: vault-link, kind: app, base_branch: main}\n  - {id: vault,"))
        self.assertAllowed(self.call("Read", file_path=str(self.root / "vault-link" / "key")))
        (entry,) = self.entries()
        self.assertIn("[guard-same-folder] repos 'open' and 'vault' are the same folder", json.loads(entry.read_text())["error"])

    def test_firmlink(self):
        data_volume = Path("/System/Volumes/Data" + str(self.root))
        if sys.platform != "darwin" or not data_volume.exists() or not os.path.samefile(data_volume, self.root):
            self.skipTest("no /System/Volumes/Data firmlink")
        self.assertDenied(self.call("Read", file_path=str(data_volume / "vault" / "key")), "never-read")
        self.assertDenied(self.call("Write", file_path=str(data_volume / "README.md")), "checkout")

    def test_symlinks_resolve(self):
        (self.tmp / "to-vault").symlink_to(self.root / "vault")
        (self.tmp / "to-key").symlink_to(self.root / "vault" / "key")
        (self.root / "notes").mkdir()
        (self.root / "notes" / "to-readme").symlink_to(self.root / "README.md")
        self.assertDenied(self.call("Read", file_path=str(self.tmp / "to-vault" / "key")), "never-read")
        self.assertDenied(self.call("Read", file_path=str(self.tmp / "to-key")), "never-read")
        self.assertDenied(self.call("Write", file_path=str(self.root / "notes" / "to-readme")), "checkout")

    def test_a_symlink_that_replaces_the_repo_after_the_cache(self):
        key = str(self.root / "vault" / "key")
        self.assertDenied(self.call("Read", file_path=key), "never-read")
        (self.root / "vault").rename(self.tmp / "secrets")
        (self.root / "vault").symlink_to(self.tmp / "secrets")
        self.assertEqual(len(self.entries()), 1)
        self.assertDenied(self.call("Read", file_path=key), "never-read")
        self.assertDenied(self.call("Read", file_path=str(self.tmp / "secrets" / "key")), "never-read")
        self.assertDenied(self.call("Bash", command="cat vault/key"), "never-read")

    def test_home(self):
        self.assertDenied(self.call("Read", file_path="~/alpha/vault/key", extra={"HOME": self.tmp}), "never-read")
        self.assertAllowed(self.call("Read", file_path="~/alpha/app/main.txt", extra={"HOME": self.tmp}))


class Bash(Project):
    def test_denials(self):
        for command in ("cat vault/key", 'cat "vault/key"', "tool --file=vault/key", f"cat {self.root}/vault/key",
                        "x=$(cat vault/key)", "head -c1 <vault/key"):
            self.assertDenied(self.call("Bash", command=command), "never-read")

    def test_cwd_inside_the_repo(self):
        self.assertDenied(self.call("Bash", command="cat key", cwd=self.root / "vault"), "never-read")
        self.assertDenied(self.call("Bash", command="ls", cwd=self.root / "vault"), "never-read")
        # Every word here resolves outside the repo, so only the cwd itself puts the call inside it.
        self.assertDenied(self.call("Bash", command="/bin/ls /", cwd=self.root / "vault"), "never-read")
        self.assertAllowed(self.call("Bash", command="/bin/ls /", cwd=self.root))

    def test_stated_misses(self):
        for command in ("cd vault && cat key", "grep -r token .", "ls vault", "cat $DIR/key", "cat va*/key"):
            self.assertAllowed(self.call("Bash", command=command))

    def test_edit_rules_are_not_checked(self):
        self.assertAllowed(self.call("Bash", command="sed -i '' s/a/b/ README.md old-copy/a.txt"))


class Escape(Project):
    def test_each_rule_name(self):
        readme, old, key = (str(self.root / p) for p in ("README.md", "old-copy/a.txt", "vault/key"))
        self.assertAllowed(self.call("Write", file_path=readme, extra={"FACTORY_GUARD_ALLOW": "checkout"}))
        self.assertDenied(self.call("Edit", file_path=old, extra={"FACTORY_GUARD_ALLOW": "checkout"}), "never-edit")
        self.assertAllowed(self.call("Edit", file_path=old, extra={"FACTORY_GUARD_ALLOW": "never-edit"}))
        self.assertDenied(self.call("Read", file_path=key, extra={"FACTORY_GUARD_ALLOW": "never-edit"}), "never-read")
        self.assertAllowed(self.call("Read", file_path=key, extra={"FACTORY_GUARD_ALLOW": "never-read"}))
        self.assertAllowed(self.call("Bash", command="cat vault/key", extra={"FACTORY_GUARD_ALLOW": "never-read"}))
        self.assertAllowed(self.call("Read", file_path=key, extra={"FACTORY_GUARD_ALLOW": "checkout, never-read"}))

    def test_all(self):
        for tool, path in (("Write", "README.md"), ("Edit", "old-copy/a.txt"), ("Read", "vault/key")):
            self.assertAllowed(self.call(tool, file_path=str(self.root / path), extra={"FACTORY_GUARD_ALLOW": "all"}))

    def test_unknown_name_is_ignored(self):
        self.assertDenied(self.call("Write", file_path=str(self.root / "README.md"),
                                    extra={"FACTORY_GUARD_ALLOW": "everything"}), "checkout")

    def test_allow_env(self):
        readme = str(self.root / "README.md")
        self.assertAllowed(self.call("Write", file_path=readme, extra={"ALPHA_ALLOW_EDITS": "1"}))
        self.assertDenied(self.call("Write", file_path=readme, extra={"ALPHA_ALLOW_EDITS": "0"}), "checkout")
        self.assertDenied(self.call("Edit", file_path=str(self.root / "old-copy" / "a.txt"),
                                    extra={"ALPHA_ALLOW_EDITS": "1"}), "never-edit")


class FailOpen(Project):
    def test_no_config(self):
        bare = self.tmp / "bare"
        bare.mkdir()
        self.assertAllowed(self.call("Read", file_path=str(bare / "x"), project=bare))
        self.assertFalse(self.data.exists())

    def test_each_config_name(self):
        for name in ("factory.yml", "docs/factory.yml", "factory/factory.yml"):
            project = self.tmp / ("p-" + name.replace("/", "-"))
            (project / name).parent.mkdir(parents=True)
            shutil.copy(ALPHA, project / name)
            (project / "vault").mkdir()
            out = self.call("Read", file_path=str(project / "vault" / "key"), project=project)
            reason = self.assertDenied(out, "never-read")
            self.assertIn(f"which {name} marks never: read", reason)

    def test_no_interpreter(self):
        # -S keeps site-packages off the path: no yaml for the hook's own interpreter, and no venv.
        out = self.call("Read", file_path=str(self.root / "vault" / "key"), flags=("-S",))
        self.assertAllowed(out)
        self.assertEqual(self.entries(), [])

    def test_invalid_config_is_cached_once(self):
        (self.root / "factory.yml").write_text(ALPHA.read_text().replace(
            "{id: app, path: app, kind: app, base_branch: main}",
            "{id: app, path: app, kind: app, base_branch: main, guard: {allow: [x]}}"))
        self.assertAllowed(self.call("Read", file_path=str(self.root / "vault" / "key")))
        entries = self.entries()
        self.assertEqual(len(entries), 1)
        entry = json.loads(entries[0].read_text())
        self.assertIn("[guard-kind]", entry["error"])
        before = entries[0].stat().st_mtime_ns
        # The second call reads the negative entry; with no interpreter it could not recompile anyway.
        self.assertAllowed(self.call("Read", file_path=str(self.root / "vault" / "key"), flags=("-S",)))
        self.assertEqual(self.entries(), entries)
        self.assertEqual(entries[0].stat().st_mtime_ns, before)

    def test_git_missing_from_path(self):
        empty = self.tmp / "empty-bin"
        empty.mkdir()
        extra = {"PATH": str(empty)}
        self.assertDenied(self.call("Read", file_path=str(self.root / "vault" / "key"), extra=extra), "never-read")
        self.assertAllowed(self.call("Write", file_path=str(self.root / "README.md"), extra=extra))
        self.assertEqual(self.entries(), [])  # a git that did not run is not cached as an answer

    def shim(self, action: str, command: str = "check-ignore") -> dict:
        """PATH with a git that passes everything through except one subcommand."""
        real = shutil.which("git")
        folder = self.tmp / f"shim-{command}"
        folder.mkdir(exist_ok=True)
        script = folder / "git"
        script.write_text(f'#!/bin/sh\ncase " $* " in *" {command} "*) {action};; esac\nexec "{real}" "$@"\n')
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        return {"PATH": f"{folder}{os.pathsep}{os.environ.get('PATH', '')}"}

    def test_rev_parse_failing_at_compile_is_not_kept(self):
        readme = str(self.root / "README.md")
        self.assertAllowed(self.call("Write", file_path=readme, extra=self.shim("exit 128", "rev-parse")))
        self.assertEqual(self.entries(), [])
        self.assertDenied(self.call("Write", file_path=readme), "checkout")

    def test_prepare_names_a_git_that_keeps_failing(self):
        refusal = 'echo "fatal: detected dubious ownership in repository" >&2; exit 128'
        code, out, err = self.hook("", args=("--prepare",), **self.shim(refusal, "rev-parse"))
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["systemMessage"],
                         f"factory guard recompiles its rules on every tool call because git fails in {self.root}: "
                         "fatal: detected dubious ownership in repository")
        self.assertEqual(self.hook("", args=("--prepare",)), (0, "", ""))  # git works: compiled and kept
        self.assertEqual(len(self.entries()), 1)

    def test_rev_parse_failing_at_compile_in_a_worktree_session(self):
        key = str(self.root / "vault" / "key")
        # Without git, R' is unknown, so the main checkout's vault is out of reach for that call.
        self.assertAllowed(self.call("Read", file_path=key, project=self.wt, extra=self.shim("exit 128", "rev-parse")))
        self.assertDenied(self.call("Read", file_path=key, project=self.wt), "never-read")

    def test_a_checkout_that_was_not_a_repo_at_compile(self):
        readme = str(self.root / "README.md")
        (self.root / ".git").rename(self.tmp / "git-away")
        self.assertAllowed(self.call("Write", file_path=readme))
        (self.tmp / "git-away").rename(self.root / ".git")
        (entry,) = self.entries()
        self.assertEqual(json.loads(entry.read_text())["common"][0], None)
        self.assertDenied(self.call("Write", file_path=readme), "checkout")

    def test_a_missing_dependency_is_not_cached(self):
        fake = self.tmp / "fake-site" / "jsonschema"
        fake.mkdir(parents=True)
        (fake / "__init__.py").write_text("")
        key = str(self.root / "vault" / "key")
        self.assertAllowed(self.call("Read", file_path=key, extra={"PYTHONPATH": fake.parent}))
        self.assertEqual(self.entries(), [])
        self.assertDenied(self.call("Read", file_path=key), "never-read")

    def test_a_crash_is_not_cached(self):
        fake = self.tmp / "fake-site" / "jsonschema"
        fake.mkdir(parents=True)
        (fake / "__init__.py").write_text("raise RuntimeError('boom')\n")  # bin/factory exits 1 with a traceback
        key = str(self.root / "vault" / "key")
        self.assertAllowed(self.call("Read", file_path=key, extra={"PYTHONPATH": fake.parent}))
        self.assertEqual(self.entries(), [])
        self.assertDenied(self.call("Read", file_path=key), "never-read")

    def test_a_yaml_error_is_cached_once(self):
        (self.root / "factory.yml").write_text("version: 2\nrepos: [\n")
        key = str(self.root / "vault" / "key")
        self.assertAllowed(self.call("Read", file_path=key))
        (entry,) = self.entries()
        self.assertIn("not valid YAML", json.loads(entry.read_text())["error"])
        before = entry.stat().st_mtime_ns
        self.assertAllowed(self.call("Read", file_path=key, flags=("-S",)))
        self.assertEqual(entry.stat().st_mtime_ns, before)

    def test_a_malformed_entry_recompiles(self):
        key = str(self.root / "vault" / "key")
        self.assertDenied(self.call("Read", file_path=key), "never-read")
        (entry,) = self.entries()
        for text in ("{}", '{"format": 1}', '{"format": 1, "guard": {"repos": []}}', "[]", ""):
            entry.write_text(text)
            self.assertDenied(self.call("Read", file_path=key), "never-read")
            self.assertIn('"guard"', entry.read_text())

    def test_git_call_that_exits_non_zero(self):
        extra = self.shim("exit 128")
        self.assertAllowed(self.call("Write", file_path=str(self.root / "README.md"), extra=extra))
        self.assertDenied(self.call("Write", file_path=str(self.root / "README.md")), "checkout")

    def test_git_call_that_times_out(self):
        extra = self.shim("sleep 5; exit 1")
        start = time.monotonic()
        self.assertAllowed(self.call("Write", file_path=str(self.root / "README.md"), extra=extra))
        self.assertLess(time.monotonic() - start, 4.5)

    def test_unwritable_cache_directory(self):
        self.data.mkdir()
        self.data.chmod(0o500)
        self.addCleanup(self.data.chmod, 0o700)
        self.assertDenied(self.call("Read", file_path=str(self.root / "vault" / "key")), "never-read")
        self.assertDenied(self.call("Write", file_path=str(self.root / "README.md")), "checkout")
        self.assertEqual(self.entries(), [])


class Cache(Project):
    def test_a_cache_hit_starts_no_child_process_and_imports_no_parser(self):
        key = str(self.root / "vault" / "key")
        self.assertDenied(self.call("Read", file_path=key), "never-read")
        payload = {"tool_name": "Read", "tool_input": {"file_path": key}, "cwd": str(self.root)}
        code, out, err = self.hook(payload, flags=("-X", "importtime"))
        self.assertEqual(code, 0)
        self.assertDenied(out, "never-read")
        imported = {line.rsplit("|", 1)[1].strip() for line in err.splitlines() if line.startswith("import time:")}
        self.assertIn("json", imported)  # the listing is real
        for module in ("yaml", "jsonschema", "subprocess", "hashlib"):
            self.assertNotIn(module, imported)

    def test_an_edited_config_recompiles(self):
        key = str(self.root / "vault" / "key")
        self.assertDenied(self.call("Read", file_path=key), "never-read")
        cfg = self.root / "factory.yml"
        cfg.write_text(cfg.read_text().replace("kind: secret, never: read", "kind: secret"))
        self.assertAllowed(self.call("Read", file_path=key))
        self.assertEqual(len(self.entries()), 2)

    def test_two_roots_with_the_same_bytes_get_two_entries(self):
        self.assertEqual((self.root / "factory.yml").read_bytes(), (self.wt / "factory.yml").read_bytes())
        self.call("Read", file_path=str(self.root / "README.md"))
        self.call("Read", file_path=str(self.wt / "README.md"), project=self.wt)
        self.assertEqual(len(self.entries()), 2)

    def test_the_entry_holds_what_factory_guard_json_prints(self):
        self.call("Read", file_path=str(self.root / "README.md"))
        (entry,) = self.entries()
        cached = json.loads(entry.read_text())
        code, out, err = run("guard", "--config", self.root / "factory.yml", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(cached["guard"], json.loads(out))
        self.assertEqual(cached["roots"], [str(self.root)])
        alpha = cached["guard"]["repos"].index(next(r for r in cached["guard"]["repos"] if r["id"] == "alpha"))
        self.assertEqual(cached["common"][alpha], str(self.root / ".git"))

    def test_a_worktree_entry_carries_the_main_checkout(self):
        self.call("Read", file_path=str(self.wt / "README.md"), project=self.wt)
        (entry,) = self.entries()
        self.assertEqual(json.loads(entry.read_text())["roots"], [str(self.wt), str(self.root)])

    def test_xdg_cache_when_plugin_data_is_unset(self):
        env = self.env()
        del env["CLAUDE_PLUGIN_DATA"]
        env["XDG_CACHE_HOME"] = str(self.tmp / "xdg")
        payload = {"tool_name": "Read", "tool_input": {"file_path": str(self.root / "vault" / "key")},
                   "cwd": str(self.root)}
        proc = subprocess.run([sys.executable, str(GUARD)], input=json.dumps(payload), capture_output=True,
                              text=True, env=env, timeout=30)
        self.assertDenied(proc.stdout, "never-read")
        self.assertEqual(len(list((self.tmp / "xdg" / "factory-guard").glob("*.json"))), 1)

    def test_the_key_carries_the_plugin_version(self):
        hook = load_hook()
        version = json.loads((REPO / ".claude-plugin" / "plugin.json").read_text())["version"]
        self.assertEqual(hook.plugin_version(), version)
        key = hook.cache_key(str(self.root), b"x")
        with mock.patch.object(hook, "plugin_version", return_value="0.0.0"):
            self.assertNotEqual(hook.cache_key(str(self.root), b"x"), key)

    @unittest.skipUnless(os.path.exists(SYSTEM_PYTHON), "no system python3")
    def test_a_cache_hit_on_the_system_python(self):
        key = str(self.root / "vault" / "key")
        self.assertDenied(self.call("Read", file_path=key), "never-read")
        self.assertDenied(self.call("Read", file_path=key, python=SYSTEM_PYTHON), "never-read")
        self.assertDenied(self.call("Write", file_path=str(self.root / "README.md"), python=SYSTEM_PYTHON),
                          "checkout")


class SessionStart(Project):
    def test_prepare_compiles_and_stays_quiet(self):
        code, out, _ = self.hook("", args=("--prepare",))
        self.assertEqual((code, out), (0, ""))
        self.assertEqual(len(self.entries()), 1)

    def test_prepare_names_a_config_error(self):
        (self.root / "factory.yml").write_text(ALPHA.read_text().replace("allow: [notes/, local.json]",
                                                                         "allow: [notes/, ../up]"))
        code, out, _ = self.hook("", args=("--prepare",))
        self.assertEqual(code, 0)
        message = json.loads(out)["systemMessage"]
        self.assertTrue(message.startswith("factory guard is off: factory.yml does not pass validate ("), message)
        self.assertIn("[guard-allow]", message)

    def test_prepare_names_a_missing_parser(self):
        code, out, _ = self.hook("", args=("--prepare",), flags=("-S",))
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)["systemMessage"].startswith("factory guard is off"), out)
        self.assertEqual(self.entries(), [])

    def test_build_does_nothing_when_a_parser_exists(self):
        code, out, _ = self.hook("", args=("--build",))
        self.assertEqual((code, out), (0, ""))
        self.assertFalse((self.data / "venv").exists())

    def test_no_config_no_output(self):
        bare = self.tmp / "bare"
        bare.mkdir()
        for args in (("--prepare",), ("--build",)):
            code, out, _ = self.hook("", project=bare, args=args, flags=("-S",))
            self.assertEqual((code, out), (0, ""))
        self.assertFalse(self.data.exists())

    def prepare_message(self):
        code, out, err = self.hook("", args=("--prepare",), flags=("-S",))
        self.assertEqual((code, err), (0, ""))
        return json.loads(out)["systemMessage"]

    def test_prepare_says_running_only_while_the_build_holds_the_lock(self):
        self.data.mkdir()
        self.assertIn("it builds in the background at session start", self.prepare_message())
        with open(self.data / "venv.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertIn("the build is running in the background", self.prepare_message())
        (self.data / "venv.failed").write_text("x\n")
        self.assertIn("the last build of its Python environment failed", self.prepare_message())

    def fake_venv(self, marker: str):
        """A venv whose python is a wrapper around this test's interpreter, which has both parsers."""
        python = self.data / "venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
        python.chmod(0o755)
        (self.data / "venv" / "factory-requirements.sha256").write_text(marker + "\n")

    def test_the_venv_compiles_for_a_hook_python_with_no_parser(self):
        key = str(self.root / "vault" / "key")
        self.fake_venv("0" * 64)  # a marker for other requirements: not used
        self.assertAllowed(self.call("Read", file_path=key, flags=("-S",)))
        self.assertEqual(self.entries(), [])
        (self.data / "venv" / "factory-requirements.sha256").write_text(REQUIREMENTS_SHA + "\n")
        self.assertDenied(self.call("Read", file_path=key, flags=("-S",)), "never-read")


class Inside(unittest.TestCase):
    """inside() alone: in a project the inode walk hands a sibling back to its parent repo, which
    hides a prefix test that ignores the separator."""

    def test_a_separator_boundary(self):
        inside = load_hook().inside
        self.assertTrue(inside("/p/vault/key", "/p/vault"))
        self.assertTrue(inside("/p/vault", "/p/vault"))
        self.assertFalse(inside("/p/vault", "/p/vault", strict=True))
        self.assertFalse(inside("/p/vault-notes.md", "/p/vault"))
        self.assertTrue(inside("/p/x", "/"))


class Build(unittest.TestCase):
    """build() in-process, with subprocess.run faked: no network."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(os.path.realpath(tmp.name)) / "plugin-data"
        self.data.mkdir()
        self.hook = load_hook()
        env = mock.patch.dict(os.environ, {"CLAUDE_PLUGIN_DATA": str(self.data)})
        env.start()
        self.addCleanup(env.stop)
        no_parser = mock.patch.object(self.hook, "interpreter", return_value=None)
        no_parser.start()
        self.addCleanup(no_parser.stop)
        (self.data / "venv.tmp-stale").mkdir()
        (self.data / "venv.old-1").mkdir()
        self.calls = []

    def run_build(self, pip_fails):
        def fake_run(cmd, **kwargs):
            self.calls.append(cmd)
            if cmd[1:3] == ["-m", "venv"]:
                (Path(cmd[3]) / "bin").mkdir(parents=True)
                (Path(cmd[3]) / "bin" / "python").write_text("")
            elif pip_fails:
                raise subprocess.CalledProcessError(1, cmd)
            return subprocess.CompletedProcess(cmd, 0)

        with mock.patch("subprocess.run", fake_run):
            self.hook.build()
        return sorted(p.name for p in self.data.iterdir())

    def test_a_build(self):
        (self.data / "venv.failed").write_text("x\n")
        self.assertEqual(self.run_build(pip_fails=False), ["venv", "venv-build.log", "venv.lock"])
        self.assertEqual((self.data / "venv" / "factory-requirements.sha256").read_text(), REQUIREMENTS_SHA + "\n")
        self.assertTrue((self.data / "venv" / "bin" / "python").is_file())
        pip = self.calls[1]
        self.assertEqual(pip[1:], ["-m", "pip", "install", "--disable-pip-version-check", "--require-hashes", "-r",
                                   str(REPO / "requirements.txt")])

    def test_a_failed_build(self):
        self.assertEqual(self.run_build(pip_fails=True), ["venv-build.log", "venv.failed", "venv.lock"])
        self.assertEqual((self.data / "venv.failed").read_text(), REQUIREMENTS_SHA + "\n")


class Launcher(Project):
    def run_sh(self, project, exit_code=0):
        bin_dir = self.tmp / "fake-bin"
        bin_dir.mkdir(exist_ok=True)
        marker = self.tmp / "python-started"
        fake = bin_dir / "python3"
        fake.write_text(f'#!/bin/sh\ntouch "{marker}"\nexit {exit_code}\n')
        fake.chmod(0o755)
        env = self.env(project, PATH=f"{bin_dir}{os.pathsep}/usr/bin:/bin", CLAUDE_PLUGIN_ROOT=REPO)
        proc = subprocess.run(["sh", str(GUARD_SH)], input="{}", capture_output=True, text=True, env=env,
                              cwd=str(project), timeout=30)
        self.assertEqual((proc.returncode, proc.stdout), (0, ""))
        started = marker.exists()
        if started:
            marker.unlink()
        return started

    def test_no_config_starts_no_python(self):
        bare = self.tmp / "bare"
        bare.mkdir()
        self.assertFalse(self.run_sh(bare))

    def test_each_config_name_starts_python(self):
        for name in ("factory.yml", "docs/factory.yml", "factory/factory.yml"):
            project = self.tmp / ("p-" + name.replace("/", "-"))
            (project / name).parent.mkdir(parents=True)
            (project / name).write_text("version: 2\n")
            self.assertTrue(self.run_sh(project), name)

    def test_a_python_exit_never_reaches_claude_code(self):
        for code in (1, 2):
            self.assertTrue(self.run_sh(self.root, exit_code=code))  # run_sh asserts the launcher exited 0

    def test_the_real_launcher_denies(self):
        env = self.env(CLAUDE_PLUGIN_ROOT=REPO)
        env["PATH"] = f"{Path(sys.executable).parent}{os.pathsep}{env.get('PATH', '')}"
        payload = {"tool_name": "Read", "tool_input": {"file_path": str(self.root / "vault" / "key")},
                   "cwd": str(self.root)}
        proc = subprocess.run(["sh", str(GUARD_SH)], input=json.dumps(payload), capture_output=True, text=True,
                              env=env, timeout=30)
        self.assertEqual(proc.returncode, 0)
        self.assertDenied(proc.stdout, "never-read")


class GuardCommand(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def config(self, old: str, new: str) -> Path:
        path = self.dir / "factory.yml"
        text = ALPHA.read_text()
        self.assertIn(old, text)
        path.write_text(text.replace(old, new))
        return path

    def test_two_repos_on_one_folder(self):
        (self.dir / "vault").mkdir()
        (self.dir / "vault-link").symlink_to(self.dir / "vault")
        variants = ["vault-link", "vault"]
        if (self.dir / "VAULT").exists():  # a case-insensitive volume
            variants.append("Vault")
        for path in variants:
            line = "  - {id: open, path: %s, kind: app, base_branch: main}\n" % path
            config = self.config("  - {id: vault,", line + "  - {id: vault,")
            for command in ("guard", "validate"):
                args = (command, "--config", config) if command == "guard" else (command, config)
                code, _, err = run(*args)
                self.assertEqual(code, 1, err)
                self.assertIn(
                    f"error: repos[4].path: [guard-same-folder] repos 'open' and 'vault' are the same folder "
                    f"({Path(os.path.realpath(self.dir)) / 'vault'}); the guard hook cannot tell which one owns a path "
                    "in it", err)
        docs = self.dir / "docs"
        docs.mkdir()
        (docs / "factory.yml").write_text(config.read_text())
        code, _, err = run("guard", "--config", docs / "factory.yml")
        self.assertEqual(code, 1, err)  # docs/factory.yml resolves repo paths against the folder above docs
        config = self.config("  - {id: vault,", "  - {id: vault,")
        self.assertEqual(run("guard", "--config", config)[0], 0)

    def test_rules(self):
        code, out, err = run("guard", "--config", ALPHA)
        self.assertEqual(code, 0, err)
        self.assertEqual(out.splitlines(), [
            f"guard: 3 rules from {ALPHA}",
            "checkout    alpha .  allow: notes/, local.json  allow_env: ALPHA_ALLOW_EDITS",
            "never-edit  old-copy old-copy",
            "never-read  vault vault",
        ])

    def test_zero_rules_on_the_default(self):
        code, out, err = run("guard", "--config", DEFAULT)
        self.assertEqual((code, out), (0, f"guard: 0 rules from {DEFAULT}\n"), err)

    def test_reads_version_1(self):
        code, out, err = run("guard", "--config", V1_DEFAULT)
        self.assertEqual(code, 0, err)
        self.assertTrue(out.startswith("guard: 0 rules from "), out)

    def test_discovers_the_config(self):
        shutil.copy(ALPHA, self.dir / "factory.yml")
        code, out, _ = run("guard", cwd=self.dir)
        self.assertEqual(code, 0)
        self.assertRegex(out.splitlines()[0], r"^guard: 3 rules from \S*/factory\.yml$")
        self.assertNotIn("factory/factory.yml", out)
        (self.dir / "factory.yml").unlink()
        (self.dir / "factory").mkdir()
        shutil.copy(ALPHA, self.dir / "factory" / "factory.yml")
        code, out, _ = run("guard", cwd=self.dir)
        self.assertEqual(code, 0)
        self.assertRegex(out.splitlines()[0], r"^guard: 3 rules from \S*/factory/factory\.yml$")

    def test_exit_1_on_validation_errors(self):
        code, out, err = run("guard", "--config", FIXTURES / "bad-semantic.yml")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn(": error: ", err)

    def test_exit_2(self):
        code, _, err = run("guard", "--config", self.dir / "nope.yml")
        self.assertEqual(code, 2)
        self.assertIn("no such file", err)
        code, _, err = run("guard", "--config", FIXTURES / "bad-yaml.yml")
        self.assertEqual(code, 2)
        self.assertIn("not valid YAML", err)
        code, _, _ = run("guard", "--nope")
        self.assertEqual(code, 2)
        code, _, err = run("guard", cwd=self.dir)
        self.assertEqual(code, 2)
        self.assertIn("factory/factory.yml", err)

    def test_exit_3(self):
        code, _, err = run("guard", "--config", FIXTURES / "bad-version.yml")
        self.assertEqual(code, 3)
        self.assertIn("unsupported version 3", err)

    def test_json(self):
        code, out, err = run("guard", "--config", ALPHA, "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {"format": 1, "repos": [
            {"id": "alpha", "path": ".", "kind": "orchestrator", "never": None, "allow": ["notes/", "local.json"],
             "allow_env": "ALPHA_ALLOW_EDITS"},
            {"id": "app", "path": "app", "kind": "app", "never": None, "allow": [], "allow_env": None},
            {"id": "old-copy", "path": "old-copy", "kind": "stale", "never": "edit", "allow": [], "allow_env": None},
            {"id": "vault", "path": "vault", "kind": "secret", "never": "read", "allow": [], "allow_env": None},
        ]})

    def test_guard_kind(self):
        path = self.config("{id: app, path: app, kind: app, base_branch: main}",
                           "{id: app, path: app, kind: app, base_branch: main, guard: {allow: [x/]}}")
        code, _, err = run("validate", path)
        self.assertEqual(code, 1)
        self.assertIn("repos[1].guard: [guard-kind]", err)

    def test_guard_allow(self):
        for bad in ('""', "/abs", "../up", "a/../b"):
            path = self.config("allow: [notes/, local.json]", f"allow: [notes/, {bad}]")
            code, _, err = run("validate", path)
            self.assertEqual(code, 1, bad)
            self.assertIn("repos[0].guard.allow[1]: [guard-allow]", err)

    def test_guard_allow_env(self):
        path = self.config("allow_env: ALPHA_ALLOW_EDITS", "allow_env: FACTORY_GUARD_ALLOW")
        code, _, err = run("validate", path)
        self.assertEqual(code, 1)
        self.assertIn("repos[0].guard.allow_env: [guard-allow-env]", err)
        for name in ("SHLVL", "PATH", "HOME", "PWD", "USER", "SHELL", "TERM", "LANG"):
            path = self.config("allow_env: ALPHA_ALLOW_EDITS", f"allow_env: {name}")
            code, _, err = run("validate", path)
            self.assertEqual(code, 0, err)
            self.assertIn(f"repos[0].guard.allow_env: {name} is a shell variable", err)
            self.assertEqual(run("validate", path, "--strict")[0], 1)

    def test_guard_schema(self):
        path = self.config("allow_env: ALPHA_ALLOW_EDITS", "allow_env: alpha")
        self.assertEqual(run("validate", path)[0], 1)
        path = self.config("allow_env: ALPHA_ALLOW_EDITS", "allow_env: A, deny: [x]")
        self.assertEqual(run("validate", path)[0], 1)

    def test_v1_takes_no_guard_key(self):
        schema = json.loads((REPO / "schema" / "factory.v1.schema.json").read_text())
        self.assertNotIn("guard", json.dumps(schema["$defs"]["repo"]))


class Shape(unittest.TestCase):
    def test_hooks_json(self):
        hooks = json.loads(HOOKS_JSON.read_text())["hooks"]
        self.assertEqual(set(hooks), {"PreToolUse", "SessionStart"})
        (pre,) = hooks["PreToolUse"]
        self.assertEqual(pre["matcher"], "Read|Edit|Write|NotebookEdit|Grep|Glob|Bash")
        commands = []
        for groups in hooks.values():
            for group in groups:
                for h in group["hooks"]:
                    self.assertEqual(h["type"], "command")
                    self.assertNotIn("onFailure", h)
                    commands.append((h["command"], h["timeout"], h.get("async", False)))
        self.assertEqual(sorted(commands), sorted([
            ('sh "${CLAUDE_PLUGIN_ROOT}/hooks/guard.sh"', 10, False),
            ('sh "${CLAUDE_PLUGIN_ROOT}/hooks/guard.sh" --prepare', 10, False),
            ('sh "${CLAUDE_PLUGIN_ROOT}/hooks/guard.sh" --build', 120, True),
        ]))
        for group in hooks["SessionStart"]:
            self.assertEqual(group["matcher"], "startup|resume")
        for command, _, _ in commands:
            for rel in re.findall(r"\$\{CLAUDE_PLUGIN_ROOT\}/([^\"\s]+)", command):
                self.assertTrue((REPO / rel).is_file(), rel)

    def test_config_names_match_bin_factory(self):
        tree = ast.parse((REPO / "lib" / "factory" / "common.py").read_text())
        names = next(ast.literal_eval(node.value) for node in tree.body if isinstance(node, ast.Assign)
                     and any(getattr(t, "id", None) == "CONFIG_NAMES" for t in node.targets))
        guard = ast.parse(GUARD.read_text())
        hook_names = next(ast.literal_eval(node.value) for node in guard.body if isinstance(node, ast.Assign)
                          and any(getattr(t, "id", None) == "CONFIG_NAMES" for t in node.targets))
        self.assertEqual(hook_names, names)
        launcher = GUARD_SH.read_text()
        for name in names:
            self.assertIn(f'"$d/{name}"', launcher)

    def test_python_39_syntax(self):
        ast.parse(GUARD.read_text(), feature_version=(3, 9))

    def test_standard_library_only_and_no_subprocess_in_bin_factory(self):
        guard = ast.parse(GUARD.read_text())
        modules = {node.module if isinstance(node, ast.ImportFrom) else alias.name for node in ast.walk(guard)
                   if isinstance(node, (ast.Import, ast.ImportFrom)) for alias in node.names}
        self.assertLessEqual(modules, {"_sha2", "_sha256", "hashlib", "json", "os", "sys", "subprocess", "fcntl",
                                       "importlib.util", "shutil", "tempfile"})
        top = {alias.name for node in guard.body if isinstance(node, ast.Import) for alias in node.names}
        self.assertEqual(top, {"json", "os", "sys"})
        # `factory derive` runs git through _git; `factory bench` runs git through _git_run and probes
        # through cmd_bench_probe; `factory guard` runs none.
        py_files = [REPO / "bin" / "factory", *sorted((REPO / "lib" / "factory").glob("*.py"))]
        users = set()
        for path in py_files:
            tree = ast.parse(path.read_text())
            users |= {fn.name for fn in ast.walk(tree) if isinstance(fn, ast.FunctionDef)
                      and any(isinstance(n, ast.Name) and n.id == "subprocess" for n in ast.walk(fn))}
        self.assertEqual(users, {"_git", "_git_run", "cmd_bench_probe"})
        guard_tree = ast.parse((REPO / "lib" / "factory" / "guard_cmd.py").read_text())
        guard_cmd = next(fn for fn in ast.walk(guard_tree) if isinstance(fn, ast.FunctionDef) and fn.name == "cmd_guard")
        self.assertFalse({n.id for n in ast.walk(guard_cmd) if isinstance(n, ast.Name)}
                         & {"_git", "_git_run", "cmd_bench_probe", "subprocess"})

    def test_the_default_comparison_drops_only_the_example_comments(self):
        from tests import helpers

        text = DEFAULT.read_text()
        self.assertIn(helpers.GUARD_EXAMPLE[0], text)
        with tempfile.TemporaryDirectory() as tmp:
            edited = Path(tmp) / "default.yml"
            edited.write_text(text.replace("#     kind: orchestrator\n", "      kind: orchestrator\n"))
            with mock.patch.object(helpers, "DEFAULT", edited):
                self.assertIn("      kind: orchestrator\n", helpers.default_minus_hand_edits())
        self.assertNotIn(helpers.GUARD_EXAMPLE[0], helpers.default_minus_hand_edits())
        self.assertNotIn(helpers.GUARD_EXAMPLE[1], helpers.default_minus_hand_edits())

    def test_bench_targets_match_the_spec(self):
        bench = (REPO / "tests" / "bench_guard.py").read_text()
        for target in ("40", "75", "300"):
            self.assertIn(target, bench)


if __name__ == "__main__":
    unittest.main()
