# factory

A cross-harness multi-agent pipeline with one skill, `factory` (Claude Code, Codex, Antigravity,
Cursor, and T3 Code). It tells an agent how to run multi-stage work (spec, implement, verify,
review, open PR, land) through three layers instead of one long thread.

| Layer | Does |
|---|---|
| Main session | The thread you talk to. Handles simple asks itself; for a multi-stage task it briefs one orchestrator, then relays decisions, blockers and the final report. |
| Orchestrator | One long turn per task. Picks the first stage, writes the spec, dispatches workers, runs the checks, sends one report. Writes no code. |
| Workers | One narrow brief each, with the spec inlined. They implement, review or research, and start no workers of their own. |

![The factory: ask, conduct, build, cross-check, ship](docs/factory.png)

The skill also carries the rules that keep this honest: a spec that opens with GOAL, DONE MEANS,
NEVER and OWNER; slices with owned paths when the work splits three or more ways; verify before
review before PR; a review gate run by a model from another family; human gates; a two-strike rule
for failing workers; `stage: a → b` lines in every report; and a fixed final-report shape. The full
text is in [`skills/factory/SKILL.md`](skills/factory/SKILL.md).

## Install

**Any harness (`.agents/skills/` — Antigravity, Codex, Cursor, Claude Code):**

```sh
npx skills add bmcreations/factory
```

For project-wide adoption with zero per-machine setup, install or vendor `skills/factory/` into
your repository's `.agents/skills/factory/` (with `.claude/skills/factory -> ../../.agents/skills/factory`
for Claude Code). For Antigravity global discovery, register `skills/` in `~/.gemini/config/skills.json`
and run `bin/factory sync-tools --target antigravity --scope user --write` to link global `rules`
and `skills.json` into T3 Code's Antigravity provider config.

**Claude Code plugin:**

```sh
claude plugin marketplace add bmcreations/factory
claude plugin install factory@factory --scope user      # every project on this machine
```

For one repository, run the second command inside it with `--scope project`. That writes
`enabledPlugins` to the repo's `.claude/settings.json`, so teammates are prompted to install it too.
To check it loaded, start a session and ask which skills it has; `factory` (or `factory:factory`)
should be listed.

## Use it

The skill loads when a task has several stages or needs more than one worker, or when the project
has a `factory.yml` or `docs/pipeline.md`. A skill only loads when its description matches, so to
make "start an orchestrator" the default across all harnesses, add a line to your `AGENTS.md` and
`CLAUDE.md` (and `.agents/rules/factory.md` with `trigger: always_on` for Antigravity), for example:
*For a multi-stage task, follow the `factory` skill and `factory.yml`.*

The orchestrator starts with `delegate_task` in T3 Code (any provider; same-project workers are its
children, and cross-project worktree workers use `t3_thread_launch`), the `Agent` tool in plain
Claude Code, `spawn_agent` in plain Codex, or `invoke_subagent` in plain Antigravity.

## Configure it for a project

The skill holds the generic rules. A project supplies its stages, asks, gates, review checks, roles
and limits in a `factory.yml` at the repo root (or in `docs/` or `factory/`). Copy
[`factory.default.yml`](skills/factory/references/factory.default.yml) and edit it;
[`schema/factory.v2.schema.json`](schema/factory.v2.schema.json) describes every key. A project that
prefers prose can keep a `docs/pipeline.md` from
[`stages-template.md`](skills/factory/references/stages-template.md) instead. Any stage may also
declare plugins (skills, commands or tools) under `uses` without changing the stage's checks or
gates; see [`plugins.md`](skills/factory/references/plugins.md) and the runnable Spec Kit example
in [`docs/examples/speckit/`](docs/examples/speckit/). Model choice is per device (`~/.config/factory/roster.md`, falling back to `~/.claude/roster.md`),
so `factory` ships only a shape for it:
[`roster-template.md`](skills/factory/references/roster-template.md).

Version 1 files still read, with a note, until v0.5.0; `bin/factory migrate` converts them.

## Tool and hook

`bin/factory` (Python 3.10+, PyYAML and jsonschema) checks and uses a `factory.yml`. Exit codes:
0 clean, 1 findings, 2 usage, I/O or parse error, 3 unsupported `version`. Full usage, per-command
behaviour and exit-code exceptions are in [`docs/cli.md`](docs/cli.md).

| Command | Does |
|---|---|
| `validate` | Schema and semantic checks on a `factory.yml` |
| `render`, `check-doc` | Rewrite or compare the marked blocks of a pipeline doc |
| `plan` | Print the stages, loops and gates an ask would take |
| `derive` | Raise facts from the paths a diff changed |
| `preflight` | Lint a spec header and confirm each review check's input exists |
| `next` | Replay a run log and print the next step |
| `scorecard`, `garden` | Keep the ramp log; report per-stage metrics and track edits to `factory.yml` |
| `migrate` | Convert a version 1 file to version 2 |
| `guard` | Print the rules the guard hook enforces |
| `doctor`, `sync-tools` | Check and merge portable MCP and skill configs across Claude, Codex, Cursor, Antigravity, and T3 |

The plugin also ships a `PreToolUse` guard hook that enforces a project's `never-edit`,
`never-read` and `checkout` rules. It is a backstop against an agent's slip, not a security
boundary; see [`docs/guard.md`](docs/guard.md).

For zero-poll waiting, `.mcp.json` registers the `factory-events` stdio MCP server
([`mcp/events.py`](mcp/events.py), standard library only). It watches `<run>.jsonl` with
`kqueue`/`inotify` and pushes cursor-indexed SEP-3415 (`io.modelcontextprotocol/events`)
occurrences, Claude Code Channel frames (`--channel`), webhooks and resource updates whenever a
stage becomes ready, a gate waits or resolves, or `--external` signals complete a barrier; see
[`docs/specs/factory-events.md`](docs/specs/factory-events.md).

## Docs

| | |
|---|---|
| [`skills/factory/SKILL.md`](skills/factory/SKILL.md) | The skill an agent reads |
| [`AGENTS.md`](AGENTS.md) | Rules for changing this repo, and the checks to run first |
| [`docs/cli.md`](docs/cli.md) | Every `bin/factory` command, flag and exit code |
| [`docs/guard.md`](docs/guard.md) | The guard hook: rules, caching, escape hatch, limits |
| [`docs/architecture.md`](docs/architecture.md) | The north star and the repo layout |
| [`skills/factory/references/`](skills/factory/references) | Notes per command and recipes: scorecard, garden, preflight, derive, next, plugins |
| [`docs/examples/speckit/`](docs/examples/speckit) | Runnable stage-plugin example wiring Spec Kit into `spec` |
| [`docs/specs/`](docs/specs) | Design specs |

## Status

Version 0.4.12. A small role-play check, run on 0.1.0 (Sonnet, no tools, no user-level instructions,
5 runs per arm, 3 scenarios, with and without the skill text) found the skill changes behaviour:
under "skip the ceremony" pressure the main session started one orchestrator and kept review in 5 of
5 runs against 0 of 5 without the skill, and after two failed attempts it re-scoped without a third
same-brief retry in 4 of 5 runs against 1 of 5. This is a scripted prompt check, not a run against
real workers. Expect changes. Issues and pull requests are welcome.

## License

Apache-2.0. See [LICENSE](LICENSE).
