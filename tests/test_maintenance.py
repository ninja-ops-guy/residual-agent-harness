from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from residual.core import ContractError
from residual.maintenance import (
    Installation, _git_facts, _isolated_git_env, _remote_target, _repo_from_path,
    _resolve_source_remote, _run, doctor_report, format_update, inspect_installation,
    perform_update, update_status,
)
from residual.version import current_version


def _fixture_git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ).stdout.strip()


def _fixture_init(repo):
    subprocess.run(
        ["git", "init", "--quiet", "--object-format=sha1", "--initial-branch=main", str(repo)],
        check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    _fixture_git(repo, "config", "user.name", "RESIDUAL Test")
    _fixture_git(repo, "config", "user.email", "residual@example.invalid")


def _fixture_commit(repo, name, content):
    (repo / name).write_text(content)
    _fixture_git(repo, "add", name)
    _fixture_git(repo, "commit", "--quiet", "-m", content)
    return _fixture_git(repo, "rev-parse", "HEAD")


def _fixture_git_snapshot(repo):
    git_dir = repo / ".git"
    return {
        str(path.relative_to(git_dir)): path.read_bytes()
        for path in git_dir.rglob("*") if path.is_file()
    }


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
             patch("residual.maintenance._assert_no_source_url_rewrites"), \
             patch("residual.maintenance._remote_target", return_value=target), \
             patch("residual.maintenance._git", return_value=target), \
             patch("residual.maintenance._run", side_effect=record):
            result = perform_update()

        flat = " ".join(" ".join(call) for call in calls)
        resolved_origin = str((Path(install.repo_path) / facts["origin"]).resolve())
        self.assertTrue(result["updated"])
        self.assertIn(f"merge --ff-only {target}", flat)
        self.assertIn(f"fetch --quiet {resolved_origin} {target}", flat)
        self.assertNotIn("FETCH_HEAD", flat)
        self.assertNotIn("reset", flat)
        self.assertNotIn("stash", flat)

    @unittest.skipUnless(shutil.which("git"), "git is required")
    def test_source_update_isolates_facts_and_mutation_from_git_environment(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "remote"
            source = root / "source"
            external = root / "external"
            _fixture_init(remote)
            _fixture_init(external)
            before = _fixture_commit(remote, "tracked.txt", "old")
            subprocess.run(
                ["git", "clone", "--quiet", str(remote), str(source)],
                check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            target = _fixture_commit(remote, "tracked.txt", "new")
            external_head = _fixture_commit(external, "sentinel.txt", "external")
            _fixture_git(external, "remote", "add", "origin", str(remote))
            external_refs = _fixture_git(external, "show-ref")
            external_before = _fixture_git_snapshot(external)
            external_git = external / ".git"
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
            install = Installation("source-checkout", str(source / "residual"), str(source), False)

            with patch.dict("os.environ", environment, clear=True), \
                 patch("residual.maintenance.inspect_installation", return_value=install):
                facts = _git_facts(source)
                result = perform_update()

            self.assertEqual(facts, {
                "source_head": before,
                "source_branch": "main",
                "working_tree_clean": True,
                "origin": str(remote),
            })
            self.assertTrue(result["updated"])
            self.assertEqual(result["from_revision"], before)
            self.assertEqual(result["to_revision"], target)
            self.assertEqual(_fixture_git(source, "rev-parse", "HEAD"), target)
            self.assertEqual((source / "tracked.txt").read_text(), "new")
            self.assertEqual(_fixture_git(external, "rev-parse", "HEAD"), external_head)
            self.assertEqual(_fixture_git(external, "show-ref"), external_refs)
            self.assertFalse((external_git / "FETCH_HEAD").exists())
            self.assertEqual(_fixture_git_snapshot(external), external_before)

    def test_source_remote_resolution_preserves_urls_absolute_and_scp_syntax(self):
        source = Path("/fixture/source")
        preserved = (
            "/already/absolute",
            "file:///srv/git/remote.git",
            "ssh://git@example.invalid/remote.git",
            "https://example.invalid/remote.git",
            "http://example.invalid/remote.git",
            "git@example.invalid:org/remote.git",
            "example.invalid:remote.git",
            "C:/srv/git/remote.git",
            r"C:\srv\git\remote.git",
            r"\\server\share\remote.git",
        )
        for remote in preserved:
            with self.subTest(remote=remote):
                self.assertEqual(_resolve_source_remote(source, remote), remote)
        for remote in ("C:", "C:relative", "c:relative\\remote.git", "Z:..\\remote"):
            with self.subTest(remote=remote):
                with self.assertRaisesRegex(ContractError, "drive-relative.*unsupported"):
                    _resolve_source_remote(source, remote)
        for remote in ("../remote", "./remote", "remote"):
            with self.subTest(remote=remote):
                self.assertEqual(
                    _resolve_source_remote(source, remote),
                    str((source / remote).resolve()),
                )
                self.assertTrue(Path(_resolve_source_remote(source, remote)).is_absolute())

    @unittest.skipUnless(shutil.which("git"), "git is required")
    def test_source_update_resolves_relative_origin_without_tmp_decoy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "remote"
            source = root / "source"
            controlled_tmp = root / "controlled-tmp"
            controlled_tmp.mkdir()
            _fixture_init(remote)
            before = _fixture_commit(remote, "tracked.txt", "old")
            subprocess.run(
                ["git", "clone", "--quiet", str(remote), str(source)],
                check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            _fixture_git(source, "remote", "set-url", "origin", "../remote")
            target = _fixture_commit(remote, "tracked.txt", "official")
            install = Installation("source-checkout", str(source / "residual"), str(source), False)

            with patch.dict("os.environ", {"TMPDIR": str(controlled_tmp)}, clear=False), \
                 patch("residual.maintenance.tempfile.tempdir", None), \
                 patch("residual.maintenance.inspect_installation", return_value=install):
                status = update_status()
                result = perform_update()

            self.assertEqual(status["current_revision"], before)
            self.assertEqual(status["target_revision"], target)
            self.assertTrue(status["update_available"])
            self.assertTrue(result["updated"])
            self.assertEqual(result["from_revision"], before)
            self.assertEqual(result["to_revision"], target)
            self.assertEqual(_fixture_git(source, "rev-parse", "HEAD"), target)
            self.assertEqual((source / "tracked.txt").read_text(), "official")
            self.assertEqual(_fixture_git(source, "remote", "get-url", "origin"), "../remote")

    @unittest.skipUnless(shutil.which("git"), "git is required")
    def test_source_update_relative_origin_ignores_stale_tmp_decoy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "remote"
            source = root / "source"
            controlled_tmp = root / "controlled-tmp"
            controlled_tmp.mkdir()
            _fixture_init(remote)
            before = _fixture_commit(remote, "tracked.txt", "old")
            subprocess.run(
                ["git", "clone", "--quiet", str(remote), str(source)],
                check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            _fixture_git(source, "remote", "set-url", "origin", "../remote")
            mid = _fixture_commit(remote, "tracked.txt", "stale-mid")
            subprocess.run(
                ["git", "clone", "--quiet", str(remote), str(controlled_tmp / "remote")],
                check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            target = _fixture_commit(remote, "tracked.txt", "official")
            decoy = controlled_tmp / "remote"
            decoy_before = _fixture_git_snapshot(decoy)
            self.assertEqual(_fixture_git(decoy, "rev-parse", "HEAD"), mid)
            self.assertFalse((decoy / ".git" / "FETCH_HEAD").exists())
            install = Installation("source-checkout", str(source / "residual"), str(source), False)

            with patch.dict("os.environ", {"TMPDIR": str(controlled_tmp)}, clear=False), \
                 patch("residual.maintenance.tempfile.tempdir", None), \
                 patch("residual.maintenance.inspect_installation", return_value=install):
                result = perform_update()

            self.assertEqual(_fixture_git_snapshot(decoy), decoy_before)
            self.assertEqual(_fixture_git(decoy, "rev-parse", "HEAD"), mid)
            self.assertFalse((decoy / ".git" / "FETCH_HEAD").exists())
            self.assertTrue(result["updated"])
            self.assertEqual(result["from_revision"], before)
            self.assertEqual(result["to_revision"], target)
            self.assertNotEqual(result["to_revision"], mid)
            self.assertEqual(_fixture_git(source, "rev-parse", "HEAD"), target)
            self.assertEqual((source / "tracked.txt").read_text(), "official")
            self.assertEqual(_fixture_git(source, "remote", "get-url", "origin"), "../remote")

    @unittest.skipUnless(shutil.which("git"), "git is required")
    def test_git_facts_reads_effective_worktree_origin(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)
            _fixture_init(source)
            _fixture_commit(source, "tracked.txt", "fixture")
            _fixture_git(source, "config", "--local", "remote.origin.url", "../local")
            _fixture_git(source, "config", "--local", "extensions.worktreeConfig", "true")
            _fixture_git(source, "config", "--worktree", "remote.origin.url", "../worktree")

            self.assertEqual(_git_facts(source)["origin"], "../worktree")
            self.assertEqual(
                _fixture_git(source, "config", "--local", "--get", "remote.origin.url"),
                "../local",
            )
            self.assertIn("remote", (source / ".git" / "config.worktree").read_text())

    def _assert_source_url_rewrite_refused(self, scope="local", included=False):
        for operation_name in ("status", "update"):
            with self.subTest(operation=operation_name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                remote = root / "remote"
                source = root / "source"
                decoy = root / "decoy"
                _fixture_init(remote)
                before = _fixture_commit(remote, "tracked.txt", "old")
                subprocess.run(
                    ["git", "clone", "--quiet", str(remote), str(source)],
                    check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                )
                _fixture_git(source, "remote", "set-url", "origin", "../remote")
                mid = _fixture_commit(remote, "tracked.txt", "stale-mid")
                subprocess.run(
                    ["git", "clone", "--quiet", str(remote), str(decoy)],
                    check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                )
                _fixture_commit(remote, "tracked.txt", "official")
                rewritten = decoy.as_posix()
                config_scope = ("--worktree",) if scope == "worktree" else ("--local",)
                origin = "../remote"
                if scope == "worktree":
                    _fixture_git(source, "config", "--local", "extensions.worktreeConfig", "true")
                if included:
                    include = source / ".git" / f"{scope}-included.config"
                    include.write_text(f'[url "{rewritten}"]\n\tinsteadOf = {origin}\n')
                    _fixture_git(source, "config", *config_scope, "include.path", str(include))
                else:
                    _fixture_git(source, "config", *config_scope, f"url.{rewritten}.insteadOf", origin)

                # Establish that the source local/worktree attack really
                # rewrites the legacy remote get-url view before either API.
                self.assertEqual(_fixture_git(source, "remote", "get-url", "origin"), rewritten)
                self.assertEqual(
                    _fixture_git(source, "config", "--includes", "--get", "remote.origin.url"),
                    origin,
                )
                _fixture_git(source, "status", "--porcelain", "--untracked-files=all")
                source_before = _fixture_git_snapshot(source)
                decoy_before = _fixture_git_snapshot(decoy)
                self.assertEqual(_fixture_git(decoy, "rev-parse", "HEAD"), mid)
                self.assertFalse((decoy / ".git" / "FETCH_HEAD").exists())
                install = Installation(
                    "source-checkout", str(source / "residual"), str(source), False,
                )
                operation = update_status if operation_name == "status" else perform_update

                with patch("residual.maintenance.inspect_installation", return_value=install), \
                     patch(
                         "residual.maintenance._remote_target",
                         side_effect=AssertionError("target resolution must not be reached"),
                     ) as resolve:
                    with self.assertRaisesRegex(
                        ContractError, r"source local\+worktree Git URL rewrites are unsupported"
                    ):
                        operation()

                resolve.assert_not_called()
                self.assertEqual(_fixture_git_snapshot(source), source_before)
                self.assertEqual(_fixture_git_snapshot(decoy), decoy_before)
                self.assertEqual(_fixture_git(source, "rev-parse", "HEAD"), before)
                self.assertEqual(_fixture_git(decoy, "rev-parse", "HEAD"), mid)
                self.assertEqual((source / "tracked.txt").read_text(), "old")
                self.assertEqual((decoy / "tracked.txt").read_text(), "stale-mid")
                self.assertFalse((source / ".git" / "FETCH_HEAD").exists())
                self.assertFalse((decoy / ".git" / "FETCH_HEAD").exists())
                self.assertEqual(_git_facts(source)["origin"], origin)
                self.assertEqual(
                    _fixture_git(source, "config", "--includes", "--get", "remote.origin.url"),
                    origin,
                )
                self.assertEqual(_fixture_git(source, "remote", "get-url", "origin"), rewritten)

    @unittest.skipUnless(shutil.which("git"), "git is required")
    def test_source_local_url_rewrite_refuses_status_and_update(self):
        self._assert_source_url_rewrite_refused()

    @unittest.skipUnless(shutil.which("git"), "git is required")
    def test_included_source_local_url_rewrite_refuses_status_and_update(self):
        self._assert_source_url_rewrite_refused(included=True)

    @unittest.skipUnless(shutil.which("git"), "git is required")
    def test_source_worktree_url_rewrite_refuses_status_and_update(self):
        self._assert_source_url_rewrite_refused(scope="worktree")

    @unittest.skipUnless(shutil.which("git"), "git is required")
    def test_included_source_worktree_url_rewrite_refuses_status_and_update(self):
        self._assert_source_url_rewrite_refused(scope="worktree", included=True)

    def test_source_url_rewrite_query_errors_fail_closed(self):
        install = Installation("source-checkout", "/repo/residual", "/repo", False)
        facts = {
            "source_head": "1" * 40,
            "source_branch": "main",
            "working_tree_clean": True,
            "origin": "../remote",
        }
        query_error = subprocess.CompletedProcess(
            ["git", "config"], returncode=2, stdout="", stderr="sensitive local path",
        )
        with patch("residual.maintenance.inspect_installation", return_value=install), \
             patch("residual.maintenance._git_facts", return_value=facts), \
             patch("residual.maintenance._run", return_value=query_error), \
             patch("residual.maintenance._remote_target") as resolve:
            with self.assertRaisesRegex(ContractError, "could not be verified") as caught:
                update_status()
        resolve.assert_not_called()
        self.assertNotIn("sensitive", str(caught.exception))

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
             patch("residual.maintenance._assert_no_source_url_rewrites"), \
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
            type("Result", (), {"stdout": ""})(),
            type("Result", (), {
                "stdout": f"{tag_object}\t{ref}\n{commit}\t{ref}^{{}}\n"
            })(),
            type("Result", (), {"stdout": ""})(),
            type("Result", (), {"stdout": "commit\n"})(),
        ])
        with patch("residual.maintenance.shutil.which", return_value="/usr/bin/git"), \
             patch("residual.maintenance._run", side_effect=lambda *args, **kwargs: next(responses)) as run:
            self.assertEqual(_remote_target("origin", ref), commit)
        init = run.call_args_list[0].args[0]
        resolve = run.call_args_list[1].args[0]
        self.assertEqual(init[:2], ["git", "-C"])
        self.assertEqual(init[3:], ["init", "--quiet", "--object-format=sha1"])
        self.assertEqual(resolve[:3], ["git", "-C", init[2]])
        self.assertEqual(
            resolve[3:], ["ls-remote", "--exit-code", "origin", ref, ref + "^{}"],
        )
        self.assertIn(commit, run.call_args_list[-2].args[0])
        self.assertEqual(run.call_args_list[-1].args[0][-2:], ["-t", commit])
        for call in run.call_args_list:
            self.assertEqual(call.kwargs["env"]["GIT_CONFIG_GLOBAL"], os.devnull)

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

    @unittest.skipUnless(shutil.which("git"), "git is required")
    def test_remote_target_ignores_caller_local_url_redirection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            official = root / "official"
            redirected = root / "redirected"
            caller = root / "caller"
            _fixture_init(official)
            old = _fixture_commit(official, "tracked.txt", "old")
            subprocess.run(
                ["git", "clone", "--quiet", str(official), str(redirected)],
                check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            target = _fixture_commit(official, "tracked.txt", "new")
            _fixture_init(caller)
            _fixture_git(caller, "config", f"url.{redirected}.insteadOf", str(official))

            with contextlib.chdir(caller):
                resolved = _remote_target(str(official), "refs/heads/main")

            self.assertNotEqual(resolved, old)
            self.assertEqual(resolved, target)
            self.assertEqual(_fixture_git(official, "rev-parse", "HEAD"), target)

    @unittest.skipUnless(shutil.which("git"), "git is required")
    def test_remote_target_global_url_rewrites_are_intentionally_unsupported(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "remote"
            config = root / "global.gitconfig"
            _fixture_init(remote)
            _fixture_commit(remote, "tracked.txt", "fixture")
            config.write_text(f'[url "{remote}"]\n\tinsteadOf = fixture-official\n')
            with patch.dict("os.environ", {"GIT_CONFIG_GLOBAL": str(config)}, clear=False):
                with self.assertRaisesRegex(ContractError, "maintenance command failed: git"):
                    _remote_target("fixture-official", "refs/heads/main")

    def test_git_environment_allowlist_excludes_repository_config_and_command_overrides(self):
        allowed = {
            "GIT_ASKPASS": "/credential/helper",
            "GIT_HTTP_USER_AGENT": "residual-update",
            "GIT_HTTP_PROXY_AUTHMETHOD": "basic",
        }
        blocked = {
            "GIT_DIR": "/external/.git",
            "GIT_WORK_TREE": "/external",
            "GIT_INDEX_FILE": "/external/.git/index",
            "GIT_OBJECT_DIRECTORY": "/external/.git/objects",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": "/external/.git/objects",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.worktree",
            "GIT_CONFIG_VALUE_0": "/external",
            "GIT_CONFIG_PARAMETERS": "'url.x.insteadOf=official'",
            "GIT_DEFAULT_HASH": "sha256",
            "GIT_SSH_COMMAND": "attacker-command",
            "GIT_TRACE": "/external/trace",
        }
        with patch.dict("os.environ", {
            **allowed, **blocked, "GIT_CONFIG_GLOBAL": "/external/config",
            "HTTPS_PROXY": "http://proxy.example.invalid", "PATH": os.environ["PATH"],
        }, clear=True):
            environment = _isolated_git_env()

        for key, value in allowed.items():
            self.assertEqual(environment[key], value)
        for key in blocked:
            self.assertNotIn(key, environment)
        self.assertEqual(environment["HTTPS_PROXY"], "http://proxy.example.invalid")
        self.assertEqual(environment["GIT_CONFIG_GLOBAL"], os.devnull)
        self.assertEqual(environment["GIT_CONFIG_NOSYSTEM"], "1")
        self.assertEqual(environment["GIT_TERMINAL_PROMPT"], "0")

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
                f"{'1' * 40}\trefs/heads/main^{{}}\n",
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
                self.assertEqual(run.call_count, 2)

    def test_remote_target_rejects_non_commit_identity(self):
        result = type("Result", (), {"stdout": "main-is-not-a-commit\trefs/heads/main\n"})()
        with patch("residual.maintenance.shutil.which", return_value="/usr/bin/git"), \
             patch("residual.maintenance._run", return_value=result) as run:
            with self.assertRaisesRegex(ContractError, "resolved commit"):
                _remote_target("origin", "refs/heads/main")
        self.assertEqual(run.call_count, 2)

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
                        type("Result", (), {"stdout": ""})(),
                        type("Result", (), {"stdout": stdout})(),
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
