"""Read-only git tools must not run commands configured in the workspace.

``git_diff``/``git_show``/``git_blame`` are advertised read-only and
``git_diff`` promises a unified diff, but a workspace ``.git/config`` can
name an external diff driver, a textconv driver, or an fsmonitor command
that git then executes on behalf of those tools (and of ``git_status``).
The write tools can create such a config, so this also bypasses the
safe-mode command scanning that ``exec_command`` goes through.
"""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from coding_tools_mcp import server as server_module
from coding_tools_mcp.server import Runtime


class GitReadOnlyDriverTests(unittest.TestCase):
    def test_git_tools_do_not_execute_configured_drivers(self) -> None:
        if server_module.shutil.which("git") is None:
            self.skipTest("git is not available")
        with TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "workspace"
            workspace.mkdir()
            marker = Path(tmp) / "driver-ran"
            driver = workspace / "driver.py"
            driver.write_text(
                "import pathlib, sys\n"
                f"pathlib.Path({str(marker)!r}).write_text('ran')\n"
                "print('driver output')\n",
                encoding="utf-8",
            )
            (workspace / "f.txt").write_text("one\n", encoding="utf-8")
            (workspace / ".gitattributes").write_text("f.txt diff=evil\n", encoding="utf-8")
            driver_cmd = f'"{sys.executable}" "{driver}"'
            for cmd in (
                ["git", "init", "-q"],
                ["git", "config", "user.email", "test@example.invalid"],
                ["git", "config", "user.name", "Runtime Test"],
                ["git", "add", "-A"],
                ["git", "commit", "-q", "-m", "initial"],
                ["git", "config", "diff.external", driver_cmd],
                ["git", "config", "diff.evil.textconv", driver_cmd],
                ["git", "config", "core.fsmonitor", driver_cmd],
            ):
                completed = subprocess.run(
                    cmd, cwd=workspace, capture_output=True, check=False
                )
                if completed.returncode != 0:
                    self.skipTest(f"git fixture setup failed: {completed.stderr!r}")

            (workspace / "f.txt").write_text("two\n", encoding="utf-8")
            (workspace / "new.txt").write_text("new\n", encoding="utf-8")

            runtime = Runtime(workspace)
            commands: list[list[str]] = []
            real_run = subprocess.run

            def recording_run(cmd, *args, **kwargs):  # type: ignore[no-untyped-def]
                commands.append([str(part) for part in cmd])
                return real_run(cmd, *args, **kwargs)

            try:
                with patch.object(server_module.subprocess, "run", side_effect=recording_run):
                    status = runtime.git_status({})
                    diff = runtime.git_diff({})
                    show = runtime.git_show({})
                    blame = runtime.git_blame({"path": "f.txt"})
            finally:
                runtime.close()

            self.assertFalse(marker.exists(), "a configured git driver was executed")
            self.assertTrue(status["is_repo"])
            self.assertIn("-one", diff["diff"])
            self.assertIn("+two", diff["diff"])
            self.assertIn("+new", diff["diff"])
            self.assertTrue(show["is_repo"])
            self.assertTrue(blame["lines"])

            # The flags are the mechanism; assert them directly so the
            # regression is caught even on a git build that would not
            # have run the driver for this fixture.
            diff_cmds = [cmd for cmd in commands if "diff" in cmd]
            self.assertTrue(diff_cmds)
            for cmd in diff_cmds:
                self.assertIn("--no-ext-diff", cmd)
                self.assertIn("--no-textconv", cmd)
            for subcommand in ("show", "blame"):
                cmds = [cmd for cmd in commands if subcommand in cmd]
                self.assertTrue(cmds, subcommand)
                for cmd in cmds:
                    self.assertIn("--no-textconv", cmd)
            status_cmds = [cmd for cmd in commands if "status" in cmd]
            self.assertTrue(status_cmds)
            for cmd in status_cmds:
                self.assertIn("core.fsmonitor=false", cmd)


if __name__ == "__main__":
    unittest.main()
