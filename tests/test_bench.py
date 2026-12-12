"""Tests for `factory bench`, per-(model, role) scorecard ramps, and `garden` model slicing."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

from tests.helpers import DEFAULT, FIXTURES, REPO, run

RAMP_POLICY = FIXTURES / "ramp-policy.yml"
GARDEN_POLICY = FIXTURES / "garden-policy.yml"
LOG_SCHEMA = REPO / "schema" / "ramp-log.v1.schema.json"
MANIFEST_SCHEMA = REPO / "schema" / "bench-manifest.v1.schema.json"


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _make_sample_repo(path: Path) -> tuple[str, str]:
    """Create a generic git repo with two commits: parent_sha and target_sha."""
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.name", "tester")
    _git(path, "config", "user.email", "tester@example.com")
    _git(path, "config", "commit.gpgsign", "false")
    (path / "src").mkdir()
    (path / "src" / "calc.py").write_text("def add(a, b):\n    return a - b  # bug\n", encoding="utf-8")
    (path / "test_calc.py").write_text(
        "from src.calc import add\nassert add(2, 3) == 5, f'got {add(2, 3)}'\n",
        encoding="utf-8",
    )
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "--no-verify", "-m", "initial buggy implementation")
    parent_sha = _git(path, "rev-parse", "HEAD")

    (path / "src" / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "--no-verify", "-m", "fix add bug")
    target_sha = _git(path, "rev-parse", "HEAD")
    return parent_sha, target_sha


def _write_manifest(path: Path, parent_sha: str, target_sha: str | None = None, **overrides) -> Path:
    task = {
        "id": "fix-add",
        "repo": "app",
        "parent_sha": parent_sha,
        "role": "implementer.first",
        "prompt": "Fix add(a, b) in src/calc.py so it returns the sum of a and b.",
        "probe_cmd": ["python3", "test_calc.py"],
        "rubric": [
            {"id": "correctness", "description": "Returns a + b", "weight": 2},
            {"id": "minimal", "description": "Changes only what is needed", "weight": 1},
        ],
        "limits": {"timeout_seconds": 60, "probe_timeout_seconds": 30, "max_diff_bytes": 4096, "max_files_changed": 2},
        "allowed_paths": ["src/**"],
        "forbidden_patterns": ["SECRET_GOLD_TOKEN"],
    }
    if target_sha:
        task["target_sha"] = target_sha
    task.update(overrides.pop("task_overrides", {}))
    manifest = {
        "version": 1,
        "project": "example",
        "suite": "golden-v1",
        "tasks": [task],
    }
    manifest.update(overrides)
    path.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
    return path


class BenchTestCase(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.root = Path(self._dir.name)
        self.state = self.root / "state"
        self.repo = self.root / "app"
        self.parent_sha, self.target_sha = _make_sample_repo(self.repo)
        self.manifest = _write_manifest(self.root / "bench.yml", self.parent_sha, self.target_sha)
        self.addCleanup(self._check_log_schema)

    def _check_log_schema(self):
        log_path = self.state / "ramp-log.yml"
        if not log_path.exists():
            return
        validator = Draft202012Validator(json.loads(LOG_SCHEMA.read_text(encoding="utf-8")))
        for ev in yaml.safe_load(log_path.read_text(encoding="utf-8")) or []:
            errs = [f"{list(e.absolute_path)}: {e.message}" for e in validator.iter_errors(ev)]
            self.assertEqual(errs, [], f"event does not fit schema: {ev}")


class BenchValidate(BenchTestCase):
    def test_valid_manifest_with_root_exits_0(self):
        code, out, err = run("bench", "validate", self.manifest, "--root", self.root, "--strict")
        self.assertEqual(code, 0, err)
        self.assertIn("bench validate: ok", out)

    def test_unsupported_version_exits_3(self):
        bad = _write_manifest(self.root / "v9.yml", self.parent_sha, version=9)
        code, _, err = run("bench", "validate", bad)
        self.assertEqual(code, 3, err)
        self.assertIn("unsupported bench manifest version", err)

    def test_schema_error_exits_2(self):
        bad = self.root / "bad.yml"
        bad.write_text("version: 1\nproject: example\n", encoding="utf-8")
        code, _, err = run("bench", "validate", bad)
        self.assertEqual(code, 2, err)

    def test_prompt_leak_and_missing_sha_exit_1(self):
        leaked = _write_manifest(
            self.root / "leaked.yml",
            "deadbeef" * 5,
            self.target_sha,
            task_overrides={"prompt": f"See {self.target_sha[:7]} and SECRET_GOLD_TOKEN"},
        )
        code, out, _ = run("bench", "validate", leaked, "--root", self.root, "--json")
        self.assertEqual(code, 1)
        data = json.loads(out)
        joined = "\n".join(data["errors"])
        self.assertIn("[bench-leak]", joined)
        self.assertIn("[sha-missing]", joined)

    def test_strict_turns_short_sha_and_missing_rubric_into_findings(self):
        m = _write_manifest(
            self.root / "warn.yml",
            self.parent_sha[:8],
            task_overrides={"rubric": [], "limits": {}},
        )
        code, _, _ = run("bench", "validate", m)
        self.assertEqual(code, 0)
        code_strict, out, _ = run("bench", "validate", m, "--strict", "--json")
        self.assertEqual(code_strict, 1)
        warnings = "\n".join(json.loads(out)["warnings"])
        self.assertIn("[short-sha]", warnings)
        self.assertIn("[no-rubric]", warnings)
        self.assertIn("[no-timeout]", warnings)


class BenchPrepareAuditProbe(BenchTestCase):
    def test_prepare_creates_isolated_archive_at_parent_sha(self):
        work = self.root / "work-a"
        code, out, err = run("bench", "prepare", self.manifest, "--task", "fix-add", "--root", self.root, "--out", work, "--json")
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertTrue(data["clean"])
        # File content must match parent_sha (buggy), not target_sha (fixed)
        self.assertIn("return a - b", (work / "src" / "calc.py").read_text(encoding="utf-8"))
        # Zero remotes and exactly 1 commit (bench-base)
        self.assertEqual(_git(work, "remote"), "")
        self.assertEqual(_git(work, "rev-list", "--count", "HEAD"), "1")
        self.assertEqual(_git(work, "log", "-1", "--format=%s"), "bench-base")
        # Refuses non-empty target dir
        code2, _, _ = run("bench", "prepare", self.manifest, "--task", "fix-add", "--root", self.root, "--out", work)
        self.assertEqual(code2, 2)

    def test_audit_detects_scope_limit_contamination_and_remote_violations(self):
        work = self.root / "work-audit"
        code, _, err = run("bench", "prepare", self.manifest, "--task", "fix-add", "--root", self.root, "--out", work)
        self.assertEqual(code, 0, err)
        # Clean edit inside allowed_paths
        (work / "src" / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        diff_file = self.root / "out.diff"
        code, out, err = run("bench", "audit", work, "--manifest", self.manifest, "--task", "fix-add", "--out-diff", diff_file, "--json")
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)["clean"])
        self.assertIn("+    return a + b", diff_file.read_text(encoding="utf-8"))

        # Now violate scope, contamination, and git isolation
        (work / "outside.txt").write_text("SECRET_GOLD_TOKEN\n", encoding="utf-8")
        _git(work, "remote", "add", "origin", str(self.repo))
        code, out, _ = run("bench", "audit", work, "--manifest", self.manifest, "--task", "fix-add", "--json")
        self.assertEqual(code, 1)
        findings = "\n".join(json.loads(out)["findings"])
        self.assertIn("[isolation-remote]", findings)
        self.assertIn("[scope-violation]", findings)
        self.assertIn("[contamination-diff]", findings)

    def test_probe_pass_fail_and_timeout(self):
        work = self.root / "work-probe"
        run("bench", "prepare", self.manifest, "--task", "fix-add", "--root", self.root, "--out", work)
        probe_out = self.root / "probe-fail.json"
        # Initially buggy -> probe fails (exit 1)
        code, _, _ = run("bench", "probe", self.manifest, "--task", "fix-add", "--workdir", work, "--out", probe_out)
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(probe_out.read_text(encoding="utf-8"))["passed"])

        # Fix bug -> probe passes (exit 0)
        (work / "src" / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        probe_ok = self.root / "probe-ok.json"
        code, out, err = run("bench", "probe", self.manifest, "--task", "fix-add", "--workdir", work, "--out", probe_ok, "--json")
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)["passed"])

        # Timeout test
        slow_manifest = _write_manifest(
            self.root / "slow.yml", self.parent_sha,
            task_overrides={"probe_cmd": ["python3", "-c", "import time; time.sleep(5)"]},
        )
        code, out, _ = run("bench", "probe", slow_manifest, "--task", "fix-add", "--workdir", work, "--timeout", "1", "--json")
        self.assertEqual(code, 1)
        self.assertTrue(json.loads(out)["timed_out"])


class BenchPackageAndScore(BenchTestCase):
    def test_blinded_package_and_unblinded_score(self):
        w_inc = self.root / "incumbent-dir"
        w_cand = self.root / "candidate-dir"
        run("bench", "prepare", self.manifest, "--task", "fix-add", "--root", self.root, "--out", w_inc)
        run("bench", "prepare", self.manifest, "--task", "fix-add", "--root", self.root, "--out", w_cand)
        # Incumbent leaves bug; candidate fixes it
        (w_inc / "src" / "calc.py").write_text("# model-incumbent-v1 attempt\ndef add(a, b):\n    return a - b\n", encoding="utf-8")
        (w_cand / "src" / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        p_inc = self.root / "p_inc.json"
        p_cand = self.root / "p_cand.json"
        run("bench", "probe", self.manifest, "--task", "fix-add", "--workdir", w_inc, "--out", p_inc)
        run("bench", "probe", self.manifest, "--task", "fix-add", "--workdir", w_cand, "--out", p_cand)

        pkg = self.root / "pkg"
        code, out, err = run(
            "bench", "package", self.manifest, "--task", "fix-add",
            "--arm", f"model-incumbent-v1={w_inc}",
            "--arm", f"model-candidate-v2={w_cand}",
            "--probe-file", f"model-incumbent-v1={p_inc}",
            "--probe-file", f"model-candidate-v2={p_cand}",
            "--seed", "42", "--out", pkg, "--json",
        )
        self.assertEqual(code, 0, err)
        # Blinding check: real arm names and workdir paths must not appear in judge-packet.{json,md}
        pkt_json_text = (pkg / "judge-packet.json").read_text(encoding="utf-8")
        pkt_md_text = (pkg / "judge-packet.md").read_text(encoding="utf-8")
        for secret in ("model-incumbent-v1", "model-candidate-v2", str(w_inc), str(w_cand)):
            self.assertNotIn(secret, pkt_json_text)
            self.assertNotIn(secret, pkt_md_text)

        # Find which blinded label is candidate
        key = json.loads((pkg / "blinding-key.json").read_text(encoding="utf-8"))
        cand_label = next(k for k, v in key["mapping"].items() if v == "model-candidate-v2")
        inc_label = next(k for k, v in key["mapping"].items() if v == "model-incumbent-v1")

        verdict_file = self.root / "verdict.json"
        verdict_file.write_text(json.dumps({
            "winner": cand_label,
            "judge_model": "gemini-judge-v1",
            "scores": {
                cand_label: {"correctness": 5, "minimal": 5},
                inc_label: {"correctness": 1, "minimal": 3},
            },
            "rationale": "Fixes the operator bug cleanly.",
        }), encoding="utf-8")

        score_out = self.root / "score.json"
        code, out, err = run("bench", "score", "--package", pkg, "--verdict", verdict_file, "--out", score_out, "--json")
        self.assertEqual(code, 0, err)
        scored = json.loads(out)
        self.assertEqual(scored["winner"], "model-candidate-v2")
        self.assertEqual(scored["weighted_totals"]["model-candidate-v2"], 15.0)
        self.assertEqual(scored["weighted_totals"]["model-incumbent-v1"], 5.0)
        self.assertEqual(scored["warnings"], [])

        # Tampered judge-packet.json must be refused (exit 2)
        (pkg / "judge-packet.json").write_text(pkt_json_text + " ", encoding="utf-8")
        code_tamper, _, err_tamper = run("bench", "score", "--package", pkg, "--verdict", verdict_file)
        self.assertEqual(code_tamper, 2)
        self.assertIn("sha256 mismatch", err_tamper)

    def test_cross_lab_warning_on_same_lab_judge(self):
        w1 = self.root / "w1"
        w2 = self.root / "w2"
        run("bench", "prepare", self.manifest, "--task", "fix-add", "--root", self.root, "--out", w1)
        run("bench", "prepare", self.manifest, "--task", "fix-add", "--root", self.root, "--out", w2)
        pkg = self.root / "pkg-lab"
        run("bench", "package", self.manifest, "--task", "fix-add",
            "--arm", f"claude-inc={w1}", "--arm", f"gpt-cand={w2}", "--seed", "1", "--out", pkg)
        verdict = self.root / "v.json"
        verdict.write_text(json.dumps({"winner": "tie", "judge_model": "claude-judge"}), encoding="utf-8")
        code, out, err = run("bench", "score", "--package", pkg, "--verdict", verdict, "--json")
        self.assertEqual(code, 0)
        self.assertIn("cross-lab warning", err)
        self.assertEqual(json.loads(out)["winner"], "tie")


class BenchRecordAndCandidateRamp(BenchTestCase):
    def test_bench_record_status_and_gated_candidate_ramp_lifecycle(self):
        # Empty bench status creates nothing
        code, out, _ = run("bench", "status", "--state-dir", self.state)
        self.assertEqual(code, 0)
        self.assertIn("no bench records", out)
        self.assertFalse(self.state.exists())

        # Init with --require-bench fails (exit 1) before a passing bench verdict exists
        code, _, err = run(
            "scorecard", "--policy", RAMP_POLICY, "--state-dir", self.state,
            "init", "--model", "model-cand", "--role", "implementer.first", "--step", "1", "--require-bench",
        )
        self.assertEqual(code, 1)
        self.assertIn("requires a passing bench verdict", err)

        # Record a failing bench verdict -> still blocked
        code, _, err = run(
            "bench", "record", "--state-dir", self.state,
            "--project", "example", "--suite", "golden-v1",
            "--candidate", "model-cand", "--incumbent", "model-inc", "--role", "implementer.first",
            "--verdict", "fail", "--wins", "1", "--losses", "4", "--ties", "0",
            "--manifest", self.manifest,
        )
        self.assertEqual(code, 0, err)
        code, _, _ = run(
            "scorecard", "--policy", RAMP_POLICY, "--state-dir", self.state,
            "init", "--model", "model-cand", "--role", "implementer.first", "--step", "1", "--require-bench",
        )
        self.assertEqual(code, 1)

        # Record a passing bench verdict -> now init succeeds at Step 1
        code, out, err = run(
            "bench", "record", "--state-dir", self.state,
            "--project", "example", "--suite", "golden-v1",
            "--candidate", "model-cand", "--incumbent", "model-inc", "--role", "implementer.first",
            "--verdict", "pass", "--wins", "4", "--losses", "0", "--ties", "1",
            "--probe-pass-candidate", "5", "--probe-pass-incumbent", "4",
            "--judge-model", "judge-other", "--manifest", self.manifest,
        )
        self.assertEqual(code, 0, err)
        self.assertIn("recorded bench seq", out)

        code, out, err = run("bench", "status", "--state-dir", self.state, "--candidate", "model-cand", "--json")
        self.assertEqual(code, 0, err)
        st = json.loads(out)
        self.assertEqual(len(st["records"]), 2)
        self.assertEqual(st["latest"][0]["verdict"], "pass")

        # Initialize candidate ramp at step 1
        code, out, err = run(
            "scorecard", "--policy", RAMP_POLICY, "--state-dir", self.state,
            "init", "--model", "model-cand", "--role", "implementer.first", "--step", "1", "--require-bench",
        )
        self.assertEqual(code, 0, err)
        self.assertIn("initialised candidate ramp model-cand / implementer.first at step 1", out)

        # Global ramp-step.yml is untouched
        self.assertFalse((self.state / "ramp-step.yml").exists())

        # Record 2 clean tasks for candidate + 1 bad task for a different model (must not affect candidate streak!)
        for task in ("c1", "c2"):
            code, _, err = run(
                "scorecard", "--policy", RAMP_POLICY, "--state-dir", self.state,
                "record", "--task", task, "--first-run", "pass", "--fix-rounds", "0",
                "--model", "model-cand", "--role", "implementer.first",
            )
            self.assertEqual(code, 0, err)
        code, _, err = run(
            "scorecard", "--policy", RAMP_POLICY, "--state-dir", self.state,
            "record", "--task", "other1", "--first-run", "fail", "--fix-rounds", "2",
            "--model", "model-other", "--role", "implementer.first",
        )
        self.assertEqual(code, 0, err)

        # Candidate is promote_eligible (2/2 clean streak)
        code, out, err = run(
            "scorecard", "--policy", RAMP_POLICY, "--state-dir", self.state,
            "status", "--model", "model-cand", "--role", "implementer.first", "--json",
        )
        self.assertEqual(code, 0, err)
        cst = json.loads(out)
        self.assertEqual(cst["step"], 1)
        self.assertEqual(cst["clean_streak"], 2)
        self.assertTrue(cst["promote_eligible"])
        self.assertEqual(cst["latest_bench"]["verdict"], "pass")

        # Promote candidate from step 1 -> step 2
        code, out, err = run(
            "scorecard", "--policy", RAMP_POLICY, "--state-dir", self.state,
            "promote", "--model", "model-cand", "--role", "implementer.first", "--approved-by", "alice",
        )
        self.assertEqual(code, 0, err)
        self.assertIn("step (model-cand / implementer.first): 1 -> 2", out)

        # Bad streak auto-demotes candidate back from step 2 -> step 1 (RAMP_POLICY has demote.needs_human: false, streak: 2)
        for task in ("b1", "b2"):
            code, _, err = run(
                "scorecard", "--policy", RAMP_POLICY, "--state-dir", self.state,
                "record", "--task", task, "--first-run", "fail", "--fix-rounds", "1",
                "--model", "model-cand", "--role", "implementer.first",
            )
            self.assertEqual(code, 0, err)
        code, out, err = run(
            "scorecard", "--policy", RAMP_POLICY, "--state-dir", self.state,
            "status", "--all", "--json",
        )
        self.assertEqual(code, 0, err)
        all_st = json.loads(out)
        self.assertEqual(len(all_st["candidates"]), 1)
        self.assertEqual(all_st["candidates"][0]["step"], 1)

    def test_model_without_role_exits_2(self):
        code, _, err = run("scorecard", "--state-dir", self.state, "status", "--model", "m1")
        self.assertEqual(code, 2)
        self.assertIn("--model and --role must be given together", err)


class GardenModelSlicing(BenchTestCase):
    def _run_rec(self, task: str, impl_model: str, *extra: str):
        code, _, err = run(
            "scorecard", "--state-dir", self.state, "record",
            "--task", task, "--config", DEFAULT,
            "--stages", "start,implement,verify",
            "--role-model", "orchestrator=model-o",
            "--role-model", f"implementer.first={impl_model}",
            *extra,
        )
        self.assertEqual(code, 0, err)

    def test_garden_filter_by_model_and_garden_models_compare(self):
        # Empty state dir creates nothing
        code, out, err = run("garden", "--state-dir", self.state, "--config", DEFAULT, "models")
        self.assertEqual(code, 0, err)
        self.assertIn("no records", out)
        self.assertFalse(self.state.exists())

        # Record 4 runs for incumbent (2 failed verify loops -> finding!) and 4 clean runs for candidate
        for i in range(4):
            extra = ("--loop", "verify=1") if i < 2 else ()
            self._run_rec(f"inc-{i}", "model-inc", *extra)
        for i in range(4):
            self._run_rec(f"cand-{i}", "model-cand")

        # garden --model model-inc triggers finding (exit 1)
        code_inc, out_inc, err = run(
            "garden", "--policy", GARDEN_POLICY, "--state-dir", self.state, "--config", DEFAULT,
            "--model", "model-inc", "--role", "implementer.first", "--json",
        )
        self.assertEqual(code_inc, 1, err)
        d_inc = json.loads(out_inc)
        self.assertEqual(d_inc["filter"], {"model": "model-inc", "role": "implementer.first"})
        self.assertEqual(d_inc["records"]["run"], 4)

        # garden --model model-cand is clean (exit 0)
        code_cand, out_cand, err = run(
            "garden", "--policy", GARDEN_POLICY, "--state-dir", self.state, "--config", DEFAULT,
            "--model", "model-cand", "--role", "implementer.first", "--json",
        )
        self.assertEqual(code_cand, 0, err)
        self.assertEqual(json.loads(out_cand)["records"]["run"], 4)

        # garden --role without --model exits 2
        code_bad, _, err_bad = run("garden", "--state-dir", self.state, "--config", DEFAULT, "--role", "implementer.first")
        self.assertEqual(code_bad, 2)
        self.assertIn("--role requires --model", err_bad)

        # garden models comparison with delta
        code_cmp, out_cmp, err = run(
            "garden", "--policy", GARDEN_POLICY, "--state-dir", self.state, "--config", DEFAULT, "--json",
            "models", "--role", "implementer.first", "--model", "model-inc", "--model", "model-cand",
        )
        self.assertEqual(code_cmp, 1, err)  # model-inc has findings
        cmp_data = json.loads(out_cmp)
        self.assertEqual([m["model"] for m in cmp_data["models"]], ["model-inc", "model-cand"])
        self.assertEqual(cmp_data["models"][0]["fix_rounds"]["value"], 0.5)
        self.assertEqual(cmp_data["models"][1]["fix_rounds"]["value"], 0.0)
        self.assertEqual(cmp_data["delta"]["fix_rounds"], -0.5)

        # Text output renders table and delta line
        code_txt, out_txt, _ = run(
            "garden", "--state-dir", self.state, "--config", DEFAULT,
            "models", "--role", "implementer.first", "--model", "model-inc", "--model", "model-cand",
        )
        self.assertEqual(code_txt, 0)
        self.assertIn("garden models: example  role implementer.first", out_txt)
        self.assertIn("delta (model-cand - model-inc):", out_txt)


if __name__ == "__main__":
    unittest.main()
