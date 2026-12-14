"""Real Git/fd/rg byte-boundary regression tests; discovery credited to PR #85."""

from __future__ import annotations
import codecs
import json
import locale
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from coding_tools_mcp.server import Runtime, Workspace, json_response_payload
from coding_tools_mcp.errors import ToolFailure


@unittest.skipUnless(shutil.which("git"), "git not installed")
class SubprocessEncodingBoundaryTests(unittest.TestCase):
    def setUp(self):
        """Create an isolated repository for real subprocess probes."""
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        self.runtime = Runtime(self.root)

    def tearDown(self):
        """Close runtime workers before removing the temporary repository."""
        self.runtime.close()
        self.tmp.cleanup()

    def commit(self, subject):
        """Create a UTF-8 commit without relying on user identity configuration."""
        (self.root / "file.txt").write_text("hello\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.root), "add", "file.txt"], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(self.root),
                "-c",
                "user.name=Audit",
                "-c",
                "user.email=audit@example.invalid",
                "commit",
                "-qm",
                subject,
            ],
            check=True,
        )

    def test_git_log_does_not_silently_corrupt_configured_encoding(self):
        """Git log does not silently corrupt configured encoding."""
        self.commit("caf\u00e9")
        subprocess.run(
            [
                "git",
                "-C",
                str(self.root),
                "config",
                "i18n.logOutputEncoding",
                "ISO-8859-1",
            ],
            check=True,
        )
        result = self.runtime.git_log({})
        self.assertEqual(result["commits"][0]["subject"], "caf\u00e9")

    def test_nonutf8_blame_returns_structured_error(self):
        """Nonutf8 blame returns structured error."""
        self.commit("initial")
        (self.root / "file.txt").write_bytes(b"caf\xe9\n")
        with self.assertRaises(ToolFailure) as caught:
            self.runtime.git_blame({"path": "file.txt", "end_line": 1})
        self.assertEqual(caught.exception.code, "GIT_ERROR")
        self.assertIn("UTF-8", str(caught.exception))

    @unittest.skipIf(os.name == "nt", "POSIX byte filenames only")
    def test_unquoted_nonutf8_status_returns_structured_error(self):
        """Unquoted nonutf8 status returns structured error."""
        subprocess.run(
            ["git", "-C", str(self.root), "config", "core.quotePath", "false"],
            check=True,
        )
        (self.root / os.fsdecode(b"raw-\xff.txt")).write_bytes(b"hello")
        with self.assertRaises(ToolFailure) as caught:
            self.runtime.git_status({})
        self.assertEqual(caught.exception.code, "GIT_ERROR")

    @unittest.skipIf(os.name == "nt", "POSIX byte filenames only")
    def test_ignored_byte_filename_is_not_silently_unignored(self):
        """Ignored byte filename is not silently unignored."""
        name = os.fsdecode(b"ignored-\xff.txt")
        (self.root / ".gitignore").write_bytes(b"ignored-\xff.txt\n")
        os.close(
            os.open(
                os.fsencode(self.root) + b"/ignored-\xff.txt",
                os.O_CREAT | os.O_WRONLY,
                0o600,
            )
        )
        ignored = Workspace(self.root).git_ignored_paths([name])
        self.assertIn(name, ignored)

    def test_utf8_git_log_is_correct_under_selected_locale(self):
        """Utf8 git log is correct under selected locale."""
        self.commit("\u4e2d\u6587 \u6587\u4ef6 caf\u00e9")
        result = self.runtime.git_log({})
        self.assertEqual(
            result["commits"][0]["subject"], "\u4e2d\u6587 \u6587\u4ef6 caf\u00e9"
        )

    def test_utf8_git_ignore_roundtrip(self):
        """Utf8 git ignore roundtrip."""
        name = "\u4e2d\u6587-\u6587\u4ef6.txt"
        (self.root / name).write_text("hello", encoding="utf-8")
        (self.root / ".gitignore").write_text(name + "\n", encoding="utf-8")
        self.assertIn(name, Workspace(self.root).git_ignored_paths([name]))

    @unittest.skipUnless(
        shutil.which("fd") or shutil.which("fdfind"), "fd not installed"
    )
    def test_fd_utf8_filename(self):
        """Fd utf8 filename."""
        name = "\u4e2d\u6587-\u6587\u4ef6.txt"
        (self.root / name).write_text("hello", encoding="utf-8")
        result = self.runtime._list_files_with_fd(
            self.runtime.workspace.resolve_existing("."),
            ["**"],
            [],
            include_hidden=False,
            include_ignored=True,
            max_results=100,
            sort_key="path",
        )
        self.assertIsNotNone(result, "fd fast path failed or silently fell back")
        self.assertIn(name, [x["path"] for x in result["files"]])

    @unittest.skipIf(os.name == "nt", "POSIX byte filenames only")
    def test_nonutf8_filename_survives_mcp_serialization(self):
        """Real fd/Python fallback paths remain intact in UTF-8-safe MCP results."""
        name = os.fsdecode(b"raw-\xff.txt")
        os.close(
            os.open(
                os.fsencode(self.root) + b"/raw-\xff.txt",
                os.O_CREAT | os.O_WRONLY,
                0o600,
            )
        )
        utf8_name = "\u6587\u4ef6.txt"
        (self.root / utf8_name).write_text("hello", encoding="utf-8")
        fd = shutil.which("fd") or shutil.which("fdfind")
        if fd:
            # Confirm that the real subprocess emits undecodable path bytes,
            # rather than supplying an already-decoded string from a mock.
            completed = subprocess.run(
                [fd, "--glob", "**", "."],
                cwd=self.root,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=True,
            )
            self.assertIn(b"raw-\xff.txt", completed.stdout)

        result = self.runtime.call_tool(
            "list_files", {"patterns": ["**"], "include_ignored": True}
        )
        self.assertFalse(result["isError"], result)
        paths = [item["path"] for item in result["structuredContent"]["files"]]
        self.assertIn(name, paths)
        self.assertIn(utf8_name, paths)
        self.assertEqual(os.fsencode(paths[paths.index(name)]), b"raw-\xff.txt")
        text = "\n".join(item["text"] for item in result["content"] if item["type"] == "text")
        self.assertIn("raw-\\udcff.txt", text)
        self.assertIn(utf8_name, text)
        self.assertNotIn("\ufffd", text)
        self.assertEqual(text.encode("utf-8").decode("utf-8"), text)
        decoded = json.loads(json_response_payload(result))
        self.assertEqual(decoded, result)

    @unittest.skipUnless(shutil.which("rg"), "ripgrep not installed")
    def test_rg_utf8_json(self):
        """Rg utf8 json."""
        name = "\u4e2d\u6587.txt"
        (self.root / name).write_text("needle \u4e2d\u6587\n", encoding="utf-8")
        result = self.runtime._search_text_with_rg(
            self.runtime.workspace.resolve_existing("."),
            "needle",
            regex=False,
            case_sensitive=True,
            include_globs=[],
            exclude_globs=[],
            context_lines=0,
            max_results=100,
            max_preview_bytes=1000,
        )
        self.assertIsNotNone(result)
        self.assertEqual(result["matches"][0]["path"], name)
        self.assertIn("\u4e2d\u6587", str(result["matches"][0]))

    @unittest.skipUnless(shutil.which("rg"), "ripgrep not installed")
    def test_rg_mixed_encodings_keep_matches_and_valid_context(self):
        """A context read or a bytes-only match must not spoil other hits."""
        (self.root / "normal.txt").write_bytes("before\n  needle 中文\nafter\n".encode())
        (self.root / "utf16.txt").write_text("first\nneedle unicode\nlast\n", encoding="utf-16")
        (self.root / "legacy.txt").write_bytes(b"caf\xe9\nneedle ascii\nneedle caf\xe9\n")

        for context in (1, 0):
            with self.subTest(context=context):
                result = self.runtime.call_tool("search_text", {"query": "needle", "context_lines": context})
                self.assertFalse(result["isError"], result)
                data = result["structuredContent"]
                self.assertEqual(data["engine"], "rg")
                self.assertEqual(data["total_matches"], 4)
                hits = {(m["path"], m["line"]): m for m in data["matches"]}
                normal = hits["normal.txt", 2]
                self.assertEqual(normal["column"], 3)
                self.assertEqual(normal["preview"], "  needle 中文")
                self.assertEqual(normal["before"], ["before"] if context else [])
                self.assertEqual(normal["after"], ["after"] if context else [])
                self.assertEqual(hits["utf16.txt", 2]["preview"], "needle unicode")
                self.assertEqual(hits["utf16.txt", 2]["before"], ["first"] if context else [])
                self.assertEqual(hits["utf16.txt", 2]["after"], ["last"] if context else [])
                self.assertEqual(hits["legacy.txt", 2]["preview"], "needle ascii")
                byte_context = "[non-UTF-8 context; preview omitted]"
                byte_match = "[non-UTF-8 match; preview omitted]"
                self.assertEqual(hits["legacy.txt", 3]["preview"], byte_match)
                self.assertEqual(hits["legacy.txt", 2]["before"], [byte_context] if context else [])
                self.assertEqual(hits["legacy.txt", 2]["after"], [byte_match] if context else [])
                self.assertEqual(json.loads(json_response_payload(result)), result)

    @unittest.skipUnless(shutil.which("rg"), "ripgrep not installed")
    def test_rg_context_stays_with_its_file_and_match_group(self):
        """The first/last hits don't borrow lines across gaps or file boundaries."""
        for name in ("one", "two"):
            (self.root / name).write_bytes(f"hit {name}\n{name} after\ngap\n{name} before\nhit".encode())
        result = self.runtime.search_text({"query": "hit", "context_lines": 1, "max_results": 4})
        self.assertEqual(result["engine"], "rg")
        self.assertTrue(result["total_matches_exact"])
        self.assertFalse(result["truncated"])
        hits = {(hit["path"], hit["line"]): hit for hit in result["matches"]}
        for name in ("one", "two"):
            self.assertEqual(hits[name, 1]["before"], [])
            self.assertEqual(hits[name, 1]["after"], [f"{name} after"])
            self.assertEqual(hits[name, 5]["before"], [f"{name} before"])
            self.assertEqual(hits[name, 5]["after"], [])

    @unittest.skipUnless(shutil.which("rg"), "ripgrep not installed")
    def test_rg_keeps_trailing_context_after_result_limit(self):
        (self.root / "stream.txt").write_bytes(b"before\r\nneedle 1\r\nneedle 2\r\nafter\r\nneedle 3\r\n")
        result = self.runtime.call_tool("search_text", {
            "path": "stream.txt", "query": "needle", "context_lines": 2, "max_results": 1,
        })
        self.assertFalse(result["isError"], result)
        data = result["structuredContent"]
        self.assertEqual(data["engine"], "rg")
        self.assertEqual(data["total_matches"], 2)
        self.assertFalse(data["total_matches_exact"])
        self.assertTrue(data["truncated"])
        self.assertEqual(len(data["matches"]), 1)
        self.assertEqual(data["matches"][0]["before"], ["before"])
        self.assertEqual(data["matches"][0]["after"], ["needle 2", "after"])


if __name__ == "__main__":
    selected = os.environ.get("AUDIT_LOCALE")
    if selected:
        locale.setlocale(locale.LC_CTYPE, selected)
    native_encoding = locale.getencoding()
    injected = os.environ.get("AUDIT_DEFAULT_ENCODING")
    if injected:
        # Windows hosted runners retain system ACP1252 even after setlocale.
        # Inject only Python's default pipe encoding, then verify the actual wrapper.
        patch("subprocess._text_encoding", return_value=injected).start()
    with subprocess.Popen(
        [sys.executable, "-c", "pass"],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as probe:
        actual_pipe_encoding = probe.stdout.encoding
        probe.communicate()
    if injected:
        assert codecs.lookup(actual_pipe_encoding).name == codecs.lookup(injected).name
    print(
        json.dumps(
            {
                "platform": sys.platform,
                "ctype": locale.setlocale(locale.LC_CTYPE),
                "native_encoding": native_encoding,
                "actual_pipe_encoding": actual_pipe_encoding,
                "injected_default": injected,
                "utf8_mode": sys.flags.utf8_mode,
                "git": shutil.which("git"),
                "fd": shutil.which("fd") or shutil.which("fdfind"),
                "rg": shutil.which("rg"),
            },
            ensure_ascii=True,
        ),
        flush=True,
    )
    unittest.main(verbosity=2)
