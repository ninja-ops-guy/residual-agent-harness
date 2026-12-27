from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from residual.core import ContractError
from residual.maintenance import (
    Installation, _remote_target, _repo_from_path, _run,
    doctor_report, format_update, inspect_installation, perform_update, update_status,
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

    def test_unresolved_source_installation_refuses_update_without_pip(self):
        for method in ("editable", "source-checkout"):
            with self.subTest(method=method):
                install = Installation(method, "/site/residual", None, method == "editable")
                with patch("residual.maintenance.inspect_installation", return_value=install), \
                     patch("residual.maintenance._remote_target") as resolve, \
                     patch("residual.maintenance._run") as run:
                    with self.assertRaisesRegex(ContractError, "source repository.*resolved"):
                        perform_update()
                resolve.assert_not_called()
                run.assert_not_called()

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

    def test_remote_target_uses_verified_peeled_commit(self):
        tag_object = "1" * 40
        commit = "2" * 40
        ref = "refs/tags/v0.5.0"
        responses = iter([
            type("Result", (), {
                "stdout": f"{tag_object}\t{ref}\n{commit}\t{ref}^{{}}\n"
            })(),
            type("Result", (), {"stdout": ""})(),
            type("Result", (), {"stdout": ""})(),
            type("Result", (), {"stdout": "commit\n"})(),
        ])
        with patch("residual.maintenance.shutil.which", return_value="/usr/bin/git"), \
             patch("residual.maintenance._run", side_effect=lambda *args, **kwargs: next(responses)) as run:
            self.assertEqual(_remote_target("origin", ref), commit)
        self.assertEqual(
            run.call_args_list[0].args[0],
            ["git", "ls-remote", "--exit-code", "origin", ref, ref + "^{}"],
        )
        self.assertEqual(
            run.call_args_list[1].args[0][:-1],
            ["git", "init", "--quiet", "--object-format=sha1"],
        )
        self.assertIn(commit, run.call_args_list[-2].args[0])
        self.assertEqual(run.call_args_list[-1].args[0][-2:], ["-t", commit])

    @unittest.skipUnless(shutil.which("git"), "git is required")
    def test_remote_target_isolates_disposable_repo_from_git_environment(self):
        def git(repo, *args):
            return subprocess.run(
                ["git", "-C", str(repo), *args],
                check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            ).stdout.strip()

        def commit_fixture(repo, name):
            subprocess.run(
                ["git", "init", "--quiet", "--object-format=sha1", "--initial-branch=main", str(repo)],
                check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            git(repo, "config", "user.name", "RESIDUAL Test")
            git(repo, "config", "user.email", "residual@example.invalid")
            (repo / name).write_text(name)
            git(repo, "add", name)
            git(repo, "commit", "--quiet", "-m", "fixture")
            return git(repo, "rev-parse", "HEAD")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "remote"
            external = root / "external"
            target = commit_fixture(remote, "target.txt")
            external_head = commit_fixture(external, "sentinel.txt")
            external_git = external / ".git"
            before = {
                str(path.relative_to(external_git)): path.read_bytes()
                for path in external_git.rglob("*") if path.is_file()
            }
            before_refs = git(external, "show-ref")
            environment = os.environ.copy()
            environment.update({
                "GIT_DIR": str(external_git),
                "GIT_WORK_TREE": str(external),
                "GIT_COMMON_DIR": str(external_git),
                "GIT_INDEX_FILE": str(external_git / "index"),
                "GIT_OBJECT_DIRECTORY": str(external_git / "objects"),
                "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(external_git / "objects"),
                "GIT_CONFIG_GLOBAL": str(external_git / "config"),
                "GIT_CONFIG_SYSTEM": str(external_git / "config"),
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "core.worktree",
                "GIT_CONFIG_VALUE_0": str(external),
                "GIT_DEFAULT_HASH": "sha256",
            })

            with patch.dict("os.environ", environment, clear=True):
                resolved = _remote_target(str(remote), "refs/heads/main")

            self.assertEqual(resolved, target)
            self.assertEqual(git(remote, "cat-file", "-t", resolved), "commit")
            self.assertEqual(git(external, "rev-parse", "HEAD"), external_head)
            self.assertEqual(git(external, "show-ref"), before_refs)
            self.assertFalse((external_git / "FETCH_HEAD").exists())
            after = {
                str(path.relative_to(external_git)): path.read_bytes()
                for path in external_git.rglob("*") if path.is_file()
            }
            self.assertEqual(after, before)

    def test_remote_target_rejects_contradictory_response_shapes(self):
        commit = "2" * 40
        cases = {
            "duplicate branch": (
                "refs/heads/main",
                f"{commit}\trefs/heads/main\n{'1' * 40}\trefs/heads/main\n",
            ),
            "branch with peeled row": (
                "refs/heads/main",
                f"{commit}\trefs/heads/main\n{commit}\trefs/heads/main^{{}}\n",
            ),
            "peeled-only branch": (
                "refs/heads/main",
                f"{commit}\trefs/heads/main^{{}}\n",
            ),
            "peeled-only tag": (
                "refs/tags/v0.5.0",
                f"{commit}\trefs/tags/v0.5.0^{{}}\n",
            ),
        }
        for name, (ref, stdout) in cases.items():
            with self.subTest(name=name):
                result = type("Result", (), {"stdout": stdout})()
                with patch("residual.maintenance.shutil.which", return_value="/usr/bin/git"), \
                     patch("residual.maintenance._run", return_value=result) as run:
                    with self.assertRaisesRegex(ContractError, "ambiguous"):
                        _remote_target("origin", ref)
                run.assert_called_once()

    def test_remote_target_rejects_non_commit_identity(self):
        result = type("Result", (), {"stdout": "main-is-not-a-commit\trefs/heads/main\n"})()
        with patch("residual.maintenance.shutil.which", return_value="/usr/bin/git"), \
             patch("residual.maintenance._run", return_value=result) as run:
            with self.assertRaisesRegex(ContractError, "resolved commit"):
                _remote_target("origin", "refs/heads/main")
        run.assert_called_once()

    def test_remote_target_rejects_tag_to_tree_or_blob(self):
        tag_object = "1" * 40
        target = "2" * 40
        for object_type in ("tree", "blob"):
            for annotated in (False, True):
                with self.subTest(object_type=object_type, annotated=annotated):
                    ref = "refs/tags/v0.5.0"
                    stdout = f"{target}\t{ref}\n"
                    if annotated:
                        stdout = f"{tag_object}\t{ref}\n{target}\t{ref}^{{}}\n"
                    responses = iter([
                        type("Result", (), {"stdout": stdout})(),
                        type("Result", (), {"stdout": ""})(),
                        type("Result", (), {"stdout": ""})(),
                        type("Result", (), {"stdout": f"{object_type}\n"})(),
                    ])
                    with patch("residual.maintenance.shutil.which", return_value="/usr/bin/git"), \
                         patch("residual.maintenance._run", side_effect=lambda *args, **kwargs: next(responses)):
                        with self.assertRaisesRegex(ContractError, "resolved commit"):
                            _remote_target("origin", ref)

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

    def test_inspect_installation_handles_malformed_direct_url_metadata(self):
        cases = {
            "absent": None,
            "missing keys": "{}",
            "malformed JSON": "{",
            "non-object JSON": "[]",
            "wrong nested JSON types": '{"dir_info":"yes","url":42,"vcs_info":[]}',
            "wrong editable type": '{"dir_info":{"editable":"true"}}',
        }
        for name, raw in cases.items():
            with self.subTest(name=name):
                distribution = type("Distribution", (), {
                    "read_text": lambda self, path: raw,
                })()
                with patch("residual.maintenance.metadata.distribution", return_value=distribution), \
                     patch("residual.maintenance._repo_from_path", return_value=None):
                    install = inspect_installation()
                self.assertEqual(install.method, "package")
                self.assertFalse(install.editable)
                self.assertIsNone(install.repo_path)
                self.assertIsNone(install.vcs_commit)

    def test_inspect_installation_handles_invalid_utf8_direct_url_metadata(self):
        def invalid_utf8(self, path):
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

        distribution = type("Distribution", (), {"read_text": invalid_utf8})()
        with patch("residual.maintenance.metadata.distribution", return_value=distribution), \
             patch("residual.maintenance._repo_from_path", return_value=None):
            install = inspect_installation()
        self.assertEqual(install.method, "package")
        self.assertFalse(install.editable)
        self.assertIsNone(install.repo_path)
        self.assertIsNone(install.vcs_commit)

    def test_repo_discovery_rejects_unrelated_or_malformed_project_ancestor(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nested = root / "packages" / "residual"
            nested.mkdir(parents=True)
            (root / ".git").mkdir()
            (root / "residual").mkdir()
            (root / "residual" / "__init__.py").write_text("")
            (root / "pyproject.toml").write_text('[project]\nname="unrelated-project"\n')
            self.assertIsNone(_repo_from_path(nested))
            (root / "pyproject.toml").write_text('project="unrelated-project"\n')
            self.assertIsNone(_repo_from_path(nested))
            (root / "pyproject.toml").write_bytes(b'[project]\nname="\xff"\n')
            self.assertIsNone(_repo_from_path(nested))
            (root / "pyproject.toml").write_text('[project]\nname="residual-agent-harness"\n')
            self.assertEqual(_repo_from_path(nested), root)


if __name__ == "__main__":
    unittest.main()
