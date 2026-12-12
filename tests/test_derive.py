"""factory derive, the path glob dialect, and the glob checks in validate --root."""
import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path

import yaml

from tests.helpers import DEFAULT, FACTORY, FIXTURES, V1_DEFAULT, run

DERIVE = FIXTURES / "v2" / "derive.yml"
MULTI = FIXTURES / "multi.yml"
V044 = FIXTURES / "v044"
SHAPES_V2 = FIXTURES / "v2" / "gates-shapes.yml"
GIT_ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
GIT_ID = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]


def load_factory():
    loader = SourceFileLoader("factory_cli", str(FACTORY))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("factory_cli", loader))
    loader.exec_module(module)
    return module


def git(cwd, *args) -> str:
    proc = subprocess.run(["git", *GIT_ID, *args], cwd=cwd, capture_output=True, text=True,
                          env={**os.environ, **GIT_ENV})
    if proc.returncode:
        raise AssertionError(f"git {' '.join(args)}: {proc.stderr}")
    return proc.stdout


class Tmp(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.dir = Path(self._dir.name)

    def write(self, name: str, text: str = "x\n") -> Path:
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def config(self, mutate=None, base=DERIVE, name="factory.yml") -> Path:
        data = yaml.safe_load(base.read_text())
        if mutate:
            mutate(data)
        return self.write(name, yaml.safe_dump(data, sort_keys=False, allow_unicode=True))

    def derive(self, *files, facts=(), config=DERIVE, extra=()):
        listing = self.write("changed.txt", "".join(f"{f}\n" for f in files))
        args = ["derive", "--config", config, "--files", listing]
        for f in facts:
            args += ["--fact", f]
        return run(*args, *extra)

    def derive_json(self, *files, facts=(), config=DERIVE):
        code, out, err = self.derive(*files, facts=facts, config=config, extra=("--json",))
        self.assertEqual(code, 0, err)
        return json.loads(out)


# --------------------------------------------------------------------------
# The glob dialect
# --------------------------------------------------------------------------

VECTORS = [
    ("alpha-app/src/parser/**", "alpha-app/src/parser/lex.kt", True),
    ("alpha-app/src/parser/**", "alpha-app/src/parser/a/b/lex.kt", True),
    ("alpha-app/src/parser/**", "alpha-app/src/parser", False),
    ("alpha-app/src/parser/", "alpha-app/src/parser/lex.kt", True),
    ("alpha-app/src/*.kt", "alpha-app/src/a.kt", True),
    ("alpha-app/src/*.kt", "alpha-app/src/ui/a.kt", False),
    ("alpha-app/**/*.kt", "alpha-app/a.kt", True),
    ("**/Parser.swift", "Parser.swift", True),
    ("**/Parser.swift", "beta-app/Sources/Parser.swift", True),
    ("src/*.kt", "alpha-app/src/a.kt", False),
    ("./alpha-app/*.md", "alpha-app/README.md", True),
    ("alpha-app/README.md", "alpha-app/readme.md", False),
    ("alpha-app/*", "alpha-app/.env", True),
    ("alpha-app/**.kt", "alpha-app/src/a.kt", False),
    ("/alpha-app/**", "alpha-app/a.kt", False),
    ("alpha-app/../beta-app/**", "beta-app/a.kt", False),
    ("alpha-app/{a,b}.kt", "alpha-app/a.kt", False),
]

# Beyond the spec's table: character classes, and globs that must not raise.
MORE = [
    ("alpha-app/[ab].kt", "alpha-app/a.kt", True),
    ("alpha-app/[a-c].kt", "alpha-app/b.kt", True),
    ("alpha-app/[!ab].kt", "alpha-app/a.kt", False),
    ("alpha-app/[!ab].kt", "alpha-app/c.kt", True),
    ("alpha-app[/]a.kt", "alpha-app/a.kt", False),
    ("alpha-app/[!x]a.kt", "alpha-app//a.kt", False),
    ("alpha-app/?.kt", "alpha-app/a.kt", True),
    ("alpha-app?a.kt", "alpha-app/a.kt", False),
    ("alpha-app/[a.kt", "alpha-app/[a.kt", True),
    ("alpha-app/[z-a].kt", "alpha-app/b.kt", False),
    ("alpha-app/[[a].kt", "alpha-app/[.kt", True),
    ("alpha-app/[a-].kt", "alpha-app/-.kt", True),
    ("alpha-app/[]a].kt", "alpha-app/].kt", True),
    ("alpha-app/a\\b.kt", "alpha-app/a\\b.kt", True),
    ("!alpha-app/a.kt", "alpha-app/a.kt", False),
    ("!alpha-app/a.kt", "!alpha-app/a.kt", True),
    ("alpha-app/a.kt", "./alpha-app/a.kt", True),
    ("**", "alpha-app/a.kt", True),
    ("alpha-app/**/b/**", "alpha-app/b/c.kt", True),
    ("alpha-app/*/", "alpha-app/src/a/b.kt", True),
    ("alpha-app/(a|b).kt", "alpha-app/a.kt", False),
    ("alpha-app/**/**", "alpha-app/a.kt", True),
    ("alpha-app/**/", "alpha-app/src/a.kt", True),
    ("**/", "a.kt", True),
    ("alpha-app/**/**/b.kt", "alpha-app/b.kt", True),
    ("alpha-app/**/**/b.kt", "alpha-app/x/y/b.kt", True),
    ("alpha-app/a+.kt", "alpha-app/a+.kt", True),
]


class Globs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        load_factory()
        from factory import globs as globs_mod
        cls.factory = globs_mod

    def check(self, rows):
        for glob, path, want in rows:
            with self.subTest(glob=glob, path=path):
                self.assertIs(self.factory.glob_match(glob, path), want)

    def test_vectors(self):
        self.check(VECTORS)

    def test_more_vectors(self):
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("error")  # a FutureWarning from re would fail here
            self.check(MORE)

    def test_translation_is_whole_path(self):
        self.check([
            ("a/*.kt", "x/a/b.kt", False),
            ("a/*.kt", "a/b.kt/c", False),
            ("a/b.kt", "a/b.kt.orig", False),
            ("a/b.kt", "xa/b.kt", False),
        ])

    def test_a_newline_is_an_ordinary_character(self):
        self.check([
            ("a/**", "a/b\nc", True),
            ("a/*", "a/b\nc", True),
            ("a/?", "a/\n", True),
            ("a/b?c", "a/b\nc", True),
            ("**", "\n", True),
        ])

    def test_a_class_never_matches_a_slash(self):
        self.check([
            ("a[--0]b", "a/b", False),  # the range '-'..'0' spans '/'
            ("a[--0]b", "a.b", True),
            ("a[!x]b", "a/b", False),
            ("a[^x]b", "a^b", True),  # only '!' negates; '^' is a member
            ("a[^x]b", "a/b", False),
            ("a[^x]b", "ayb", False),
        ])

    def test_may_reach_under_a_directory(self):
        cases = [
            ("alpha-app/src/ui/**", "alpha-app/src/ui", True),
            ("alpha-app/*/ui/*.swift", "alpha-app/src", True),
            ("**/*.swift", "alpha-app/src/ui", True),
            ("alpha-app/src/ui", "alpha-app/src/ui", False),  # the directory itself, not a file in it
            ("beta-app/**", "alpha-app/src/ui", False),
            ("alpha-app/src/ux/**", "alpha-app/src/ui", False),
            ("alpha-app/**", ".", True),
        ]
        for glob, directory, want in cases:
            with self.subTest(glob=glob, directory=directory):
                self.assertIs(self.factory.glob_compile(glob).may_reach_under(directory), want)

    def test_matching_time_is_bounded(self):
        """Globs a regex engine backtracks on; each must finish well inside two seconds."""
        import sys
        cases = [
            ("src/" + "*a" * 6 + "*b", "src/" + "a" * 254),
            ("**/x/" * 4 + "nope", "/".join(["x"] * 500)),
            ("**/" * 8 + "*a" * 6 + "*b", "/".join(["a" * 40] * 60)),
        ]
        script = (
            "import importlib.util, sys, time\n"
            "from importlib.machinery import SourceFileLoader\n"
            "loader = SourceFileLoader('f', sys.argv[1])\n"
            "m = importlib.util.module_from_spec(importlib.util.spec_from_loader('f', loader))\n"
            "loader.exec_module(m)\n"
            "t = time.monotonic(); r = m.glob_match(sys.argv[2], sys.argv[3])\n"
            "print(r, time.monotonic() - t)\n"
        )
        for glob, path in cases:
            with self.subTest(glob=glob):
                try:
                    proc = subprocess.run([sys.executable, "-c", script, str(FACTORY), glob, path],
                                          capture_output=True, text=True, timeout=10)
                except subprocess.TimeoutExpired:
                    self.fail(f"{glob} took more than 10s")
                result, seconds = proc.stdout.split()
                self.assertEqual(result, "False", proc.stderr)
                self.assertLess(float(seconds), 2.0)


# --------------------------------------------------------------------------
# derive on the fixture, with --files
# --------------------------------------------------------------------------

PARSER = "alpha-app/src/parser/lex.kt"
UI = "alpha-app/src/ui/Home.kt"
BETA = "beta-app/Sources/Main.swift"
README = "README.md"


class Derive(Tmp):
    def test_hit_raises_an_absent_fact(self):
        code, out, err = self.derive(PARSER)
        self.assertEqual(code, 0, err)
        self.assertEqual(out, "--fact touches_hotspot=true\n")
        self.assertIn(
            f"derive: touches_hotspot=true: {PARSER} matches hotspots[0].paths.alpha[0] (alpha-app/src/parser/**)",
            err)
        self.assertEqual(self.derive_json(PARSER)["facts"]["touches_hotspot"]["source"], "derived")

    def test_no_hit_prints_no_line(self):
        code, out, err = self.derive(README)
        self.assertEqual(code, 0, err)
        self.assertEqual(out, "")
        self.assertIn("derive: on_both_platforms: no match in 1 changed file(s)", err)
        facts = self.derive_json(README)["facts"]
        for name in ("touches_hotspot", "ui_change", "on_both_platforms"):
            self.assertEqual(facts[name]["value"], None)
            self.assertEqual(facts[name]["source"], "none")
            self.assertEqual(facts[name]["hits"], [])

    def test_no_hit_never_prints_false(self):
        cfg = self.config(lambda d: d["facts"]["ui_change"].update(default=True))
        code, out, err = self.derive(README, config=cfg)
        self.assertEqual(code, 0, err)
        self.assertNotIn("ui_change", out)
        self.assertNotIn("=false", out)

    def test_explicit_true_stays_true_without_a_hit(self):
        code, out, err = self.derive(README, facts=["ui_change=true"])
        self.assertEqual(code, 0, err)
        self.assertEqual(out, "--fact ui_change=true\n")
        fact = self.derive_json(README, facts=["ui_change=true"])["facts"]["ui_change"]
        self.assertEqual((fact["value"], fact["source"], fact["explicit"]), (True, "explicit", True))

    def test_explicit_false_stays_false_without_a_hit(self):
        code, out, err = self.derive(README, facts=["ui_change=false"])
        self.assertEqual(code, 0, err)
        self.assertEqual(out, "--fact ui_change=false\n")
        fact = self.derive_json(README, facts=["ui_change=false"])["facts"]["ui_change"]
        self.assertEqual((fact["value"], fact["source"], fact["explicit"]), (False, "explicit", False))

    def test_explicit_false_is_raised_by_a_hit(self):
        code, out, err = self.derive(UI, facts=["ui_change=false"])
        self.assertEqual(code, 0, err)
        self.assertEqual(out, "--fact ui_change=true\n")
        self.assertIn(
            f"derive: ui_change=true: raised from --fact ui_change=false: {UI} matches "
            "facts.ui_change.derive.paths[0] (alpha-app/src/ui/**)", err)
        data = self.derive_json(UI, facts=["ui_change=false"])
        self.assertEqual(data["raised"], ["ui_change"])
        fact = data["facts"]["ui_change"]
        self.assertEqual((fact["value"], fact["source"], fact["explicit"]), (True, "raised", False))
        self.assertEqual(fact["hits"], [{"where": "facts.ui_change.derive.paths[0]", "glob": "alpha-app/src/ui/**",
                                         "file": UI, "files": 1}])

    def test_fact_without_a_rule_passes_through(self):
        code, out, err = self.derive(PARSER, facts=["from_written_spec=false"])
        self.assertEqual(code, 0, err)
        self.assertEqual(out, "--fact touches_hotspot=true\n--fact from_written_spec=false\n")
        code, out, _ = self.derive(README)
        self.assertNotIn("from_written_spec", out)
        self.assertNotIn("from_written_spec", self.derive_json(README)["facts"])

    def test_platforms_rule_needs_two_platforms(self):
        code, out, err = self.derive(UI, "alpha-app/build.gradle")
        self.assertEqual(code, 0, err)
        self.assertNotIn("on_both_platforms", out)
        self.assertEqual(self.derive_json(UI)["facts"]["on_both_platforms"]["source"], "none")
        code, out, err = self.derive(UI, BETA)
        self.assertEqual(code, 0, err)
        self.assertIn("--fact on_both_platforms=true\n", out)
        hits = self.derive_json(UI, BETA)["facts"]["on_both_platforms"]["hits"]
        self.assertEqual([h["where"] for h in hits], ["platforms.paths.alpha[0]", "platforms.paths.beta[0]"])

    def test_platforms_rule_skips_x_keys(self):
        code, out, err = self.derive(UI, "docs/a.md")
        self.assertEqual(code, 0, err)
        self.assertNotIn("on_both_platforms", out)

    def test_hotspot_rule_reads_every_platform_and_skips_x_keys(self):
        for path, where in (("beta-app/Sources/Parser/P.swift", "hotspots[0].paths.beta[0]"),
                            ("beta-app/Sources/Codec/C.swift", "hotspots[1].paths.beta[0]")):
            with self.subTest(path=path):
                code, out, err = self.derive(path)
                self.assertEqual(code, 0, err)
                self.assertIn("--fact touches_hotspot=true\n", out)
                self.assertEqual(self.derive_json(path)["facts"]["touches_hotspot"]["hits"][0]["where"], where)
        code, out, err = self.derive("docs/a.md")
        self.assertEqual(code, 0, err)
        self.assertNotIn("touches_hotspot", out)

    def test_hits_count_files_per_glob(self):
        hits = self.derive_json(UI, "alpha-app/src/ui/A.kt", "alpha-app/src/ui/B.kt")["facts"]["ui_change"]["hits"]
        self.assertEqual(hits, [{"where": "facts.ui_change.derive.paths[0]", "glob": "alpha-app/src/ui/**",
                                 "file": "alpha-app/src/ui/A.kt", "files": 3}])

    def test_output_feeds_plan(self):
        code, out, err = self.derive(UI, facts=["ui_change=false"])
        self.assertEqual(code, 0, err)
        code, raised, err = run("plan", "--config", DERIVE, "--ask", "change", *out.split())
        self.assertEqual(code, 0, err)
        code, before, err = run("plan", "--config", DERIVE, "--ask", "change", "--fact", "ui_change=false")
        self.assertEqual(code, 0, err)
        self.assertIn("verify", raised)
        self.assertNotIn("verify", before)

    def test_output_feeds_preflight(self):
        spec = self.write("spec.md", "GOAL: a\n\nDONE MEANS: b\n\nNEVER: c\n\nOWNER: d\n")
        code, out, err = self.derive(UI, facts=["ui_change=false"])
        self.assertEqual(code, 0, err)
        code, flight, _ = run("preflight", spec, "--config", DERIVE, *out.split())
        self.assertIn("check ui-exercised: evidence missing", flight)
        code, flight, _ = run("preflight", spec, "--config", DERIVE, "--fact", "ui_change=false")
        self.assertIn("check ui-exercised: not applicable", flight)

    def test_lines_follow_facts_order(self):
        code, out, err = self.derive(PARSER, UI, BETA, facts=["from_written_spec=true", "behavior_change=false"])
        self.assertEqual(code, 0, err)
        self.assertEqual(out, "--fact touches_hotspot=true\n--fact ui_change=true\n--fact on_both_platforms=true\n"
                              "--fact behavior_change=false\n--fact from_written_spec=true\n")

    def test_last_repeated_fact_wins(self):
        code, out, err = self.derive(README, facts=["ui_change=true", "ui_change=false"])
        self.assertEqual(code, 0, err)
        self.assertEqual(out, "--fact ui_change=false\n")

    def test_json_shape(self):
        code, out, err = self.derive(PARSER, UI, facts=["ui_change=false", "from_written_spec=false"],
                                     extra=("--json",))
        self.assertEqual(code, 0, err)
        self.assertNotIn("derive:", err)
        data = json.loads(out)
        self.assertEqual(set(data), {"files", "args", "raised", "facts"})
        self.assertEqual(data["files"], 2)
        self.assertEqual(data["args"], ["--fact", "touches_hotspot=true", "--fact", "ui_change=true",
                                        "--fact", "from_written_spec=false"])
        self.assertEqual(data["raised"], ["ui_change"])
        self.assertEqual(list(data["facts"]), ["touches_hotspot", "ui_change", "on_both_platforms", "from_written_spec"])
        for fact in data["facts"].values():
            self.assertEqual(set(fact), {"value", "source", "explicit", "hits"})
        self.assertEqual(data["facts"]["touches_hotspot"], {
            "value": True, "source": "derived", "explicit": None,
            "hits": [{"where": "hotspots[0].paths.alpha[0]", "glob": "alpha-app/src/parser/**", "file": PARSER,
                      "files": 1}]})
        self.assertEqual(data["facts"]["from_written_spec"],
                         {"value": False, "source": "explicit", "explicit": False, "hits": []})
        self.assertEqual(data["facts"]["on_both_platforms"],
                         {"value": None, "source": "none", "explicit": None, "hits": []})

    def test_no_rules_at_all(self):
        code, out, err = self.derive("src/ui/a.kt", facts=["ui_change=true"], config=DEFAULT)
        self.assertEqual(code, 0, err)
        self.assertEqual(out, "--fact ui_change=true\n")
        code, out, err = self.derive("src/ui/a.kt", config=DEFAULT)
        self.assertEqual((code, out), (0, ""), err)

    def test_v1_config_passes_explicit_facts_through(self):
        code, out, err = self.derive("alpha-app/src/parser/lex.kt", "beta-app/x.swift", config=MULTI,
                                     facts=["copy_flag_or_config_only=false"])
        self.assertEqual(code, 0, err)
        self.assertEqual(out, "--fact copy_flag_or_config_only=false\n")
        code, out, err = run("derive", "--config", V1_DEFAULT, "--files", self.write("f.txt", "a\n"))
        self.assertEqual((code, out), (0, ""), err)

    def test_undeclared_fact_exits_2(self):
        code, _, err = self.derive(README, facts=["nope=true"])
        self.assertEqual(code, 2)
        self.assertIn("nope", err)
        code, _, err = self.derive(README, facts=["ui_change=maybe"])
        self.assertEqual(code, 2)

    def test_invalid_config_exits_1(self):
        cfg = self.config(lambda d: d["facts"]["ui_change"]["derive"].update({"from": "hotspots"}))
        code, out, err = self.derive(README, config=cfg)
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("[derive]", err)

    def test_unsupported_version_exits_3(self):
        cfg = self.config(lambda d: d.update(version=9))
        self.assertEqual(self.derive(README, config=cfg)[0], 3)

    def test_input_mode_is_required_and_single(self):
        listing = self.write("changed.txt", f"{README}\n")
        code, out, err = run("derive", "--config", DERIVE)
        self.assertEqual((code, out), (2, ""))
        self.assertIn("--base", err)
        for extra in (("--base", "main"), ("--repo", "alpha-app=main")):
            with self.subTest(extra=extra):
                code, out, err = run("derive", "--config", DERIVE, "--files", listing, *extra)
                self.assertEqual((code, out), (2, ""), err)
        code, _, _ = run("derive", "--config", DERIVE, "--base", "main", "--repo", "alpha-app=main")
        self.assertEqual(code, 2)

    def test_files_that_cannot_be_read_exit_2(self):
        for path in (self.dir / "absent.txt", self.dir, self.dir / ("n" * 300)):
            with self.subTest(path=str(path)[:40]):
                code, out, err = run("derive", "--config", DERIVE, "--files", path)
                self.assertEqual((code, out), (2, ""), err)
                self.assertIn("factory: ", err)
                self.assertNotIn("Traceback", err)
        bad = self.dir / "latin1.txt"
        bad.write_bytes(b"alpha-app/caf\xe9.kt\n")
        code, out, err = run("derive", "--config", DERIVE, "--files", bad)
        self.assertEqual((code, out), (2, ""), err)
        self.assertIn("UTF-8", err)
        self.assertNotIn("Traceback", err)

    def test_writes_no_file(self):
        before = sorted(p.name for p in self.dir.iterdir())
        self.derive(PARSER)
        self.derive(PARSER, extra=("--json",))
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), sorted(set(before) | {"changed.txt"}))


# --------------------------------------------------------------------------
# Changed files: --files from stdin, and the git modes
# --------------------------------------------------------------------------


class ChangedFiles(Tmp):
    def repo(self, name: str = "work") -> Path:
        root = self.dir / name
        root.mkdir(parents=True, exist_ok=True)
        git(root, "init", "-q", "-b", "main")
        return root

    def commit(self, root: Path, files: dict, msg: str = "c"):
        for rel, text in files.items():
            p = root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", msg)

    def run_in(self, cwd, *args, stdin=None):
        import sys
        proc = subprocess.run([sys.executable, str(FACTORY), *map(str, args)], capture_output=True, text=True,
                              cwd=cwd, input=stdin, env={**os.environ, **GIT_ENV})
        return proc.returncode, proc.stdout, proc.stderr

    def test_files_from_stdin_and_nul_separated(self):
        code, out, err = self.run_in(self.dir, "derive", "--config", DERIVE, "--files", "-", stdin=f"{UI}\n")
        self.assertEqual((code, out), (0, "--fact ui_change=true\n"), err)
        code, out, err = self.run_in(self.dir, "derive", "--config", DERIVE, "--files", "-",
                                     stdin=f"README.md\0{UI}\0")
        self.assertEqual((code, out), (0, "--fact ui_change=true\n"), err)
        listing = self.dir / "nul.txt"
        listing.write_bytes(f"odd\nname.md\0{PARSER}".encode())
        code, out, err = run("derive", "--config", DERIVE, "--files", listing, "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["files"], 2)
        listing.write_bytes(f"./{UI}\r\n\r\n".encode())
        code, out, err = run("derive", "--config", DERIVE, "--files", listing)
        self.assertEqual((code, out), (0, "--fact ui_change=true\n"), err)

    def test_files_refuses_paths_outside_the_root(self):
        for bad, line in (("/abs/a.kt", 2), ("../x/a.kt", 2), ("alpha-app/../../a.kt", 2)):
            with self.subTest(bad=bad):
                code, out, err = self.derive(README, bad)
                self.assertEqual((code, out), (2, ""), err)
                self.assertIn(f"line {line}", err)
                self.assertIn(bad, err)

    ODD = ("alpha-app/src/ui/é.kt", 'alpha-app/src/ui/a"b.kt', "alpha-app/src/ui/new\nline.kt")

    def odd_names(self, *flags) -> bytes:
        """`git diff --name-only` output, with FLAGS, for an app repo that added the ODD names."""
        app = self.repo("alpha-app")
        self.commit(app, {"README.md": "r\n"})
        git(app, "switch", "-q", "-c", "topic")
        self.commit(app, {name[len("alpha-app/"):]: "x\n" for name in self.ODD})
        proc = subprocess.run(["git", "diff", "--name-only", "--no-renames", *flags, "--line-prefix=alpha-app/",
                               "main...HEAD"], cwd=app, capture_output=True, env={**os.environ, **GIT_ENV})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def test_git_diff_z_recipe_keeps_odd_names(self):
        listing = self.dir / "changed.z"
        listing.write_bytes(self.odd_names("-z"))
        code, out, err = run("derive", "--config", DERIVE, "--files", listing, "--json")
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(data["files"], 3)
        self.assertEqual(data["args"], ["--fact", "ui_change=true"])
        self.assertEqual(data["facts"]["ui_change"]["hits"][0]["files"], 3)

    def test_newline_list_with_a_c_quoted_name_exits_2(self):
        listing = self.dir / "changed.txt"
        listing.write_bytes(self.odd_names())
        code, out, err = run("derive", "--config", DERIVE, "--files", listing)
        self.assertEqual((code, out), (2, ""), err)
        self.assertIn("line 1", err)
        self.assertIn('alpha-app/"src/ui/a\\"b.kt"', err)
        self.assertIn("-z", err)
        for line in ('"alpha-app/src/ui/\\303\\251.kt"', 'alpha-app/src/"ui/x.kt"'):
            with self.subTest(line=line):
                code, out, err = self.derive(README, line)
                self.assertEqual((code, out), (2, ""), err)
                self.assertIn("line 2", err)
        code, out, err = self.derive('alpha-app/src/ui/a"b.kt')  # a quote inside a name is a name
        self.assertEqual((code, out), (0, "--fact ui_change=true\n"), err)

    def test_files_from_a_closed_stdin_exits_2(self):
        import sys
        proc = subprocess.run([sys.executable, str(FACTORY), "derive", "--config", str(DERIVE), "--files", "-"],
                              capture_output=True, text=True, preexec_fn=lambda: os.close(0))
        self.assertEqual((proc.returncode, proc.stdout), (2, ""), proc.stderr)
        self.assertIn("stdin", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)

    def test_byte_order_mark_is_skipped(self):
        listing = self.dir / "bom.txt"
        for sep in ("\n", "\0"):
            with self.subTest(sep=repr(sep)):
                listing.write_bytes(b"\xef\xbb\xbf" + f"{UI}{sep}".encode())
                code, out, err = run("derive", "--config", DERIVE, "--files", listing)
                self.assertEqual((code, out), (0, "--fact ui_change=true\n"), err)

    def test_entries_are_normalised(self):
        out = self.derive_json("alpha-app//src/ui/Home.kt", "alpha-app/./src/ui/Home.kt", f"./{UI}",
                               "alpha-app/src/ui/Home.kt/")
        self.assertEqual(out["files"], 1)
        self.assertEqual(out["facts"]["ui_change"]["hits"][0]["file"], UI)
        for bad in ("./", ".", ".//."):
            with self.subTest(bad=bad):
                code, out, err = self.derive(README, bad)
                self.assertEqual((code, out), (2, ""), err)
                self.assertIn("line 2", err)

    def test_empty_list_is_valid(self):
        code, out, err = self.derive()
        self.assertEqual((code, out), (0, ""), err)
        self.assertIn("no match in 0 changed file(s)", err)
        code, out, err = self.derive(facts=["ui_change=false"])
        self.assertEqual((code, out), (0, "--fact ui_change=false\n"), err)

    def test_base_reads_committed_changes_since_the_merge_base(self):
        root = self.repo()
        self.commit(root, {"README.md": "a\n"})
        git(root, "switch", "-q", "-c", "topic")
        self.commit(root, {UI: "ui\n"})
        git(root, "switch", "-q", "main")
        self.commit(root, {PARSER: "p\n"})
        git(root, "switch", "-q", "topic")
        (root / "beta-app/Sources/Screens").mkdir(parents=True)
        (root / "beta-app/Sources/Screens/S.swift").write_text("s\n")
        (root / "README.md").write_text("edited\n")
        code, out, err = self.run_in(root, "derive", "--config", DERIVE, "--base", "main", "--json")
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(data["files"], 1)
        self.assertEqual(data["args"], ["--fact", "ui_change=true"])
        code, out, err = self.run_in(self.dir, "derive", "--config", DERIVE, "--base", "main", "--root", root)
        self.assertEqual((code, out), (0, "--fact ui_change=true\n"), err)

    def test_rename_counts_at_both_paths(self):
        root = self.repo()
        self.commit(root, {PARSER: "p\n" * 20})
        git(root, "switch", "-q", "-c", "topic")
        (root / "alpha-app/src/util").mkdir(parents=True)
        git(root, "mv", PARSER, "alpha-app/src/util/lex.kt")
        git(root, "commit", "-q", "-m", "move")
        code, out, err = self.run_in(root, "derive", "--config", DERIVE, "--base", "main", "--json")
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(data["files"], 2)
        self.assertEqual(data["facts"]["touches_hotspot"]["hits"][0]["file"], PARSER)

    def test_deleted_file_counts(self):
        root = self.repo()
        self.commit(root, {PARSER: "p\n", "README.md": "r\n"})
        git(root, "switch", "-q", "-c", "topic")
        git(root, "rm", "-q", PARSER)
        git(root, "commit", "-q", "-m", "rm")
        code, out, err = self.run_in(root, "derive", "--config", DERIVE, "--base", "main")
        self.assertEqual((code, out), (0, "--fact touches_hotspot=true\n"), err)

    def two_repos(self) -> Path:
        top = self.dir / "top"
        for name, rel in (("alpha-app", "src/ui/Home.kt"), ("beta-app", "Sources/Main.swift")):
            sub = self.repo(f"top/{name}")
            self.commit(sub, {"README.md": "r\n"})
            git(sub, "switch", "-q", "-c", "topic")
            self.commit(sub, {rel: "x\n"})
        return top

    def test_repo_prefixes_with_the_repo_path(self):
        top = self.two_repos()
        code, out, err = self.run_in(top, "derive", "--config", DERIVE, "--repo", "alpha-app=main",
                                     "--repo", "beta-app=main", "--json")
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(data["args"], ["--fact", "ui_change=true", "--fact", "on_both_platforms=true"])
        self.assertEqual(data["facts"]["ui_change"]["hits"][0]["file"], UI)
        code, out, err = self.run_in(top, "derive", "--config", DERIVE, "--repo", "alpha-app=main")
        self.assertEqual((code, out), (0, "--fact ui_change=true\n"), err)

    def test_repo_at_the_root_gets_no_prefix(self):
        root = self.repo()
        self.commit(root, {"README.md": "r\n"})
        git(root, "switch", "-q", "-c", "topic")
        self.commit(root, {UI: "x\n"})
        code, out, err = self.run_in(root, "derive", "--config", DERIVE, "--repo", "orchestrator=main")
        self.assertEqual((code, out), (0, "--fact ui_change=true\n"), err)

    def test_repo_in_a_subdirectory_of_the_root_repo(self):
        root = self.repo()
        self.commit(root, {"README.md": "r\n"})
        git(root, "switch", "-q", "-c", "topic")
        self.commit(root, {UI: "x\n", BETA: "x\n"})
        code, out, err = self.run_in(root, "derive", "--config", DERIVE, "--repo", "alpha-app=main", "--json")
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(data["files"], 1)  # beta-app is outside alpha-app
        self.assertEqual(data["facts"]["ui_change"]["hits"][0]["file"], UI)

    def test_git_modes_drop_paths_of_unread_repos(self):
        def globs(d):
            d["facts"]["ui_change"]["derive"]["paths"] += ["vault/**", "archive/**"]
        cfg = self.config(globs)
        root = self.repo()
        self.commit(root, {"README.md": "r\n"})
        git(root, "switch", "-q", "-c", "topic")
        self.commit(root, {"vault/key.txt": "k\n", "archive/old.txt": "o\n", "README.md": "edited\n",
                           "vaulted/a.txt": "a\n"})
        for mode in (("--base", "main"), ("--repo", "orchestrator=main")):
            with self.subTest(mode=mode[0]):
                code, out, err = self.run_in(root, "derive", "--config", cfg, *mode, "--json")
                self.assertEqual(code, 0, err)
                data = json.loads(out)
                self.assertEqual(data["files"], 2)  # README.md and vaulted/a.txt
                self.assertEqual(data["args"], [])
                self.assertNotIn("vault/", out)
                self.assertNotIn("archive/", out)

    def test_unknown_or_unreadable_repo_exits_2(self):
        top = self.two_repos()
        for item, needle in (("nope=main", "nope"), ("vault=main", "secret"), ("archive=main", "never: read"),
                             ("alpha-app", "ID=VALUE"), ("alpha-app=main", "twice")):
            with self.subTest(item=item):
                extra = ("--repo", "alpha-app=main") if needle == "twice" else ()
                code, out, err = self.run_in(top, "derive", "--config", DERIVE, "--repo", item, *extra)
                self.assertEqual((code, out), (2, ""), err)
                self.assertIn(needle, err)

    def test_bad_ref_exits_2(self):
        root = self.repo()
        self.commit(root, {"README.md": "r\n"})
        for ref in ("no-such-ref", "--output=out.txt"):
            with self.subTest(ref=ref):
                code, out, err = self.run_in(root, "derive", "--config", DERIVE, f"--base={ref}")
                self.assertEqual((code, out), (2, ""), err)
                self.assertNotIn("Traceback", err)
        self.assertFalse((root / "out.txt").exists())
        self.assertFalse((root / ".git/out.txt").exists())

    def test_root_outside_a_repo_exits_2(self):
        plain = self.dir / "plain"
        plain.mkdir()
        for root in (plain, self.dir / "absent", self.dir / ("n" * 300)):
            with self.subTest(root=str(root)[:40]):
                code, out, err = run("derive", "--config", DERIVE, "--base", "main", "--root", root)
                self.assertEqual((code, out), (2, ""), err)
                self.assertIn("factory: ", err)
                self.assertNotIn("Traceback", err)

    def other_git_dir(self) -> str:
        """A repo elsewhere whose main and HEAD are the same commit, as a caller's GIT_DIR."""
        other = self.repo("other")
        self.commit(other, {"unrelated.txt": "u\n"})
        return str(other / ".git")

    def test_git_ignores_the_callers_git_dir(self):
        top = self.two_repos()
        env = {**os.environ, **GIT_ENV, "GIT_DIR": self.other_git_dir(), "GIT_WORK_TREE": str(self.dir / "other"),
               "GIT_INDEX_FILE": str(self.dir / "other/.git/index")}
        code, out, err = run("derive", "--config", DERIVE, "--root", top, "--repo", "alpha-app=main",
                             "--repo", "beta-app=main", cwd=top, env=env)
        self.assertEqual((code, out), (0, "--fact ui_change=true\n--fact on_both_platforms=true\n"), err)

    def test_git_that_hangs_exits_2(self):
        from unittest import mock
        factory = load_factory()
        from factory import globs as globs_mod
        fake = self.dir / "bin"
        fake.mkdir()
        (fake / "git").write_text("#!/bin/sh\nexec /bin/sleep 5\n")
        (fake / "git").chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": str(fake)}), mock.patch.object(globs_mod, "GIT_TIMEOUT", 0.2):
            with self.assertRaises(factory.FactoryError) as caught:
                globs_mod._git(["diff"])
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("0.2s", str(caught.exception))
        self.assertGreaterEqual(globs_mod.GIT_TIMEOUT, 60)

    def test_git_errors_are_one_line(self):
        root = self.repo()
        self.commit(root, {"README.md": "r\n"})
        code, out, err = self.run_in(root, "derive", "--config", DERIVE, "--base", "no-such-ref")
        self.assertEqual((code, out), (2, ""), err)
        self.assertEqual(err.count("\n"), 1, err)
        plain = self.dir / "plain"
        plain.mkdir()
        code, out, err = run("derive", "--config", DERIVE, "--base", "main", "--root", plain)
        self.assertEqual((code, out), (2, ""), err)
        self.assertEqual(err, f"factory: derive: {plain} is not in a git work tree\n")

    def test_no_git_in_a_secret_root(self):
        root = self.repo()
        self.commit(root, {"README.md": "r\n"})
        cfg = self.config(lambda d: d["repos"][0].update(never="read"))
        code, out, err = self.run_in(root, "derive", "--config", cfg, "--base", "main")
        self.assertEqual((code, out), (2, ""), err)
        self.assertIn("never: read", err)


# --------------------------------------------------------------------------
# validate: [derive], [platform] on platforms.paths, [glob-dead] under --root
# --------------------------------------------------------------------------


class ValidateGlobs(Tmp):
    def tree(self, *files):
        for f in ("vectors/parser.json", "vectors/codec.json", *files):
            self.write(f"root/{f}")
        (self.dir / "root").mkdir(exist_ok=True)
        return self.dir / "root"

    LIVE = ("alpha-app/src/parser/lex.kt", "alpha-app/src/ui/Home.kt", "beta-app/Sources/Parser/P.swift",
            "beta-app/Sources/Codec/C.swift", "beta-app/Sources/Screens/S.swift", "beta-app/Main.swift")

    def test_fixture_validates(self):
        code, out, err = run("validate", DERIVE, "--strict")
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        root = self.tree(*self.LIVE)
        code, out, err = run("validate", DERIVE, "--root", root, "--strict")
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")

    def test_derive_needs_exactly_one_of_from_and_paths(self):
        for rule in ({"from": "hotspots", "paths": ["a/**"]}, {}, {"x-note": "n"}):
            with self.subTest(rule=rule):
                cfg = self.config(lambda d: d["facts"]["ui_change"].update(derive=rule))
                code, _, err = run("validate", cfg)
                self.assertEqual(code, 1)
                self.assertIn("facts.ui_change.derive: [derive]", err)
        cfg = self.config(lambda d: d["facts"]["ui_change"].update(derive={"paths": ["a/**"], "x-note": "n"}))
        self.assertEqual(run("validate", cfg, "--strict")[0], 0)

    def test_schema_shape(self):
        for rule in ({"from": "everything"}, {"paths": []}, {"paths": [""]}, {"globs": ["a"]}):
            with self.subTest(rule=rule):
                cfg = self.config(lambda d: d["facts"]["ui_change"].update(derive=rule))
                code, _, err = run("validate", cfg)
                self.assertEqual(code, 1)
                self.assertIn("[schema]", err)
        cfg = self.config(lambda d: d["platforms"]["paths"].update(alpha=[]))
        self.assertIn("[schema]", run("validate", cfg)[2])

    def test_rule_that_can_never_be_true_warns(self):
        def no_hotspot_paths(d):
            for h in d["hotspots"]:
                h.pop("paths")
        for mutate, needle in (
            (no_hotspot_paths, "facts.touches_hotspot.derive: [derive] can never be true"),
            (lambda d: d["platforms"]["paths"].pop("beta"), "facts.on_both_platforms.derive: [derive] can never be true"),
            (lambda d: d["platforms"].pop("paths"), "facts.on_both_platforms.derive: [derive] can never be true"),
        ):
            with self.subTest(needle=needle):
                cfg = self.config(mutate)
                code, out, err = run("validate", cfg)
                self.assertEqual(code, 0, err)
                self.assertIn(f"warning: {needle}", err)
                self.assertEqual(run("validate", cfg, "--strict")[0], 1)

    def test_platforms_paths_key_must_be_declared(self):
        cfg = self.config(lambda d: d["platforms"]["paths"].update(gamma=["gamma-app/**"]))
        code, _, err = run("validate", cfg)
        self.assertEqual(code, 1)
        self.assertIn("platforms.paths: [platform] 'gamma' is not in platforms.order", err)
        # the fixture's x-note key under platforms.paths passes
        self.assertEqual(run("validate", DERIVE, "--strict")[0], 0)

    def test_dead_glob_warns_under_root(self):
        root = self.tree(*(f for f in self.LIVE if "parser" not in f))
        code, out, err = run("validate", DERIVE, "--root", root)
        self.assertEqual(code, 0, err)
        self.assertEqual(err, f"{DERIVE}: warning: hotspots[0].paths.alpha[0]: [glob-dead] alpha-app/src/parser/** "
                              f"matches no file under {root}\n")
        self.assertIn("ok (7 stages, 1 warning(s))", out)

    def test_dead_glob_fails_strict(self):
        root = self.tree(*(f for f in self.LIVE if "parser" not in f))
        code, out, err = run("validate", DERIVE, "--root", root, "--strict")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("[glob-dead]", err)
        self.assertIn("1 warning(s) with --strict", err)

    def test_live_glob_is_silent(self):
        root = self.tree(*(f for f in self.LIVE if "parser" not in f))
        self.write("root/alpha-app/src/parser/deep/lex.kt")
        code, out, err = run("validate", DERIVE, "--root", root, "--strict")
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")

    def test_no_root_no_glob_check(self):
        code, out, err = run("validate", DERIVE)
        self.assertEqual(code, 0, err)
        self.assertNotIn("[glob-dead]", err)

    def test_each_glob_home_is_checked(self):
        cfg = self.config(lambda d: d["platforms"]["paths"].update(beta=["beta-app/**", "beta-app/Gone/**"]))
        root = self.tree("alpha-app/a.kt", "beta-app/a.swift")
        code, out, err = run("validate", cfg, "--root", root)
        self.assertEqual(code, 0, err)
        dead = [line.split(": warning: ")[1].split(": [glob-dead]")[0] for line in err.splitlines()
                if "[glob-dead]" in line]
        self.assertEqual(dead, [
            "hotspots[0].paths.alpha[0]", "hotspots[0].paths.beta[0]", "hotspots[1].paths.beta[0]",
            "platforms.paths.beta[1]",
            "facts.ui_change.derive.paths[0]", "facts.ui_change.derive.paths[1]",
        ])
        self.assertNotIn("docs/**", err)  # x- keys are skipped

    def test_tracked_files_only_in_a_git_root(self):
        root = self.tree(*(f for f in self.LIVE if "parser" not in f))
        git(root, "init", "-q", "-b", "main")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "c")
        self.write("root/alpha-app/src/parser/lex.kt")  # untracked
        code, _, err = run("validate", DERIVE, "--root", root)
        self.assertEqual(code, 0, err)
        self.assertIn("hotspots[0].paths.alpha[0]: [glob-dead]", err)
        shutil.rmtree(root / ".git")
        code, _, err = run("validate", DERIVE, "--root", root)
        self.assertEqual(code, 0, err)
        self.assertNotIn("[glob-dead]", err)

    def test_each_repo_dir_is_its_own_git_repo(self):
        root = self.tree(*self.LIVE)
        for name in ("alpha-app", "beta-app"):
            git(root / name, "init", "-q", "-b", "main")
            git(root / name, "add", "-A")
            git(root / name, "commit", "-q", "-m", "c")
        code, _, err = run("validate", DERIVE, "--root", root, "--strict")
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        other = self.dir / "other"
        other.mkdir()
        git(other, "init", "-q", "-b", "main")
        (other / "unrelated.txt").write_text("u\n")
        git(other, "add", "-A")
        git(other, "commit", "-q", "-m", "c")
        env = {**os.environ, **GIT_ENV, "GIT_DIR": str(other / ".git"), "GIT_WORK_TREE": str(other)}
        code, _, err = run("validate", DERIVE, "--root", root, "--strict", env=env)
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")

    def test_parent_repo_files_inside_a_nested_repo_are_not_counted(self):
        root = self.tree("alpha-app/src/parser/x", *(f for f in self.LIVE if f.startswith("beta-app/")))
        git(root, "init", "-q", "-b", "main")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "c")
        git(root / "alpha-app", "init", "-q", "-b", "main")  # its own repo, tracking nothing
        code, _, err = run("validate", DERIVE, "--root", root)
        self.assertEqual(code, 0, err)
        dead = [line.split(": warning: ")[1].split(": [glob-dead]")[0] for line in err.splitlines()
                if "[glob-dead]" in line]
        self.assertEqual(dead, ["hotspots[0].paths.alpha[0]", "platforms.paths.alpha[0]",
                                "facts.ui_change.derive.paths[0]"])

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root reads any directory")
    def test_unreadable_directory_is_a_note(self):
        root = self.tree(*self.LIVE)
        ui = root / "alpha-app/src/ui"
        ui.chmod(0)
        self.addCleanup(ui.chmod, 0o755)
        code, _, err = run("validate", DERIVE, "--root", root, "--strict")
        self.assertEqual(code, 0, err)
        self.assertNotIn("[glob-dead]", err)
        self.assertIn(f"note: cannot read {ui}", err)
        self.assertIn("1 glob(s) not checked", err)

    def test_missing_root_is_one_note(self):
        for root in (self.dir / "absent", self.write("plain.txt")):
            with self.subTest(root=root.name):
                code, _, err = run("validate", DERIVE, "--root", root)
                notes = [line for line in err.splitlines() if ": note: " in line]
                self.assertEqual(notes, [f"{DERIVE}: note: --root {root} is not a directory; 7 glob(s) not checked"])

    def test_absent_repo_is_a_note(self):
        root = self.tree(*(f for f in self.LIVE if f.startswith("alpha-app/")))
        code, out, err = run("validate", DERIVE, "--root", root, "--strict")
        self.assertEqual(code, 0, err)
        self.assertEqual(err, f"{DERIVE}: note: repo beta-app (beta-app) is not under {root}; 4 glob(s) not checked\n")
        self.assertIn("0 warning(s)", out)

    def test_secret_and_never_read_repos_are_not_listed(self):
        def globs(d):
            d["facts"]["ui_change"]["derive"]["paths"] += ["vault/**", "archive/**", "**/only-secret.txt"]
        cfg = self.config(globs)
        root = self.tree(*self.LIVE, "vault/only-secret.txt", "archive/a.txt")
        code, _, err = run("validate", cfg, "--root", root)
        self.assertEqual(code, 0, err)
        self.assertEqual(err.count("[glob-dead]"), 1, err)
        self.assertIn("facts.ui_change.derive.paths[4]: [glob-dead] **/only-secret.txt", err)
        self.assertIn("note: repo vault (vault) is not read (kind: secret); 1 glob(s) not checked", err)
        self.assertIn("note: repo archive (archive) is not read (never: read); 1 glob(s) not checked", err)

    def test_no_git_runs_in_a_secret_repo(self):
        root = self.tree(*self.LIVE, "vault/a.txt")
        (root / "vault" / ".git").mkdir()
        (root / "vault" / ".git" / "HEAD").write_text("not a ref\n")
        # A broken .git would make git fail loudly; the secret repo is never listed, so nothing shows.
        code, _, err = run("validate", DERIVE, "--root", root, "--strict")
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")

    def test_root_that_cannot_be_read(self):
        for root in (self.dir / "absent", self.dir / ("n" * 300)):
            with self.subTest(root=str(root)[:40]):
                code, out, err = run("validate", DERIVE, "--root", root)
                self.assertNotIn("Traceback", err)
                self.assertIn(code, (0, 1, 2))

    def test_v1_gets_no_glob_check(self):
        code, out, err = run("validate", MULTI, "--root", FIXTURES)
        self.assertEqual(code, 0, err)
        self.assertNotIn("[glob-dead]", err)
        self.assertNotIn("not under", err)


# --------------------------------------------------------------------------
# Output that 0.4.6 must not change
# --------------------------------------------------------------------------


class Unchanged(Tmp):
    def test_v044_default_validates_and_plans_as_it_did(self):
        code, out, err = run("validate", "default.yml", "--strict", cwd=V044)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, (V044 / "validate.txt").read_text())
        code, out, err = run("validate", "default.yml", "--root", ".", "--strict", cwd=V044)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, (V044 / "validate.txt").read_text())
        code, out, err = run("plan", "--config", "default.yml", "--ask", "plan-or-spec", cwd=V044)
        self.assertEqual(code, 0, err)
        self.assertEqual(out, (V044 / "plan.txt").read_text())

    def test_v2_fixture_is_unchanged(self):
        plain = run("validate", SHAPES_V2)
        rooted = run("validate", SHAPES_V2, "--root", FIXTURES)
        self.assertEqual(plain, rooted)
        self.assertEqual(plain[0], 0)

    def test_ramp_v040_status_is_unchanged(self):
        state = self.dir / "state"
        shutil.copytree(FIXTURES / "ramp-v040", state)
        code, out, err = run("scorecard", "--policy", FIXTURES / "ramp-policy.yml", "--state-dir", state,
                             "status", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(out, (FIXTURES / "ramp-v040" / "status.json").read_text())

    def test_no_fact_name_in_the_tool(self):
        text = "\n".join(p.read_text() for p in [FACTORY, *sorted((FACTORY.parent.parent / "lib" / "factory").glob("*.py"))])
        for name in ("touches_hotspot", "ui_change", "on_both_platforms"):
            self.assertNotIn(name, text)


if __name__ == "__main__":
    unittest.main()
