from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from residual.core import ContractError
from residual.maintenance import (
    Installation, _remote_target, _repo_from_path, _run,
    doctor_report, format_update, perform_update, update_status,
)
from residual.version import current_version


class MaintenanceTests(unittest.TestCase):
    def test_runtime_version_comes_from_package_metadata(self):
        from importlib.metadata import version
        self.assertEqual(current_version(), version("residual-agent-harness"))

    def test_doctor_reports_state_without_mutating_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            data = repo / "station-state"
            data.mkdir()
            install = Installation("editable", str(repo / "residual"), str(repo), True)
            facts = {
                "source_head": "1" * 40,
                "source_branch": "main",
                "working_tree_clean": True,
                "origin": "origin-url",
            }
            with patch("residual.maintenance.inspect_installation", return_value=install), \
                 patch("residual.maintenance._git_facts", return_value=facts), \
                 patch("residual.maintenance.shutil.which", return_value="/usr/bin/git"), \
                 patch.dict("os.environ", {"RESIDUAL_DATA": str(data)}, clear=False):
                report = doctor_report()
            self.assertEqual(report["update_readiness"], "READY")
            self.assertEqual(report["data_directory"], str(data))
            self.assertTrue(data.exists())

    def test_dirty_source_checkout_refuses_without_running_update_commands(self):
        install = Installation("editable", "/repo/residual", "/repo", True)
        facts = {
            "source_head": "1" * 40,
            "source_branch": "main",
            "working_tree_clean": False,
            "origin": "origin",
        }
        with patch("residual.maintenance.inspect_installation", return_value=install), \
             patch("residual.maintenance._git_facts", return_value=facts), \
             patch("residual.maintenance._run") as run:
            with self.assertRaisesRegex(ContractError, "not clean"):
                perform_update()
        run.assert_not_called()

    def test_source_update_is_fast_forward_only_and_never_resets_or_stashes(self):
        install = Installation("editable", "/repo/residual", "/repo", True)
        before = "1" * 40
        target = "2" * 40
        facts = {
            "source_head": before,
            "source_branch": "main",
            "working_tree_clean": True,
            "origin": "origin",
        }
        calls = []

        def record(argv, **kwargs):
            calls.append(argv)
            class Result:
                stdout = ""
                stderr = ""
            return Result()

        with patch("residual.maintenance.inspect_installation", return_value=install), \
             patch("residual.maintenance._git_facts", return_value=facts), \
             patch("residual.maintenance._remote_target", return_value=target), \
             patch("residual.maintenance._git", return_value=target), \
             patch("residual.maintenance._run", side_effect=record):
            result = perform_update()

        flat = " ".join(" ".join(call) for call in calls)
        self.assertTrue(result["updated"])
        self.assertIn(f"merge --ff-only {target}", flat)
        self.assertIn(f"fetch --quiet origin {target}", flat)
        self.assertNotIn("FETCH_HEAD", flat)
        self.assertNotIn("reset", flat)
        self.assertNotIn("stash", flat)

    def test_package_update_check_uses_installed_vcs_commit_identity(self):
        install = Installation("package", "/site/residual", None, False, "1" * 40)
        with patch("residual.maintenance.inspect_installation", return_value=install), \
             patch("residual.maintenance._remote_target", return_value="2" * 40):
            result = update_status()
        self.assertEqual(result["current_revision"], "1" * 40)
        self.assertTrue(result["update_available"])

    def test_package_update_force_reinstalls_exact_repository_target(self):
        install = Installation("package", "/site/residual", None, False, "1" * 40)
        calls = []
        target = "2" * 40

        def record(argv, **kwargs):
            calls.append(argv)
            class Result:
                stdout = ('{"version":"0.5.0","commit":"' + target + '"}\n') if "-c" in argv else ""
                stderr = ""
            return Result()

        with patch("residual.maintenance.inspect_installation", return_value=install), \
             patch("residual.maintenance._remote_target", return_value=target) as resolve, \
             patch("residual.maintenance._run", side_effect=record):
            result = perform_update()

        pip_call = next(call for call in calls if "pip" in call)
        self.assertIn("--force-reinstall", pip_call)
        self.assertNotIn("--no-deps", pip_call)
        self.assertIn(f"git+https://github.com/ninja-ops-guy/residual-agent-harness.git@{target}", pip_call)
        self.assertNotIn("@main", pip_call)
        resolve.assert_called_once()
        self.assertEqual(result["to_revision"], target)
        self.assertTrue(result["updated"])
        self.assertIn("installed commit verified", format_update(result))

    def test_update_check_resolves_remote_without_source_mutation(self):
        install = Installation("source-checkout", "/repo/residual", "/repo", False)
        facts = {
            "source_head": "1" * 40,
            "source_branch": "main",
            "working_tree_clean": True,
            "origin": "origin",
        }
        with patch("residual.maintenance.inspect_installation", return_value=install), \
             patch("residual.maintenance._git_facts", return_value=facts), \
             patch("residual.maintenance._remote_target", return_value="2" * 40):
            result = update_status()
        self.assertTrue(result["update_available"])
        self.assertEqual(result["target"], "main")

    def test_package_update_rejects_post_install_commit_mismatch(self):
        install = Installation("package", "/site/residual", None, False, "1" * 40)
        target = "2" * 40

        def record(argv, **kwargs):
            class Result:
                stdout = ('{"version":"0.5.0","commit":"' + "3" * 40 + '"}\n') if "-c" in argv else ""
                stderr = ""
            return Result()

        with patch("residual.maintenance.inspect_installation", return_value=install), \
             patch("residual.maintenance._remote_target", return_value=target), \
             patch("residual.maintenance._run", side_effect=record):
            with self.assertRaisesRegex(ContractError, "does not match"):
                perform_update()

    def test_remote_target_uses_peeled_commit_and_rejects_ambiguity(self):
        tag_object = "1" * 40
        commit = "2" * 40
        result = type("Result", (), {
            "stdout": f"{tag_object}\trefs/tags/v0.5.0\n{commit}\trefs/tags/v0.5.0^{{}}\n"
        })()
        with patch("residual.maintenance.shutil.which", return_value="/usr/bin/git"), \
             patch("residual.maintenance._run", return_value=result):
            self.assertEqual(_remote_target("origin", "refs/tags/v0.5.0"), commit)
        duplicate = type("Result", (), {
            "stdout": f"{commit}\trefs/heads/main\n{tag_object}\trefs/heads/main\n"
        })()
        with patch("residual.maintenance.shutil.which", return_value="/usr/bin/git"), \
             patch("residual.maintenance._run", return_value=duplicate):
            with self.assertRaisesRegex(ContractError, "ambiguous"):
                _remote_target("origin", "refs/heads/main")

    def test_remote_target_rejects_non_commit_identity(self):
        result = type("Result", (), {"stdout": "main-is-not-a-commit\trefs/heads/main\n"})()
        with patch("residual.maintenance.shutil.which", return_value="/usr/bin/git"), \
             patch("residual.maintenance._run", return_value=result):
            with self.assertRaisesRegex(ContractError, "resolved commit"):
                _remote_target("origin", "refs/heads/main")

    def test_maintenance_commands_are_bounded_and_sanitize_failures(self):
        with patch("residual.maintenance.subprocess.run", side_effect=subprocess.TimeoutExpired("git", 120)) as run:
            with self.assertRaisesRegex(ContractError, "timed out"):
                _run(["git", "status"])
        self.assertEqual(run.call_args.kwargs["timeout"], 120)
        secret = "https://user:secret@example.invalid/repo.git"
        failure = subprocess.CalledProcessError(2, ["git"], stderr=secret)
        with patch("residual.maintenance.subprocess.run", side_effect=failure):
            with self.assertRaises(ContractError) as caught:
                _run(["git", "fetch", secret])
        self.assertNotIn(secret, str(caught.exception))
        self.assertNotIn("secret", str(caught.exception))

    def test_doctor_blocks_unknown_source_and_package_identity(self):
        install = Installation("editable", "/repo/residual", "/repo", True)
        facts = {"source_head": None, "source_branch": None, "working_tree_clean": None, "origin": None}
        with patch("residual.maintenance.inspect_installation", return_value=install), \
             patch("residual.maintenance._git_facts", return_value=facts), \
             patch("residual.maintenance.shutil.which", return_value="/usr/bin/git"):
            report = doctor_report()
        self.assertEqual(report["update_readiness"], "BLOCKED")
        self.assertEqual(set(report["update_blockers"]), {
            "source_head_unknown", "source_worktree_unknown",
            "source_branch_unknown", "source_origin_unknown",
        })
        package = Installation("package", "/site/residual", None, False)
        with patch("residual.maintenance.inspect_installation", return_value=package), \
             patch("residual.maintenance.shutil.which", return_value="/usr/bin/git"):
            report = doctor_report()
        self.assertEqual(report["update_readiness"], "BLOCKED")
        self.assertIn("installed_commit_unknown", report["update_blockers"])

    def test_repo_discovery_rejects_unrelated_project_ancestor(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nested = root / "packages" / "residual"
            nested.mkdir(parents=True)
            (root / ".git").mkdir()
            (root / "pyproject.toml").write_text('[project]\nname="unrelated-project"\n')
            self.assertIsNone(_repo_from_path(nested))
            (root / "pyproject.toml").write_text('[project]\nname="residual-agent-harness"\n')
            (root / "residual").mkdir()
            (root / "residual" / "__init__.py").write_text("")
            self.assertEqual(_repo_from_path(nested), root)


if __name__ == "__main__":
    unittest.main()
