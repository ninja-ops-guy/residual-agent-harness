"""Behavioral coverage for setup's source path, without installing anything."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
INSTALL_INTERCEPTED = 73

# Intercept Python discovery, venv validation and pip. Stop at the editable
# install boundary, before setup can reach any shell-rc or settings writes.
# Unexpected commands fail instead of falling through to a real interpreter.
FAKE_PYTHON = r'''#!/bin/sh
if [ "$#" -eq 1 ] && [ "$1" = "--version" ]; then
    printf '%s\n' 'Python 3.13.0 (setup test stub)'
    exit 0
fi
if [ "$#" -eq 2 ] && [ "$1" = "-c" ]; then
    exit 0
fi
if [ "$#" -eq 6 ] && [ "$1" = "-m" ] && [ "$2" = "pip" ] &&
   [ "$3" = "install" ] && [ "$4" = "--upgrade" ] &&
   [ "$5" = "pip" ] && [ "$6" = "-q" ]; then
    exit 0
fi
if [ "$#" -eq 5 ] && [ "$1" = "-m" ] && [ "$2" = "pip" ] &&
   [ "$3" = "install" ] && [ "$4" = "-e" ]; then
    printf '%s\n' "$5" > "$RESIDUAL_SETUP_TEST_TARGET"
    exit 73
fi
printf '%s\n' 'unexpected Python command in setup test' >&2
exit 99
'''


class SetupSourceDirectoryTests(unittest.TestCase):
    def test_head_tree_preserves_executable_setup_mode(self):
        result = subprocess.run(
            ["git", "ls-tree", "HEAD", "--", "setup.sh"],
            cwd=ROOT, capture_output=True, text=True, check=True, timeout=10,
        )
        self.assertTrue(result.stdout, "HEAD does not contain setup.sh")
        self.assertEqual(result.stdout.split()[0], "100755", result.stdout)

    def _check_install_target(self, *, relative=False, from_source=False, cdpath=False):
        with tempfile.TemporaryDirectory(prefix="residual setup source ") as temp:
            root = Path(temp).resolve()
            caller = root / "caller tree"
            caller.mkdir()
            source = (caller if cdpath else root) / "source tree"
            source.mkdir()
            script = source / "setup.sh"
            shutil.copyfile(ROOT / "setup.sh", script)

            # Both locations look like projects; setup must select its own.
            for directory in (source, caller):
                (directory / "pyproject.toml").write_text(
                    "# test project; never installed\n", encoding="utf-8"
                )

            fake_bin = root / "fake bin"
            venv = root / "fake venv"
            fake_bin.mkdir()
            (venv / "bin").mkdir(parents=True)
            for python in (fake_bin / "python3.13", venv / "bin" / "python"):
                python.write_text(FAKE_PYTHON, encoding="utf-8")
                python.chmod(0o755)

            target = root / "install-target.txt"
            settings = root / "settings"
            settings.write_text("serve_macro=false\n", encoding="utf-8")
            env = dict(os.environ)
            env.pop("BASH_ENV", None)
            env.pop("ENV", None)
            env.pop("CDPATH", None)
            env.update({
                "PATH": str(fake_bin) + os.pathsep + os.defpath,
                "XDG_DATA_HOME": str(root / "data"),
                "XDG_STATE_HOME": str(root / "state"),
                "RESIDUAL_VENV": str(venv),
                "RESIDUAL_DATA": str(root / "station"),
                "RESIDUAL_SETTINGS": str(settings),
                "RESIDUAL_SETUP_TEST_TARGET": str(target),
            })
            if cdpath:
                search_root = root / "cdpath tree"
                (search_root / source.name).mkdir(parents=True)
                env["CDPATH"] = str(search_root)
            cwd = source if from_source else caller
            argument = os.path.relpath(script, cwd) if relative else str(script)
            result = subprocess.run(
                ["bash", argument], cwd=cwd, env=env,
                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                check=False, timeout=10,
            )

            self.assertEqual(
                result.returncode, INSTALL_INTERCEPTED,
                f"setup did not stop at the fake install: {result.stdout}\n{result.stderr}",
            )
            self.assertEqual(settings.read_text(encoding="utf-8"), "serve_macro=false\n")
            self.assertEqual(target.read_text(encoding="utf-8"), str(source) + "\n")

    def test_absolute_script_path_uses_source_not_callers_project(self):
        self._check_install_target()

    def test_relative_script_path_preserves_spaces_from_another_directory(self):
        self._check_install_target(relative=True)

    def test_launch_from_source_directory_still_targets_source(self):
        self._check_install_target(relative=True, from_source=True)

    def test_relative_script_path_ignores_exported_cdpath(self):
        self._check_install_target(relative=True, cdpath=True)


if __name__ == "__main__":
    unittest.main()
