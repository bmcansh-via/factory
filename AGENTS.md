# AGENTS.md

This repo is a Claude Code plugin. Its product is `skills/factory/SKILL.md`, the templates and
default `factory.yml` next to it, and `bin/factory` (backed by the `lib/factory/` Python package),
a tool that validates and uses a `factory.yml`. The tool depends on PyYAML and jsonschema only.

## Rules for changes

- `SKILL.md` frontmatter `description` says only when to use the skill ("Use when..."). Never put
  the workflow in it, or an agent follows the summary and skips the body.
- Keep the skill generic. No company, repo, platform or model names; those belong in a project's
  `docs/pipeline.md` or a device's roster. The templates use `<model>` placeholders.
- Keep `SKILL.md` short enough to read in one pass. Move reference material to `references/`.
- A rule that tells agents what to do goes in as a recipe (what the output is, in order), not as
  a list of prohibitions.
- `bin/factory` is a thin executable launcher for `lib/factory/`, Python 3.10+, with no dependency
  beyond `requirements.txt`. Exit codes: 0 clean, 1 findings, 2 usage/IO/parse, 3 unsupported
  version. A new command gets tests for each exit code it can return.
- `hooks/guard.py` runs on every matched tool call under whatever `python3` is on PATH: it stays
  standard library only and Python 3.9 compatible, and parses no YAML. A key it reads from the
  compiled rules is added to `factory guard --json` in the same change.
- `mcp/events.py` stays standard library only (Python 3.10+) and never writes `<run>.jsonl`
  directly; run-state evaluation uses `bin/factory` (requiring PyYAML and jsonschema in the
  selected interpreter: `RunState` in-process when importable, else `factory next --json --since SEQ`).
- Fixtures under `tests/fixtures/` stay generic: invented platforms, stages and hotspots only.
- `schema/factory.v2.schema.json` is the contract for `factory.yml`. A key added there is
  reflected in `factory.default.yml`, `bin/factory validate` and the tool table in `docs/cli.md`
  in the same change. `schema/factory.v1.schema.json` is read until v0.5.0 and takes no new keys; a new
  check runs on version 2 files only, so a v1 file validates as it did.
- Version bumps: edit `version` in `.claude-plugin/plugin.json` and the `Version X.Y.Z.` line
  under Status in `README.md`, in the same commit.

## Check before committing

```sh
python3 -m pip install --require-hashes -r requirements.txt
python3 -m unittest
bin/factory validate skills/factory/references/factory.default.yml --strict
claude plugin validate .
```

All four should pass; `claude plugin validate` should report no errors. Warnings about a missing icon are known.

## Install from a checkout

```sh
claude plugin marketplace add <path-to-this-checkout>
claude plugin install factory@factory --scope project
```

## If you are an agent using the skill

Read `skills/factory/SKILL.md`. The project's own `factory.yml` (or `docs/pipeline.md`), if any,
supplies the stage table and gates; where the two disagree on stages, the project file wins.
