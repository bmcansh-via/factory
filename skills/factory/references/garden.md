# Garden

`bin/factory garden` reads the run records in the scorecard log and prints, for each stage, role,
gate and skip rule in a project's `factory.yml`, how often it failed, stopped a run, struck out,
woke the main session, or never did its job, and for each review category, how many runs it came up
in. Each row carries its count beside the value, so a
reader can see how little data a number stands on. `garden propose`, `mark` and `verify` then
track one edit to `factory.yml` per stage: the edit is registered with a hypothesis, the person
makes it by hand, and `verify` compares the runs before and after. No command edits `factory.yml`.

It reads only run records (see [`scorecard.md`](scorecard.md)): records with `stages`, written
by the orchestrator once per run. Task records and records written before run records existed
carry no stage data, so they are never in a row.

## Commands

```sh
factory garden [--policy FILE] [--state-dir DIR] [--config PATH] [--model M [--role R]] [--json]
factory garden [PARENT FLAGS] models [--role ROLE] [--model M ...]
factory garden [PARENT FLAGS] propose --stage S --finding KEY:KIND --edit-file FILE \
    --metric KEY:NAME --direction up|down --target X --min-runs N --by NAME [--note TEXT]
factory garden [PARENT FLAGS] mark ID applied|kept|reverted|withdrawn --by NAME [--note TEXT]
factory garden [PARENT FLAGS] verify ID
```

The parent flags (`--policy`, `--state-dir`, `--config`, `--json`) go before the subcommand.

- `--config` is the `factory.yml` the rows are keyed to, or a directory holding one; without it the
  tool looks in the current directory. It must load and validate, or `garden` exits 2.
- Only run records whose `project` equals the config's `project` are read, with amendments
  applied. Task records and other projects' run records are counted in the header and nowhere else.
- Stage-to-role and `on_fail` come from the config given here, not from the one each record was
  made with.
- `--model M` (with optional `--role R`) on the base table filters run records to runs where `M`
  participated (or filled `R`), so live-run findings can be sliced by model post-integration.
- `garden models [--role ROLE] [--model M ...]` compares live-run metrics (`runs`, `stop_rate`,
  `fix_rounds`, `override_rate`, `wake_ups`, and finding count under `--policy`) across models;
  when two `--model` flags are given (`incumbent` then `candidate`), it also prints their delta.
- The table (`garden` with no subcommand) takes no lock and writes nothing. With no log it prints `no records`, exits 0, and the
  state dir is still absent afterwards. With a log that holds no run record for the project it
  prints `no run records for <project> (N task, M other projects)` and exits 0; `--json` then has
  the counts and an empty `rows`.

Exit codes: 0 no finding, 1 at least one row in state `finding`, 2 usage, I/O, no valid config or
a bad policy, 3 a policy `version` other than 1.

An improvement entry on a stage changes that stage's rows, the rows of the gates under it and its
`skip/<s>` row. The most recent entry on the stage decides, skipping withdrawn ones:

| Entry | Rows |
|---|---|
| open (proposed or applied) | state `improvement #ID open`, with the counts still shown (from the cut of the entries before it); the row never fires |
| kept | read only records after the entry's applied mark |
| reverted | read only records after the reverted mark |
| withdrawn | no change |

Role rows span stages, so no entry changes them.

## Metrics

`n` is the number of eligible records and `k` the number that match. For a mean, `k` is the
summed count and the value is `k / n`. A map key that is absent on a record counts as 0.

| Row | Eligible records | k |
|---|---|---|
| `stage/<s>` `fail_rate` | `s` in `stages` | `loops[s]` ≥ 1, or `status` is `failed` and the run stopped at `s` |
| `stage/<s>` `stop_rate` | `s` in `stages` | `status` is not `completed` and the run stopped at `s` |
| `stage/<s>` `strike_rate` | `s` in `stages` | `strikes[s]` ≥ 1 |
| `stage/<s>` `wake_ups` | `s` in `stages` | sum of `wake_ups[s]` (a mean) |
| `role/<r>` `fix_rounds` | a stage in `stages` resolves to `r` | sum of `loops[t]` over stages `t` whose target resolves to `r`; the target of `t` is its `on_fail`, else `t` (a mean) |
| `gate/<g>` `never_rejects` | `g` in `gates` | records with `rejected` in `gates[g]` |
| `skip/<s>` `never_fires` | `s` in `stages` or `skipped` | `s` in `skipped` |
| `run` `fix_rounds` | every run record | `fix_rounds` (a mean) |
| `run` `wake_ups` | every run record | sum of all `wake_ups` (a mean) |
| `run` `override_rate` | every run record | `overridden`, or `overridden` in any gate's outcomes |
| `run` `stop_rate` | every run record | `status` is not `completed` |
| `run` `spec_changed_rate` | every run record | `spec_changed` |
| `gate/<g>` `override_rate` | `g` in `gates` | `overridden` in `gates[g]` |
| `review/<c>` `review_category_recurs` | a stage in `stages` resolves to a `reviewer.*` role | `c` is a category in `review_findings`, once per run |

So a loop at `review` in the default file counts against `implementer.first`: `review` sends failed
work back to `implement`, and `implement` is that role's stage. A loop at `land` counts there too,
because `land` inherits the role of `implement`.

There is one row per stage and kind, per role a stage resolves to (not `human`), per gate, and per
stage with a `when` skip rule. Skip rules have no id, so two `when` rules on one stage share the
`skip/<s>` row. A gate row's `n` counts records that hold the gate, not asks: a run that asked the
gate twice counts once, and counts as a rejection if any ask was rejected. The default file gives 38 rows: 8 stages × 4, 4 roles, 1 gate, 1 skip rule, plus one per review category.

Review rows come from the records, not the config: one per category that a run in the window
names, after the config's rows, in name order, with the worst severity any of those runs gave it.
`n` is every run in the window with a review stage, including the runs that recorded no
`review_findings`. Counting only the runs that carry the field would leave out the clean reviews,
since a run with no findings records none, and every category would look more frequent than it is.
The cost: a run recorded before `--review-finding` existed counts as a clean review. The window is
the most recent `findings.window` runs with a review stage, so runs without one take no place in
it. No improvement entry changes these rows, and `propose --finding` does not take them.

The `run` metrics and `gate/<g>` `override_rate` have no row; `propose --metric` and the verify
guards use them. As a metric, a gate's `never_rejects` row is `reject_rate` and a skip row's
`never_fires` is `skip_rate`. A metric is written `KEY:NAME`, e.g. `stage/verify:fail_rate` or
`run:fix_rounds`.

## Findings

With `--policy`, each row reads the most recent `findings.window` eligible records and gets one
state:

| State | When |
|---|---|
| `not enough data (n < MIN)` | `n` is below the row's minimum: `min_runs` for stage and role rows, `gate_never_rejects_min_asks` for a gate, `skip_never_fires_min_runs` for a skip rule, `review_category.min_runs` for a review row |
| `finding` | stage and role rows: the value is at or above its threshold (`stage_fail_rate`, `stage_stop_rate`, `stage_strike_rate`, `stage_wake_ups`, `role_fix_rounds`); gate and skip rows: `k` is 0; review rows: `k` is at least `review_category.min_runs_with` |
| `ok` | otherwise |

A row's `n` never exceeds `findings.window`, so a minimum above the window keeps its rows at `not
enough data` for good. The table then prints one warning on stderr per such minimum, naming the
row kinds it holds back and both numbers:
`factory: warning: findings.window 3 is below findings.min_runs 4: fail_rate, stop_rate,
strike_rate, wake_ups and fix_rounds rows cannot leave "not enough data"`. `review_category.min_runs`
above the window gets the same warning, and `review_category.min_runs_with` above it gets
`... is below review_category.min_runs_with N: review_category_recurs rows can never be a finding`,
since a row's `k` cannot exceed its `n`.

Without `--policy` every record is read, each row's state is `no policy`, and the output ends with
`no --policy: counts only, no thresholds applied`. With or without a policy, an improvement entry
changes the rows as the table under Commands says.

## Output

```
garden: example  38 records (20 run, 18 task; 0 other projects)  factory.yml 3f2a9c01d4e7
key                  kind                    k/n   value  threshold  state
stage/verify         fail_rate               9/20  0.45   >= 0.40    finding
stage/review         fail_rate               3/17  0.18   >= 0.40    improvement #31 open
stage/finalize-spec  fail_rate               1/6   -      >= 0.40    not enough data (n < 8)
gate/spec-approval   never_rejects           0/10  -      15 asks    not enough data (n < 15)
...
review/correctness   review_category_recurs  6/17  0.35   >= 5 runs  finding; worst major
findings: 2   not enough data: 6   open improvements: 1
ids in records but not in factory.yml: stage/design (4)
```

A review row's state ends with `; worst <severity>`. The last line appears when records name a
stage, gate or role the config no longer has, with the number of records that name each.

`--json` prints `{"project", "records": {"run", "task", "other"}, "factory_sha256", "rows": [{"key",
"kind", "k", "n", "value", "threshold", "state"}], "open": [ID], "unknown_ids": {}}`, where `open`
lists the project's open entries. `value` is null
where the text shows `-`; `threshold` is the row's minimum for a gate or skip row,
`review_category.min_runs_with` for a review row, and null without a policy. A review row also has
`worst`, and its `state` has no `; worst` suffix.

## Policy

Schema: `schema/garden-policy.v1.schema.json`. Every key is required and the tool has no default
for any of them. `findings` and `review_category` are read by the table, `verify` by `propose`,
`mark kept|reverted` and `verify`.

`review_category` (`min_runs_with`, `min_runs`) is required from 0.4.4. A policy written for 0.4.3
lacks it, so every `garden` command given that policy exits 2 until it is added; a policy that has
it is refused by 0.4.3.

```yaml
version: 1
findings:
  window: 30                        # most recent eligible records a row reads
  min_runs: 8                       # below this a stage or role row prints "not enough data"
  stage_fail_rate: 0.40
  stage_stop_rate: 0.25
  stage_strike_rate: 0.20
  stage_wake_ups: 0.5               # mean per run that includes the stage
  role_fix_rounds: 1.0              # mean per run that includes the role
  gate_never_rejects_min_asks: 15
  skip_never_fires_min_runs: 15
review_category:
  min_runs_with: 5                  # a category in this many runs with a review stage is a finding
  min_runs: 10                      # below this many such runs a review row prints "not enough data"
verify:
  min_runs_floor: 10
  min_baseline_runs: 8
  baseline_max: 20
  margin: {rate: 0.10, mean: 0.25}
```

These are starter values, an example and not a recommendation; the tool ships none of them as a
default, and a policy without one of these keys exits 2. With them every row reads "not
enough data" until the eighth run record that includes a stage, and a gate asked in half the runs
needs about 30 runs before its `never_rejects` row can fire. A finding can be chance: at n = 20, a
stage that truly fails a quarter of the time crosses the 0.40 fail-rate threshold in about 10% of
logs. With `review_category` as above, a category fires once it comes up in 5 of the last 30 runs
with a review stage, and no review row can fire before the tenth such run.

## Improvements

An improvement entry is an `improvement` event in the ramp log; its `ID` is that event's `seq`.
`propose` and `mark` append under the log's lock and write nothing else: no `ramp-step.yml`, no
change to `factory.yml`, and the ramp's step and streaks read the same before and after. `verify`
takes no lock and writes nothing. `propose`, `mark kept`, `mark reverted` and `verify` need
`--policy` and exit 2 without one. An `ID` that is not an improvement, or that belongs to another
project than `--config`'s, exits 2.

### propose

Stores the edit text, the base `factory.yml` hash, and the hypothesis: `--metric` should move
`--direction` to `--target` within `--min-runs` runs after the edit. It prints the entry, the
baseline, the edit, and ends:

```
nothing was changed. To apply: make the edit above in factory.yml, then run
  factory garden mark 31 applied --by NAME
```

It exits 1, writing nothing, when the project and stage already have an open entry, when
`--min-runs` is under `verify.min_runs_floor`, or when the baseline already meets the target. It
exits 2 on an unknown stage, finding or metric id, a rate target outside 0..1, a mean target under
0, or an `--edit-file` that is empty or not a regular file of at most 16 KB. A baseline under
`verify.min_baseline_runs` prints a warning and is still accepted.

`--json` prints `{"id", "event", "baseline": {"k", "n", "value", "seq": [lo, hi]}, "warnings"}`:
`event` is the `improvement` event as appended, with its `seq` and `ts`; `baseline.seq` is `null`
when the window is empty.

### mark

| From | To |
|---|---|
| proposed | applied, withdrawn |
| applied | kept, reverted |

Any other move exits 1. `applied` exits 1 while `factory.yml` still has the base hash, and stores
the new hash; its `seq` is the entry's effective seq. `kept` and `reverted` store what `verify`
reads at that moment as `{verdict, baseline: {k, n}, after: {k, n}}`. An entry is open while it is
proposed or applied. Without a ramp log in the state directory every `mark` exits 2 and creates
nothing.

`--json` prints the `improvement-mark` event as appended: `{"seq", "ts", "kind", "target", "state",
"by"}`, plus `applied_sha256` on `applied`, `verdict` on `kept` and `reverted`, and `note` when given.

### verify

The two windows hold run records of the project only:

- **Baseline**: the last `verify.baseline_max` eligible records after the cut and before the applied
  mark. While the entry is not applied, it runs to the end of the log, as `propose` counts it: the
  baseline marking it applied now would give. The cut comes from the most recent earlier
  entry on the same project and stage, withdrawn ones skipped: its applied mark if it was kept,
  its reverted mark if it was reverted, else the start of the log.
- **After**: eligible records after the applied mark, up to a kept or reverted mark. A record that
  still carries the base hash ran the old `factory.yml`: it is left out and counted.

The guards are `run:fix_rounds`, `run:wake_ups` and `run:override_rate`, minus the hypothesis
metric, over the same two record sets. For all three, lower is better. A rate uses
`verify.margin.rate`, a mean `verify.margin.mean`; values and margins compare exactly, as
fractions.

The verdict is the first rule that matches:

| Verdict | When | Exit |
|---|---|---|
| `inconclusive` | not marked applied, the after window under `min_runs`, or the baseline under `verify.min_baseline_runs`; the reason names each | 0 |
| `regressed` | the metric moved against the direction by more than the margin (`down`: after − baseline; `up`: baseline − after) | 1 |
| `confirmed` | the after value meets the target (≤ for down, ≥ for up), is strictly better than the baseline, and no guard got worse by more than its margin | 0 |
| `not confirmed` | `target missed`; `target met; no better than the baseline`; or `target met; <guard> got worse` | 1 |

So at n = 10 a rate one run worse (0.30 → 0.40) equals the 0.10 margin and is not `regressed`;
two runs worse is.

Confounders are listed and never change the verdict:

- `model:` per role, the models in each window with counts, when the two windows differ or a record
  has none (`unknown`). The roles are those the records' stages resolve to and those they name a
  model for. A role that no record in either window names a model for prints
  `model unknown for role <r>` instead
- `factory.yml:` baseline records on a hash other than the base, or more than one hash after
- `stamp <name> differs`: a `--stamp-file` stamp whose hashes in the baseline differ from those
  after, or that records carry in one window only. Records without `stamps` in both windows list
  nothing; see `scorecard.md` for recording them
- `factory version:` more than one plugin version across the windows
- `ramp:` a step event between the first and last record
- `other entries:` another entry's applied or reverted mark between them

On an applied entry `verify` prints a proposal and never acts on it: `confirmed` prints the
`mark ID kept` line; `regressed` prints `proposal: revert the edit registered in #ID`, the edit,
and the `mark ID reverted` line; `not confirmed` prints `proposal: drop the rule. Revert the edit
registered in #ID, then run` and the `mark ID reverted` line. Output ends with `nothing was
changed.` A kept or reverted entry has nothing left to propose: `verify` prints `entry is <state>;
no proposal` in place of the proposal, and its exit code still follows the verdict, so one whose
windows read `regressed` or `not confirmed` exits 1 with no proposal. A proposed or withdrawn entry
was never applied and reads `inconclusive`.

```
improvement #8  example  stage verify  applied at seq 9  by tester
hypothesis: stage/verify:fail_rate down to <= 0.20, min_runs 4
baseline: seq 2..7  3/6  0.50
after:    seq 10..13  1/4  0.25
other metrics:
  run:fix_rounds     3/6  0.50  ->  1/4  0.25  ok
  run:wake_ups       0/6  0.00  ->  2/4  0.50  worse by 0.50 (margin 0.25)
  run:override_rate  0/6  0.00  ->  0/4  0.00  ok
confounders:
  model: implementer.first  baseline m-a x6 | after m-a x3, m-b x1
verdict: not confirmed (target missed)
proposal: drop the rule. Revert the edit registered in #8, then run
  factory garden mark 8 reverted --by NAME
nothing was changed.
```

`--json` prints `{"id", "state", "hypothesis", "baseline": {"k", "n", "value", "seq": [lo, hi]},
"after", "left_out", "guards": [{"metric", "baseline", "after", "worse_by", "margin", "state"}],
"confounders", "verdict", "reason", "proposal"}`.
