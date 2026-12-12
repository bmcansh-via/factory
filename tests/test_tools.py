"""Tests for `factory doctor` and `factory sync-tools`."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

from tests.helpers import run

SAMPLE_MANIFEST = {
    "version": 1,
    "project": "acme",
    "skills": {
        "canonical_dir": ".agents/skills",
        "compat_symlinks": [".claude/skills"],
    },
    "mcps": [
        {
            "id": "devbridge",
            "transport": "stdio",
            "command": "python3",
            "args": ["-V"],
            "required": False,
            "platforms": ["darwin"],
            "fallback": "use CLI",
        },
        {
            "id": "designhub",
            "transport": "http",
            "url": "https://mcp.example.invalid/design",
            "auth": "oauth",
            "required": False,
            "fallback": "use exported PNGs",
        },
    ],
}


class TestDoctorAndSyncTools(unittest.TestCase):
    def _setup_project(self, tmp: str, manifest: dict | None = None) -> tuple[Path, Path]:
        root = Path(tmp) / "repo"
        home = Path(tmp) / "home"
        (root / "factory").mkdir(parents=True)
        (root / ".agents/skills/demo").mkdir(parents=True)
        (root / ".agents/skills/demo/SKILL.md").write_text("---\nname: demo\n---\n")
        (root / ".claude").mkdir(parents=True)
        (root / ".claude/skills").symlink_to("../.agents/skills")
        home.mkdir()
        (root / "factory/mcps.json").write_text(json.dumps(manifest or SAMPLE_MANIFEST, indent=2))
        return root, home

    def test_doctor_exit_0_clean_and_exit_1_on_missing_required(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, home = self._setup_project(tmp)
            rc, out, err = run("doctor", "--root", str(root), "--home", str(home), "--platform", "darwin", "--json")
            self.assertEqual(rc, 0, err)
            data = json.loads(out)
            self.assertEqual(data["skills_count"], 1)
            self.assertEqual(data["compat_symlinks"][".claude/skills"], "ok")
            self.assertEqual(len(data["mcps"]), 2)

            # Missing required MCP -> exit 1 (FINDINGS)
            req_manifest = json.loads(json.dumps(SAMPLE_MANIFEST))
            req_manifest["mcps"][1]["required"] = True
            (root / "factory/mcps.json").write_text(json.dumps(req_manifest))
            rc1, _, err1 = run("doctor", "--root", str(root), "--home", str(home), "--platform", "darwin", "--json")
            self.assertEqual(rc1, 1, err1)

    def test_exit_2_on_hardcoded_secret_and_exit_3_on_unsupported_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, home = self._setup_project(tmp)
            bad = json.loads(json.dumps(SAMPLE_MANIFEST))
            bad["mcps"][1]["headers"] = {"Authorization": "figd_secret123"}
            (root / "factory/mcps.json").write_text(json.dumps(bad))
            rc2, _, _ = run("doctor", "--root", str(root), "--home", str(home))
            self.assertEqual(rc2, 2)

            v9 = json.loads(json.dumps(SAMPLE_MANIFEST))
            v9["version"] = 99
            (root / "factory/mcps.json").write_text(json.dumps(v9))
            rc3, _, _ = run("doctor", "--root", str(root), "--home", str(home))
            self.assertEqual(rc3, 3)

    def test_sync_dry_run_write_quoted_toml_and_platform_filter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, home = self._setup_project(tmp)
            (root / ".codex").mkdir()
            (root / ".codex/config.toml").write_text(
                '[mcp_servers."designhub"]\nurl = "https://mcp.example.invalid/design"\n'
            )

            # Dry-run leaves .mcp.json uncreated
            rc, _, err = run(
                "sync-tools", "--target", "claude,codex,cursor,t3",
                "--root", str(root), "--home", str(home), "--platform", "linux",
            )
            self.assertEqual(rc, 0, err)
            self.assertFalse((root / ".mcp.json").exists())

            # Write on linux: skips darwin-only devbridge, does not duplicate quoted designhub
            rc_w, _, err_w = run(
                "sync-tools", "--target", "claude,codex,cursor",
                "--root", str(root), "--home", str(home), "--platform", "linux", "--write",
            )
            self.assertEqual(rc_w, 0, err_w)
            claude_cfg = json.loads((root / ".mcp.json").read_text())
            self.assertIn("designhub", claude_cfg["mcpServers"])
            self.assertNotIn("devbridge", claude_cfg["mcpServers"])

            toml_txt = (root / ".codex/config.toml").read_text()
            self.assertEqual(toml_txt.count("designhub"), 1)  # header once; not duplicated
            self.assertNotIn("devbridge", toml_txt)

            # Invalid target -> exit 2
            rc_bad, _, _ = run("sync-tools", "--target", "nope", "--root", str(root), "--home", str(home))
            self.assertEqual(rc_bad, 2)

    def test_antigravity_sync_and_t3_config_links(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, home = self._setup_project(tmp)
            (root / ".agents/skills/factory").mkdir(parents=True)
            (root / ".agents/skills/factory/SKILL.md").write_text("---\nname: factory\n---\n")

            # Set up global ~/.gemini/config/{rules,skills.json} and an unlinked T3 Antigravity dir
            gemini_cfg = home / ".gemini/config"
            (gemini_cfg / "rules").mkdir(parents=True)
            (gemini_cfg / "skills.json").write_text('{"entries": []}\n')
            t3_cfg = home / ".t3/userdata/providers/antigravity/abc123/config"
            t3_cfg.mkdir(parents=True)

            # Doctor reports missing T3 Antigravity symlinks (exit 1) and detects factory skill
            rc_before, out_before, err_before = run(
                "doctor", "--root", str(root), "--home", str(home), "--platform", "darwin", "--json",
            )
            self.assertEqual(rc_before, 1, err_before)
            before = json.loads(out_before)
            self.assertTrue(before["factory_skill"])
            self.assertEqual(before["t3_antigravity_links"]["abc123/config/rules"], "missing")
            self.assertEqual(before["t3_antigravity_links"]["abc123/config/skills.json"], "missing")

            # Dry-run does not create symlinks or mcp_config.json
            rc_dry, _, err_dry = run(
                "sync-tools", "--target", "antigravity", "--scope", "user",
                "--root", str(root), "--home", str(home), "--platform", "darwin",
            )
            self.assertEqual(rc_dry, 0, err_dry)
            self.assertFalse((t3_cfg / "rules").exists())
            self.assertFalse((gemini_cfg / "mcp_config.json").exists())

            # Write merges MCPs into ~/.gemini/config/mcp_config.json and symlinks rules + skills.json
            rc_w, _, err_w = run(
                "sync-tools", "--target", "antigravity", "--scope", "user",
                "--root", str(root), "--home", str(home), "--platform", "darwin", "--write",
            )
            self.assertEqual(rc_w, 0, err_w)
            agy_mcp = json.loads((gemini_cfg / "mcp_config.json").read_text())
            self.assertIn("designhub", agy_mcp["mcpServers"])
            self.assertTrue((t3_cfg / "rules").is_symlink())
            self.assertTrue((t3_cfg / "skills.json").is_symlink())

            # Doctor is now clean (exit 0) and sees Antigravity MCP registration
            rc_after, out_after, err_after = run(
                "doctor", "--root", str(root), "--home", str(home), "--platform", "darwin", "--json",
            )
            self.assertEqual(rc_after, 0, err_after)
            after = json.loads(out_after)
            self.assertEqual(after["t3_antigravity_links"]["abc123/config/rules"], "ok")
            self.assertEqual(after["t3_antigravity_links"]["abc123/config/skills.json"], "ok")
            designhub = next(m for m in after["mcps"] if m["id"] == "designhub")
            self.assertTrue(designhub["antigravity"])


if __name__ == "__main__":
    unittest.main()
