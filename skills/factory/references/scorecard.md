# Scorecard

`bin/factory scorecard` keeps a log of finished tasks and finished runs, and derives streaks from
the task records. A project uses
it to move work to a new kind of worker one step at a time: promote after a run of clean tasks,
demote after a run that needed fixes. The tool owns the mechanism. The thresholds belong to the
project, in a policy file passed with `--policy`; the plugin ships none.

## State

The state dir is `$FACTORY_STATE_DIR`, else `~/.claude/state/factory/`; `--state-dir` overrides both.

| File | Holds |
|---|---|
| `ramp-log.yml` | Append-only list of events, each with a `seq` counted from 1: `step` (init, promote, demote), `record` (one finished task or run), `amend` (a correction to a record), `improvement` and `improvement-mark` (written by `garden propose` and `garden mark`). |
| `ramp-step.yml` | `{step, since_seq}`: the current step, and the log position where it began. |
| `ramp.lock` | `flock` target. Every write holds it. |

Counters are never stored. They are recomputed from the records after `since_seq`, with
amendments applied, so an amendment changes the streak without rewriting history. A step change
moves `since_seq`, which resets the counters. A log whose `seq` values are not 1..N is refused as
edited by hand.

Each event is checked against `schema/ramp-log.v1.schema.json` before it is appended; an event
that does not fit is refused and nothing is written. Reading never checks, so a log from an earlier
version still loads. The one exception is a float where the schema wants an integer, such as
`loops: {verify: 1.0}` left by a hand edit: `scorecard status` and `garden` read a whole float as
its integer and print `factory: warning: seq N: <field> is 1.0, not an integer; read as 1` on
stderr. Output and exit codes are unchanged. A write with a float in an integer field is refused.

## Commands

```sh
factory scorecard [--policy FILE] [--state-dir DIR] init [--step N] [--model M --role R [--require-bench]]
factory scorecard ... record --task ID [--config PATH] [--status completed|failed|aborted]
    [--findings N --worst none|nit|minor|major|blocker] [--overridden] [--stamp-file PATH ...]
    [--note TEXT]
    # task record
    --first-run pass|fail --fix-rounds N [--role ROLE] [--model M]
    # run record
    --stages A,B,C [--skipped A,B] | --stage-lines FILE
    [--spec-changed] [--gate ID=approved|rejected|overridden ...] [--loop STAGE=N ...]
    [--strike STAGE=N ...] [--wake STAGE=N ...] [--role-model ROLE=MODEL ...]
    [--review-finding PASS:CATEGORY:SEVERITY:COUNT ...]
factory scorecard ... amend SEQ --set FIELD=VALUE [--set ...] --reason TEXT
factory scorecard ... status [--model M --role R | --all] [--json]
factory scorecard ... promote [--approved-by NAME] [--model M --role R]
factory scorecard ... demote  [--approved-by NAME] [--model M --role R]
```

- `record` starts the log at the policy's `start_step` (default `min_step`, else 0) when none exists, refuses a task id that is already recorded
  (amend it instead), and refuses `--findings 0` with a worst severity, or the reverse. Task and
  run records share one id namespace: a run record takes the run's id (the board root id, or the
  ask and a date), and a retried run gets a new id with the earlier seq in `--note`.
- `record` prints the config it hashed, `factory.yml: <path> <first 12 hex>`, then
  `stamp: <name> <first 12 hex>` per `--stamp-file`, then `recorded seq N`.
- Without `--policy`, `status` shows counters only and `promote`/`demote` exit 2.
- `promote` and `demote` exit 1 when the record does not allow the move, or when the policy
  requires a human and `--approved-by` is missing.
- After each `record`, a demotion is applied when the policy sets `demote.needs_human: false`.

## Two shapes of record

A record with `stages` is a run record; one without is a task record.

| | Task record | Run record |
|---|---|---|
| Is | one worker's finished task | one ask taken through the pipeline |
| Written with | `--first-run`, `--fix-rounds` | `--stages` or `--stage-lines` |
| Ramp counters | counted | never counted |

The orchestrator writes a run record for every run it finishes, completed, failed or aborted,
before it sends its final report, with `--config` set to the pinned `factory.yml`.

Run-record flags without `--stages` or `--stage-lines` exit 2. So do `--first-run`,
`--fix-rounds`, `--role` and `--model` on a run record, and `--stage-lines` together with
`--stages` or `--skipped`.

`--config` is a `factory.yml` or a directory holding one; without it the tool looks in the current
directory. A run record needs one that loads and validates, or it exits 2. A task record never
fails because of it: with a valid config it is stamped, with none it is written unstamped, and a
file that was found but did not load or validate is named in a stderr warning. Only an explicit
`--config` that cannot be read exits 2.

### Fields

Beside the five keys every record has (`first_run_pass`, `findings`, `worst`, `fix_rounds`,
`overridden`). "Tool" means the caller cannot set it.

| Field | Record | Source | Meaning |
|---|---|---|---|
| `status` | both | `--status`, default `completed` | Absent reads as `completed`. `failed`: the work could not be finished. `aborted`: a person or the orchestrator stopped it. |
| `project` | both | tool | The config's `project`. The state dir is shared by every project on the machine. |
| `factory_sha256` | both | tool | SHA-256 of the config file's bytes. |
| `factory_version` | both | tool | `version` in the plugin's `plugin.json`; omitted when it cannot be read. |
| `stamps` | both | `--stamp-file PATH`, repeatable | SHA-256 of each file's bytes, keyed by its basename; never its contents or its directory. Written only when a flag is given. Two files with one basename, or a file that cannot be read, exit 2 and write nothing. Not amendable, like the other stamps. |
| `role`, `model` | task | `--role`, `--model` | The role the task filled and the model it ran on. |
| `models` | run | `--role-model ROLE=MODEL` | The model each role ran on. A role the listed stages use with no model is named in a stderr warning. |
| `stages` | run | `--stages` | Stages that started, in order; unique and non-empty. |
| `stage_reached` | run | tool | The last entry of `stages`. |
| `skipped` | run | `--skipped` | Stages a skip rule removed; disjoint from `stages`. |
| `gates` | run | `--gate ID=OUTCOME`, repeatable, in the order asked | Outcomes `approved`, `rejected`, `overridden` (a person cleared the gate against its approver's answer). |
| `loops` | run | `--loop STAGE=N` | Times that stage's result failed and work went back. |
| `strikes` | run | `--strike STAGE=N` | Two-strike hand-backs at that stage. |
| `wake_ups` | run | `--wake STAGE=N` | Wake-ups of the main session at that stage, not counting gate asks or the final report. |
| `spec_changed` | run | `--spec-changed` | The spec was edited after implementation started. Always written. |
| `review_findings` | run | `--review-finding PASS:CATEGORY:SEVERITY:COUNT`, repeatable | Review findings by category: one entry per category and severity in each review pass, in the order given. Written only when a flag is given. |

On a run record `fix_rounds` is the sum of `loops`, and `first_run_pass` is true when `loops` is
empty and `status` is `completed`. Stage, gate and role ids must exist in the config (`human` is
not a role a model fills), and keys of `loops`, `strikes` and `wake_ups` must be in `stages`;
otherwise `record` exits 2.

The default stamp is still `factory.yml` alone. An edit to a file it does not cover, such as the
roster or the skill text, changes results without changing `factory_sha256`. To record those, the
orchestrator can pass `--stamp-file ~/.claude/roster.md --stamp-file <plugin>/skills/factory/SKILL.md`;
`garden verify` then lists `stamp <name> differs` when the two windows saw different files.

`review_findings` is a flat list of `{pass, category, severity, count}`; `pass` numbers the review
passes of the run from 1, so two passes stay apart. `category` is a free-form slug of lowercase
letters, digits, `-` and `_` (`correctness`, `test-coverage`, `simplification`). `severity` is `nit`,
`minor`, `major` or `blocker`, the same words `--worst` takes without `none`. `count` is a whole
number of 1 or more. A pass, category and severity given twice, or a flag that does not split into
four parts, exits 2. It adds no counter: `findings`, `worst` and `fix_rounds` still come from their
own flags, and the tool does not check that they agree with the list. `garden` reads it for its
`review_category_recurs` rows (see [`garden.md`](garden.md)).

### Stage lines

`--stage-lines FILE` reads the stages and the skipped stages from the `stage:` lines the
orchestrator copies into its final report, or from what `factory plan` prints:

```text
stage: start → spec → implement
stage: implement → verify (review skipped: copy_flag_or_config_only)
- `stage: verify -> open PR [review skipped: docs only]`
stage: open PR (land skipped: draft)
```

Stage ids or names both work, `→` or `->`, the skip note in `(...)` or `[...]` with `; ` between
skips, with or without a leading `- ` and backticks. Other lines are ignored. A stage seen twice is
listed once, where it first ran; loops are not inferred from repeats, so pass `--loop` for them.
A name that is not a stage, a note that names no `<stage> skipped: <reason>`, text after the
note, or a file with no `stage:` line exits 2.

## What the ramp counts

The counters read task records only. A run record is never counted, and neither is a record whose
`status` is `aborted`. A clean record must also have `status` `completed`, so a `failed` task
breaks the clean streak; whether it counts as bad still depends only on its fix rounds. A record
from v0.4.0 has neither `stages` nor `status`, so it is counted as it was then. `records` in
`status` output is the number of counted records.

v0.4.0 reading a log that holds run records would count them, so do not point an older checkout at
a state dir once run records are in it.

## Amend

`amend` takes `first_run_pass`, `findings`, `worst`, `fix_rounds`, `overridden`, `note`, `status`,
`role` and `model`. On a run record it also takes `stages`, `skipped`, `spec_changed`,
`gates.<id>` (comma-separated outcomes), `loops.<stage>`, `strikes.<stage>`, `wake_ups.<stage>`
(0 removes the key), `models.<role>` and `review_findings` (comma-separated `PASS:CATEGORY:SEVERITY:COUNT`
entries that replace the whole list; an empty value clears it).

- `project`, `factory_sha256`, `factory_version` and `stage_reached` are not amendable;
  `stage_reached` follows `stages`.
- On a run record `fix_rounds`, `first_run_pass`, `role` and `model` are refused. Amending `loops`
  or `status` recomputes `fix_rounds` and `first_run_pass` in the same amend.
- Each changed map or list is stored whole, so a later amend builds on the earlier one.
- `stages` cannot be added to a task record. Stage keys are checked against the record's own
  `stages`; `amend` takes no `--config`.

## Candidate `(model, role)` ramps

Pass `--model M --role R` to `init`, `status`, `promote` or `demote` to track an independent ramp
for one candidate model in one role without disturbing the global ramp (`ramp-step.yml`):

- Candidate `step` events carry `model` and `role` in `ramp-log.yml`; their streaks count only
  non-aborted task records matching that `(model, role)` after the candidate's last step event.
- Pass `--require-bench` to `init` (or set `require_bench: true` in the ramp policy) to require a
  passing `bench` verdict for `(model, role)` in `ramp-log.yml` before the candidate can enter a
  live ramp (see [`bench.md`](bench.md)).
- `status --all` prints the global ramp alongside every initialized candidate ramp.
- When `demote.needs_human: false`, `record` and `amend` also auto-demote an initialized candidate
  ramp whose `(model, role)` hits the bad streak.

## Policy

Schema: `schema/ramp-policy.v1.schema.json`.

```yaml
version: 1
steps: [first, second, third]   # names, in order; a step's number is its index
min_step: 0                     # the floor for demotion
# start_step: 0                 # where a fresh log starts; default min_step
promote:                        # omit to never promote
  streak: 5                     # consecutive clean records
  fix_rounds: 0                 # clean: at most this many fix rounds
  worst_at_most: nit            # clean: worst finding no worse than this
  override_breaks_streak: true  # clean: an overridden record is not clean
  first_run_pass: true          # clean: the checks passed on the first run
  needs_human: true             # promotion needs --approved-by
demote:                         # omit to never demote
  streak: 2                     # consecutive bad records
  fix_rounds_at_least: 1        # bad: at least this many fix rounds
  needs_human: false            # applies on record
```

Every key under `promote` and `demote` is required: the tool has no default for a threshold or for
who approves a move. A record is clean when it meets all four `promote` conditions. The numbers
above show the shape, not a recommendation.
