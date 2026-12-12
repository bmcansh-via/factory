# Bench

`bin/factory bench` runs the project-agnostic mechanics of an offline historical-replay bake-off
comparing an incumbent model against a candidate model for a role before live integration.

Consuming projects own their golden task manifests, probes, rubrics and pass/fail thresholds.
`factory` owns manifest validation, isolated checkout preparation (`git archive` at `parent_sha`),
leak and scope auditing, deterministic probe execution, blinded cross-lab judge packaging and
unblinding, and append-only verdict logging.

## Manifest

Schema: `schema/bench-manifest.v1.schema.json`.

```yaml
version: 1
project: example
suite: golden-v1
defaults:
  limits:
    timeout_seconds: 300
    probe_timeout_seconds: 120
    max_diff_bytes: 65536
    max_files_changed: 10
  rubric:
    - id: correctness
      description: Satisfies the task prompt without regressions.
      weight: 2
    - id: minimal
      description: Diff stays focused and avoids unrelated churn.
      weight: 1
tasks:
  - id: fix-parser-edge
    repo: app
    parent_sha: 0123456789abcdef0123456789abcdef01234567
    target_sha: fedcba9876543210fedcba9876543210fedcba98   # optional; used only for leak auditing
    role: implementer.first
    prompt: Fix the edge case in src/parser.py.
    probe_cmd: ["python3", "-m", "unittest", "tests/test_parser.py"]
    allowed_paths: ["src/**", "tests/**"]
    forbidden_patterns: []
```

`prompt_file` (relative to the manifest directory) may be used instead of or alongside `prompt`.
`target_sha` is never written into the isolated checkout; `validate`, `prepare` and `audit` flag
any occurrence of it (or its 7-character prefix) as contamination.

## Commands

```sh
factory bench validate MANIFEST [--root DIR] [--strict] [--json]
factory bench prepare MANIFEST --task ID --out DIR [--root DIR] [--repo ID=PATH ...] [--json]
factory bench audit DIR [--manifest MANIFEST --task ID] [--out-diff FILE] [--json]
factory bench probe MANIFEST --task ID --workdir DIR [--timeout N] [--out FILE] [--json]
factory bench package MANIFEST --task ID --arm NAME=DIR --arm NAME=DIR [...] --out DIR
    [--probe-file NAME=PATH ...] [--seed N] [--json]
factory bench score --package DIR --verdict FILE [--out FILE] [--json]
factory bench record [--state-dir DIR] --project PROJECT --suite SUITE
    --candidate MODEL --incumbent MODEL --role ROLE
    --verdict pass|fail|inconclusive --wins N --losses N --ties N [--tasks N]
    [--probe-pass-candidate N --probe-pass-incumbent N]
    [--judge-model MODEL] [--manifest FILE | --manifest-sha256 HEX]
    [--package-sha256 HEX] [--note TEXT] [--json]
factory bench status [--state-dir DIR] [--project PROJECT] [--candidate MODEL] [--role ROLE] [--json]
```

## Workflow

1. **Validate the suite.** `factory bench validate MANIFEST --root <workspace> --strict` checks
   the manifest schema, verifies that each task's repo and `parent_sha` exist, and rejects
   `target_sha` or `forbidden_patterns` leaked into prompts.
2. **Prepare isolated checkouts.** Run `factory bench prepare MANIFEST --task ID --root <workspace> --out <dir>`
   once per arm (incumbent and candidate). Each checkout is extracted with `git archive` at
   `parent_sha` and initialized as a fresh single-commit git repo (`bench-base`) with zero remotes
   and zero upstream history.
3. **Run the models** in their respective isolated checkouts using your harness or roster runner.
4. **Audit and probe.** Run `factory bench audit <dir> --manifest MANIFEST --task ID` to check
   git isolation, diff limits, `allowed_paths` scope and contamination. Run
   `factory bench probe MANIFEST --task ID --workdir <dir> --out probe.json` to execute the
   deterministic verification command.
5. **Package for a blinded cross-lab judge.** Run `factory bench package` with `--arm` for each
   checkout and `--probe-file` for each probe JSON. It randomly permutes the arms into `arm_a`,
   `arm_b`, ..., scrubs arm names and workdir paths, writes `judge-packet.md` and
   `judge-packet.json`, and keeps the mapping in `blinding-key.json` (`0600`).
6. **Unblind and score.** Pass the judge's JSON verdict to `factory bench score --package <dir> --verdict verdict.json`.
   It verifies `judge-packet.json` against `package_sha256`, unblinds the winner and weighted
   rubric totals, and warns if `judge_model` shares a lab with an arm.
7. **Record the verdict.** After aggregating suite results against the project's thresholds, run
   `factory bench record` to append a `kind: bench` event to `ramp-log.yml`.
8. **Enter a live ramp.** Once a candidate has a `pass` bench verdict, initialize its per-model
   ramp with `factory scorecard --policy POLICY init --model <candidate> --role <role> --step 1 --require-bench`
   (see [`scorecard.md`](scorecard.md)), and compare live runs post-integration with
   `factory garden models` (see [`garden.md`](garden.md)).

## Exit codes

0 clean / pass, 1 findings / probe fail or timeout, 2 usage, IO, parse, schema or tampered-package error, 3 unsupported manifest `version`.
