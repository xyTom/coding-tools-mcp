from __future__ import annotations

import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from coding_tools_mcp import server as server_module
from coding_tools_mcp.server import Runtime, Workspace
from coding_tools_mcp.errors import ToolFailure


class WindowsSubprocessEncodingTests(unittest.TestCase):
    def test_git_ignore_lookup_decodes_as_utf8(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / ".git").mkdir()
        workspace = Workspace(root)
        workspace.git_path = "git"
        completed = subprocess.CompletedProcess(
            ["git"], 0, stdout="ignored-文件.txt\0".encode("utf-8"), stderr=b""
        )

        with patch.object(
            server_module.subprocess, "run", return_value=completed
        ) as run:
            ignored = workspace.git_ignored_paths(["ignored-文件.txt"])

        self.assertEqual(ignored, {"ignored-文件.txt"})
        self.assertFalse(run.call_args.kwargs["text"])
        self.assertEqual(
            run.call_args.kwargs["input"], "ignored-文件.txt\0".encode("utf-8")
        )

    def test_git_text_preserves_newline_translation(self) -> None:
        """Binary capture retains the previous text-mode newline contract."""
        runtime = Runtime(Path.cwd())
        completed = subprocess.CompletedProcess(
            ["git"], 0, b"a\r\nb\rc\n", b"warning\r\n"
        )
        try:
            with patch.object(runtime, "_run_git_bytes", return_value=completed):
                result = runtime._run_git_text(["git", "status"])
        finally:
            runtime.close()
        self.assertEqual(result.stdout, "a\nb\nc\n")
        self.assertEqual(result.stderr, "warning\n")

    def test_git_text_invalid_stderr_is_structured_error(self) -> None:
        """Undecodable diagnostics cannot become silent replacement text."""
        runtime = Runtime(Path.cwd())
        completed = subprocess.CompletedProcess(["git"], 1, b"", b"bad \xff")
        try:
            with patch.object(runtime, "_run_git_bytes", return_value=completed):
                with self.assertRaises(ToolFailure) as caught:
                    runtime._run_git_text(["git", "status"])
        finally:
            runtime.close()
        self.assertEqual(caught.exception.code, "GIT_ERROR")

    def test_fd_file_listing_decodes_as_utf8(self) -> None:
        runtime = Runtime(Path.cwd())
        runtime.workspace.git_path = None
        process = MagicMock()
        process.__enter__.return_value = process
        process.stdout = io.BytesIO(b"./README.md\0")
        process.wait.return_value = process.poll.return_value = 0

        try:
            with (
                patch.object(server_module, "cached_which", return_value="fd"),
                patch.object(
                    server_module.subprocess, "Popen", return_value=process
                ) as run,
            ):
                result = runtime._list_files_with_fd(
                    runtime.workspace.resolve_existing("."),
                    ["**"],
                    [],
                    include_hidden=False,
                    include_ignored=False,
                    max_results=10,
                    sort_key="path",
                )
        finally:
            runtime.close()

        self.assertIsNotNone(result)
        self.assertFalse(run.call_args.kwargs["text"])
        self.assertIn("--print0", run.call_args.args[0])
        self.assertEqual(result["files"][0]["path"], "README.md")

    def test_rg_search_decodes_as_utf8(self) -> None:
        runtime = Runtime(Path.cwd())

        class FakeProcess:
            returncode = 0
            stdout = io.StringIO("")

            def wait(self, *, timeout: float) -> int:
                return self.returncode

            def kill(self) -> None:
                pass

            def terminate(self) -> None:
                pass

        try:
            with (
                patch.object(server_module, "cached_which", return_value="rg"),
                patch.object(
                    server_module.subprocess, "Popen", return_value=FakeProcess()
                ) as popen,
            ):
                result = runtime._search_text_with_rg(
                    runtime.workspace.resolve_existing("."),
                    "query",
                    regex=False,
                    case_sensitive=False,
                    include_globs=[],
                    exclude_globs=[],
                    context_lines=0,
                    max_results=10,
                    max_preview_bytes=512,
                )
        finally:
            runtime.close()

        self.assertIsNotNone(result)
        self.assertEqual(popen.call_args.kwargs["encoding"], "utf-8")
        self.assertEqual(popen.call_args.kwargs["errors"], "strict")


if __name__ == "__main__":
    unittest.main()
