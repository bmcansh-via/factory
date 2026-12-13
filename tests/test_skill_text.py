"""SKILL.md cites real factory.yml keys and leaves numbers to the default file."""
import json
import re
import unittest

from tests.helpers import REPO


class SkillText(unittest.TestCase):
    def test_skill_cites_only_real_factory_yml_keys(self):
        schema = json.loads((REPO / "schema" / "factory.v2.schema.json").read_text())
        keys = set(schema["properties"])
        skill = (REPO / "skills" / "factory" / "SKILL.md").read_text()
        cited = set()
        for group in re.findall(r"\*\*[^*]+\*\* \[([^\]]+)\]", skill):
            cited |= {k.split(".")[0] for k in re.findall(r"`([a-z_.]+)`", group)}
        self.assertTrue(cited)
        self.assertEqual(cited - keys, set())

    def test_skill_prose_carries_no_number_the_default_file_owns(self):
        skill = (REPO / "skills" / "factory" / "SKILL.md").read_text()
        for phrase in ("three or more", "last 20 lines", "fails the same task twice", "Below three pieces"):
            self.assertNotIn(phrase, skill)

    def test_gate_wake_up_lines_and_the_pin_source(self):
        skill = (REPO / "skills" / "factory" / "SKILL.md").read_text()
        for line in (
            "`definition: unchecked (no pin)`",
            "`definition: same as <sha7>`",
            "`definition: changed since <sha7> (default branch is at <tip7>)`",
            "`definition: unchecked (<reason>)`",
        ):
            self.assertIn(line, skill)
        self.assertIn("the commit is the output of `git rev-parse FETCH_HEAD`", skill)
        self.assertIn("read the label back from the root and use the sha it holds for every later step", skill)
        self.assertIn("Start from the root's `definition` label", skill)

    def test_final_report_records_every_run_first(self):
        skill = (REPO / "skills" / "factory" / "SKILL.md").read_text()
        report = skill.split("## Final report", 1)[1].split("\n## ", 1)[0]
        record = report.index("`bin/factory scorecard record`")
        self.assertLess(record, report.index("One report, in this order"))
        for text in ("for every run it finishes", "`--status failed`", "`--status aborted`",
                     "the run's own id as `--task`", "the pinned `factory.yml` as `--config`", "`--stage-lines FILE`"):
            self.assertIn(text, report)
        self.assertIn("<stage> skipped: <reason>", skill.split("**Stage lines**", 1)[1].split("\n", 1)[0])
        template = (REPO / "skills" / "factory" / "references" / "stages-template.md").read_text()
        self.assertIn("including failed and aborted ones, before it sends\nthe final report", template)

    def test_the_orchestrator_records_review_finding_categories(self):
        skill = (REPO / "skills" / "factory" / "SKILL.md").read_text()
        report = skill.split("## Final report", 1)[1].split("\n## ", 1)[0]
        self.assertIn("`--review-finding PASS:CATEGORY:SEVERITY:COUNT`", report)
        self.assertIn("review pass", report)
        gate = skill.split("**Review gate**", 1)[1].split("\n", 1)[0]
        self.assertIn("`<category> <severity> <count>` lines", gate)
        ref = (REPO / "skills" / "factory" / "references" / "scorecard.md").read_text()
        self.assertIn("`review_findings`", ref)
        self.assertIn("`--review-finding PASS:CATEGORY:SEVERITY:COUNT`", ref)

    def test_stage_plugins_stay_generic_in_skill_and_point_to_reference(self):
        skill = (REPO / "skills" / "factory" / "SKILL.md").read_text()
        self.assertIn("**Stage plugins** [`stages.uses`]", skill)
        self.assertIn("references/plugins.md", skill)
        self.assertNotIn("speckit", skill.lower())
        self.assertNotIn("spec kit", skill.lower())
        self.assertTrue((REPO / "skills" / "factory" / "references" / "plugins.md").is_file())

    def test_skill_allows_any_main_session_provider(self):
        skill = (REPO / "skills" / "factory" / "SKILL.md").read_text()
        self.assertIn("Any main session provider", skill)
        self.assertIn("AGENTS.md", skill)
        self.assertIn(".agents/rules/factory.md", skill)

    def test_t3_sender_check_accepts_question_card_answers(self):
        skill = (REPO / "skills" / "factory" / "SKILL.md").read_text()
        gates = skill.split("**Human gates**", 1)[1].split("\n- **", 1)[0]
        for token in (
            "`t3_thread_read`",
            "`sourceThreadId`",
            "`type: user_message`",
            '`createdBy: "user"`',
            '`view: "activity"`',
            "`type: user_input_request`",
            '`status: "completed"`',
            "`null`",
            '`"agent"`',
        ):
            self.assertIn(token, gates)

    def test_t3_cross_project_worktree_dispatch(self):
        skill = (REPO / "skills" / "factory" / "SKILL.md").read_text()
        start = skill.split("## Start", 1)[1].split("\n## ", 1)[0]
        for token in (
            "`delegate_task`",
            '`isolation: "worktree"`',
            "`target.projectId`",
            "`git worktree`",
            "nested children",
        ):
            self.assertIn(token, start)


if __name__ == "__main__":
    unittest.main()

    def test_local_definition_is_pinned_by_hash(self):
        skill = (REPO / "skills" / "factory" / "SKILL.md").read_text()
        self.assertIn("~/.claude/factory/<project>.factory.yml", skill)
        extending = skill.split("## Extending", 1)[1]
        for text in ("**Local definition.**", "definition=local:<project>@<sha256 of that copy>",
                     "each `repos[].path` absolute", "`definition: changed since <sha7> (local file differs)`"):
            self.assertIn(text, extending)
