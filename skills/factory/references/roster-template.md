# Roster (per device)

Put this in `~/.config/factory/roster.md` (falling back to `~/.claude/roster.md`) or the project's
`AGENTS.md` / `CLAUDE.md`. Models and quotas differ per device, so `factory` ships only the shape.

| Work | Model | Effort |
|---|---|---|
| Orchestrator seat | <model> | medium |
| Spec, design, first implementation of a novel feature | <model> | high |
| Mechanical change, search, status check | <model> | medium |
| Review | <model from a different family than the implementer> | medium |
| Stuck task after two strikes | <next tier up> | high |

When a device has subscriptions with more than one model family, the builder and the reviewer
come from different families. Give each row a fallback for when its family's usage window is
nearly spent, and write down how to read that window.
