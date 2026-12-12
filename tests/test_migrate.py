"""factory migrate: version 1 to version 2, comments and layout kept."""
import contextlib
import importlib.util
import io
import shutil
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path

import yaml

from tests.helpers import DEFAULT, FACTORY, FIXTURES, V1_DEFAULT, default_minus_hand_edits, run

SHAPES_V1 = FIXTURES / "v1" / "gates-shapes.yml"
SHAPES_V2 = FIXTURES / "v2" / "gates-shapes.yml"


def load_factory():
    loader = SourceFileLoader("factory_cli", str(FACTORY))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("factory_cli", loader))
    loader.exec_module(module)
    return module


class Tmp(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.dir = Path(self._dir.name)

    def copy(self, src: Path, text: str | None = None) -> Path:
        path = self.dir / "factory.yml"
        if text is None:
            shutil.copy(src, path)
        else:
            path.write_text(text)
        return path


class Converts(Tmp):
    def test_the_shipped_default_is_the_v1_default_migrated_plus_on_fail(self):
        code, out, _ = run("migrate", V1_DEFAULT)
        self.assertEqual(code, 0)
        hand = default_minus_hand_edits()
        self.assertEqual(out, hand)

    def test_each_gate_shape(self):
        code, out, err = run("migrate", SHAPES_V1)
        self.assertEqual(code, 0, err)
        self.assertEqual(out, SHAPES_V2.read_text())
        self.assertEqual(run("validate", SHAPES_V2, "--strict")[0], 0)

    def test_the_column_0_comment_stays_above_the_next_key(self):
        self.assertIn("\n\n# Checks a review must pass.\nchecks:\n", SHAPES_V2.read_text())

    def test_write_replaces_the_file_and_then_check_passes(self):
        path = self.copy(V1_DEFAULT)
        code, out, _ = run("migrate", path, "--write")
        self.assertEqual(code, 0)
        self.assertIn("version 1 to 2 (+5 −14 lines)", out)
        self.assertEqual(run("validate", path, "--strict")[0], 0)
        self.assertEqual(run("migrate", path, "--check")[0], 0)

    def test_an_empty_gates_list_converts(self):
        text = V1_DEFAULT.read_text()
        start = text.index("gates:\n")
        end = text.index("# The review gate")
        for empty in ("gates: []\n", "gates: [\n]\n"):
            with self.subTest(empty=empty):
                path = self.copy(None, text[:start] + empty + "\n" + text[end:])
                code, out, err = run("migrate", path, "--write")
                self.assertEqual(code, 0, err)
                data = yaml.safe_load(path.read_text())
                self.assertNotIn("gates", data)
                self.assertFalse(any("gates" in s for s in data["stages"]))
                self.assertIn("\n\n# The review gate", path.read_text())

    def test_gates_as_the_last_key_keeps_the_final_newline(self):
        text = V1_DEFAULT.read_text()
        start, end = text.index("\ngates:\n"), text.index("# The review gate")
        last = text[:start] + "\n" + text[end:].rstrip("\n") + text[start:end].rstrip("\n") + "\n"
        code, out, err = run("migrate", self.copy(None, last))
        self.assertEqual(code, 0, err)
        self.assertTrue(out.endswith("\n") and not out.endswith("\n\n"), repr(out[-40:]))


class ExitCodes(Tmp):
    def test_0_input_already_v2(self):
        code, out, err = run("migrate", DEFAULT)
        self.assertEqual(code, 0)
        self.assertEqual(out, DEFAULT.read_text())
        self.assertIn("already version 2, nothing to do", err)
        self.assertEqual(run("migrate", DEFAULT, "--check")[0], 0)

    def test_1_check_on_a_v1_input(self):
        path = self.copy(V1_DEFAULT)
        code, out, err = run("migrate", path, "--check")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("(+5 −14 lines)", err)
        self.assertEqual(path.read_text(), V1_DEFAULT.read_text())

    def test_1_input_with_errors(self):
        code, _, err = run("migrate", FIXTURES / "bad-semantic.yml")
        self.assertEqual(code, 1)
        self.assertIn("does not validate; fix it before migrating", err)

    def test_1_flow_mapping_gate(self):
        path = self.copy(FIXTURES / "multi.yml")
        code, _, err = run("migrate", path, "--write")
        self.assertEqual(code, 1)
        self.assertIn("gate 'spec-approval' is a flow mapping", err)
        self.assertEqual(path.read_text(), (FIXTURES / "multi.yml").read_text())

    def test_1_flow_sequence_of_gates(self):
        text = V1_DEFAULT.read_text()
        start, end = text.index("gates:\n"), text.index("# The review gate")
        flow = "gates: [{id: spec-approval, stage: spec, at: after, approver: human, text: approved}]\n\n"
        code, _, err = run("migrate", self.copy(None, text[:start] + flow + text[end:]))
        self.assertEqual(code, 1)
        self.assertIn("gates is a flow sequence", err)

    def test_1_v2_input_with_top_level_gates(self):
        text = V1_DEFAULT.read_text().replace("version: 1", "version: 2", 1)
        path = self.copy(None, text)
        for args in ((), ("--check",), ("--write",)):
            with self.subTest(args=args):
                code, out, err = run("migrate", path, *args)
                self.assertEqual(code, 1)
                self.assertEqual(out, "")
                self.assertIn("[gates-moved]", err)
                self.assertIn("already version 2 and does not validate; to move top-level gates, set version: 1", err)
                self.assertEqual(path.read_text(), text)

    def test_1_gate_layouts_the_editor_does_not_handle(self):
        gate = "  - id: spec-approval\n    stage: spec\n    at: after\n    approver: human\n"
        cases = {
            "takes 'stage' from a merge key": "  - id: spec-approval\n    <<: {stage: spec}\n    at: after\n    approver: human\n",
            "has its dash on a line of its own": "  -\n    id: spec-approval\n    stage: spec\n    at: after\n    approver: human\n",
            "starts with the two keys migrate drops": "  - stage: spec\n    approver: human\n    id: spec-approval\n    at: after\n",
        }
        text = V1_DEFAULT.read_text()
        self.assertIn(gate, text)
        for message, layout in cases.items():
            with self.subTest(message=message):
                changed = text.replace(gate, layout, 1)
                path = self.copy(None, changed)
                self.assertEqual(run("validate", path)[0], 0)
                code, _, err = run("migrate", path, "--write")
                self.assertEqual(code, 1)
                self.assertIn(f"gate 'spec-approval' {message}", err)
                self.assertNotIn("Traceback", err)
                self.assertEqual(path.read_text(), changed)

    def test_1_output_that_does_not_validate(self):
        factory = load_factory()
        from factory import migrate as migrate_mod
        orig = migrate_mod.migrate_text
        migrate_mod.migrate_text = lambda text, data: text.replace("version: 1", "version: 2")
        try:
            path = self.copy(V1_DEFAULT)
            err = io.StringIO()
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                code = factory.main(["migrate", str(path), "--write"])
        finally:
            migrate_mod.migrate_text = orig
        self.assertEqual(code, 1)
        self.assertIn("[gates-moved]", err.getvalue())
        self.assertIn("does not validate as version 2; file left unchanged", err.getvalue())
        self.assertEqual(path.read_text(), V1_DEFAULT.read_text())

    def test_1_output_that_does_not_parse(self):
        factory = load_factory()
        from factory import migrate as migrate_mod
        orig = migrate_mod.migrate_text
        migrate_mod.migrate_text = lambda text, data: text + "]\n"
        try:
            path = self.copy(V1_DEFAULT)
            err = io.StringIO()
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                code = factory.main(["migrate", str(path), "--write"])
        finally:
            migrate_mod.migrate_text = orig
        self.assertEqual(code, 1)
        self.assertIn("the migrated text does not parse; file left unchanged", err.getvalue())
        self.assertEqual(path.read_text(), V1_DEFAULT.read_text())

    def test_1_output_that_changes_content(self):
        factory = load_factory()
        from factory import migrate as migrate_mod
        real = migrate_mod.migrate_text
        migrate_mod.migrate_text = lambda text, data: real(text, data).replace("implementation starts", "work starts")
        try:
            path = self.copy(V1_DEFAULT)
            err = io.StringIO()
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                code = factory.main(["migrate", str(path), "--write"])
        finally:
            migrate_mod.migrate_text = real
        self.assertEqual(code, 1)
        self.assertIn("does not hold the same content", err.getvalue())

    def test_2_unparseable_yaml(self):
        self.assertEqual(run("migrate", FIXTURES / "bad-yaml.yml")[0], 2)

    def test_2_usage(self):
        self.assertEqual(run("migrate", V1_DEFAULT, "--write", "--check")[0], 2)
        self.assertEqual(run("migrate", self.dir / "missing.yml")[0], 2)

    def test_3_unsupported_version(self):
        code, _, err = run("migrate", FIXTURES / "bad-version.yml")
        self.assertEqual(code, 3)
        self.assertIn("unsupported version 3", err)


if __name__ == "__main__":
    unittest.main()
