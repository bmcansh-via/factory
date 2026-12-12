# The `factory` tool

`bin/factory` is a Python CLI (backed by `lib/factory/`) that checks and uses a `factory.yml`. It needs Python 3.10+, PyYAML and jsonschema. The skill does not need it.

```sh
python3 -m pip install --require-hashes -r requirements.txt   # PyYAML and jsonschema, pinned
bin/factory validate [PATH] [--root DIR] [--strict]
bin/factory render [DOC] --write | --check [--config FILE]
bin/factory check-doc [DOC] [--unmarked] [--config FILE]
bin/factory plan --ask ID [--fact NAME=true|false ...] [--platforms a,b] [--board-file OUT.json]
bin/factory migrate [PATH] [--write | --check]
bin/factory scorecard [--policy FILE] [--state-dir DIR] init|record|amend|status|promote|demote
bin/factory garden [--policy FILE] [--state-dir DIR] [--config PATH] [--model M [--role R]] [--json | --html PATH] [propose|mark|verify|models]
bin/factory bench validate|prepare|audit|probe|package|score|record|status ...
bin/factory preflight SPEC [--header-only] [--config PATH] [--stage ID] [--fact NAME=true|false ...]
                           [--input CHECK=PATH ...] [--files FILE] [--strict] [--json]
bin/factory derive (--base REF | --repo ID=REF ... | --files FILE) [--root DIR] [--config PATH]
                   [--fact NAME=true|false ...] [--json]
bin/factory next --run FILE [--config PATH] [--json [--since SEQ]]
bin/factory next --run FILE [--config PATH] start --ask ID [--fact NAME=true|false ...] [--platforms a,b]
bin/factory next --run FILE [--config PATH] record (--stage ID --result started|passed|failed
                 | --gate ID=OUTCOME | --rescope STAGE | --fact NAME=true|false ...
                 | --external TOPIC [--key KEY] [--status S] [--data JSON])
bin/factory next --run FILE [--config PATH] scorecard-args [--aborted]
bin/factory guard [--config PATH] [--json]
bin/factory doctor [--manifest PATH] [--root DIR] [--platform NAME] [--json]
bin/factory sync-tools --target claude|codex|cursor|antigravity|t3 [--manifest PATH] [--root DIR] [--scope project|user] [--platform NAME] [--write]
```
```

| Command | Does |
|---|---|
| `validate` | Schema check, then semantic checks: ids, stage references, acyclic `needs`, roles, facts, skip rules, hotspot vector files. On version 2 also: `on_fail` runs earlier, checks and stages agree, platform keys are declared, a skip rule that never applies warns, `repos[].guard` sits on a `kind: orchestrator` repo (`[guard-kind]`), each `guard.allow` entry is repo-relative (`[guard-allow]`), and `guard.allow_env` does not name `FACTORY_GUARD_ALLOW` (`[guard-allow-env]`); a generic shell variable there (`PATH`, `HOME`, `SHLVL`...) warns. `validate` and `guard` also reject two repos whose paths are the same existing folder, resolved against the folder that holds `factory.yml`, `docs/factory.yml` or `factory/factory.yml` (`[guard-same-folder]`). On version 2 also, each fact's `derive` rule names one source that can fire, with `--root` a path glob that matches no file of the repos under the root warns `[glob-dead]`, and `stages[].uses` rejects blank entries and warns on duplicates (`[stage-uses]`). |
| `render` | Rewrites the blocks between `<!-- factory:ID -->` markers in a doc (`gates` and `loops` among them), or prints a diff of what differs. Without DOC it uses `render.doc`, resolved against the current directory. |
| `check-doc` | Compares a hand-written doc (`--unmarked`) or a marked doc against the file. Without DOC it uses `render.doc`, resolved against the current directory. |
| `plan` | Prints the stage lines, `loop:` lines, gates, stage plugins (`uses:`, when any planned stage declares `uses`) and per-platform tasks an ask would take, and can write a board task file (each task includes `uses` when its stage declares it). See [`plugins.md`](../skills/factory/references/plugins.md). |
| `migrate` | Converts a version 1 file to version 2 and prints it; `--write` replaces the file, `--check` exits 1 while it is still version 1 or does not validate. Refuses, and leaves the file alone, when the input does not validate, when the result would not validate or would hold different content, and on a layout it does not edit (a flow-style gates list or gate, a gate whose dash sits on its own line or whose first two keys are both dropped, a key from a merge key); the message names the layout. |
| `scorecard` | Keeps an append-only log of finished tasks, finished runs and benchmark verdicts, and derives ramp streaks from task records (global ramp, or per-candidate `--model M --role R` ramps optionally gated by `--require-bench` / `require_bench: true`). Each event is checked against `../schema/ramp-log.v1.schema.json` before it is written. The orchestrator records every run it finishes, failed and aborted ones included, before its final report. `record --stamp-file PATH` adds the sha256 of another file, such as the roster, beside the `factory.yml` hash. Thresholds come from a `--policy` file. See [`scorecard.md`](../skills/factory/references/scorecard.md). |
| `garden` | Reads the run records for the project in `factory.yml` (optionally filtered with `--model M [--role R]`) and prints, per stage, role, gate and skip rule, each metric as k/n, and per review category the runs it came up in. With `--policy` it marks rows over a threshold as findings and rows under the minimum count as not enough data; without it, counts only. `--html PATH` (or `-` for stdout) writes a self-contained HTML Run Matrix and interactive Run Replay report. `models` slices and compares live-run metrics across models (with an incumbent-vs-candidate delta when two `--model` flags are given). `propose` registers an edit to `factory.yml` with the metric it should move, `mark` records it applied, kept, reverted or withdrawn, and `verify` compares the runs before and after it and prints a verdict and a proposal. Only `propose` and `mark` write, and only to the ramp log; nothing edits `factory.yml`. See [`garden.md`](../skills/factory/references/garden.md). |
| `preflight` | Run before the reviewer is dispatched. Lints the spec header (`GOAL`, `DONE MEANS`, `NEVER`, `OWNER`, in order, each with content) and, for each check of the stage (`review` by default) whose `when` holds, confirms the input its `decided_by` names exists: a non-empty `--input` file for `evidence`, the `--files` list for `diff`, a passing header for `reviewer`. A check without `decided_by` is reported `undeclared` and warns. It never decides whether a check passed. `--header-only` runs only the lint and reads no `factory.yml`. See [`preflight.md`](../skills/factory/references/preflight.md). |
| `derive` | Run once the diff exists, before verify. Reads the changed files (`git diff REF...HEAD` for `--base` or per `--repo`, or a `--files` list) and matches them against each fact's `derive` rule: its own globs, the hotspot globs, or the globs of more than one platform under `platforms.paths`. Prints one `--fact` line per fact that has a value, for `plan` and `preflight`. A hit only raises a fact to true, an explicit `false` that a hit raises is marked `raised`, and stderr says which file and glob did it. See [`derive.md`](../skills/factory/references/derive.md). |
| `next` | Replays a run log (JSONL, `../schema/run-log.v1.schema.json`) against the `factory.yml` it started with and prints the one next step: `run`, `loop`, `rescope`, `wait`, `stop` or `done`. `--json --since SEQ` replays once and prints `{tip, entries}` for every `seq > SEQ`. `start` pins the file's SHA-256 and a changed file is refused; `record` appends one stage result, gate answer, rescope, fact or `--external` signal only when the transition rules allow it, and counts strikes per `on_fail` target; `scorecard-args` prints the flags `scorecard record` takes for the run. Only `start` and `record` write, and only to the run log. See [`next.md`](../skills/factory/references/next.md). |
| `guard` | Validates the file as `validate` does, then prints `guard: N rules from <file>` and one line per rule the [guard hook](guard.md) enforces: `never-edit` and `never-read` per repo that declares `never`, `checkout` per `kind: orchestrator` repo. `--json` prints the object the hook caches. It runs no git; the only paths it resolves are the repo folders for `[guard-same-folder]`. Exits 1 when the file does not validate. |
| `doctor` | Reads a portable, secret-free MCP & skill manifest (`factory/mcps.{yml,json}` against `../schema/mcps.v1.schema.json`) and reports skill symlink status, `factory` skill presence, T3 Antigravity config links (`rules`, `skills.json`), stdio binary availability, and MCP registration across Claude Code, Codex CLI, Cursor, and Antigravity. Exits 1 when any `required: true` MCP, declared skill symlink, or T3 Antigravity link is missing, 2 on IO/schema/secret errors, 3 on unsupported `version`. |
| `sync-tools` | Non-destructively merges declared MCPs from `factory/mcps.{yml,json}` (filtered by `platforms`) into project-local (default) or `--scope user` configs for `claude`, `codex` (TOML-aware), `cursor`, `antigravity` (`.agents/mcp_config.json` or `~/.gemini/config/mcp_config.json`, plus symlinking `~/.gemini/config/{rules,skills.json}` into T3 Antigravity userdata `config/` when `--scope user`), or prints `t3_mcp_server_update` JSON payloads for `t3`. Dry-run by default; pass `--write` to modify files. |
| `bench` | Manifest-driven historical replay bake-offs for pre-integration model evaluation (`../schema/bench-manifest.v1.schema.json`). `validate` checks the manifest, repos and prompt leaks; `prepare` materializes a clean `git archive` checkout at `parent_sha`; `audit` checks isolation, scope, limits and contamination; `probe` runs deterministic verification commands; `package` and `score` build and unblind cross-lab judge packets; `record` and `status` log and inspect benchmark verdicts in `ramp-log.yml`. See [`bench.md`](../skills/factory/references/bench.md). |

Exit codes: 0 clean, 1 findings, 2 usage, I/O or parse error, 3 unsupported `version`. `garden`, and
`scorecard record` for a run, exit 2 when their `factory.yml` does not load or validate, an
unsupported `version` included; for them 3 means an unsupported policy `version`.
`next` exits 1 on a `wait` for a human, a `stop` and a refused event; 2 when its `factory.yml` does
not validate or is not the file the run started with; 3 for a version 1 file or a run log whose
`log_version` it does not read.

## Upgrading a garden policy to 0.4.4

Add `review_category` with `min_runs_with` and `min_runs` (see [`garden.md`](../skills/factory/references/garden.md#policy)). Without it, every `garden` command given that policy exits 2; with it, 0.4.3 refuses the policy.
