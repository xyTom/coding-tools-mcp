"""Regression tests for the byte cursor and both whole-patch previews."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from coding_tools_mcp.server import CommandRun, Runtime


class OutputAndPatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.runtime = Runtime(self.root, permission_mode="trusted")
        self.addCleanup(self.runtime.close)

    def command(self, data, *, capacity=8192):
        with subprocess.Popen([sys.executable, "-c", ""]) as process:
            process.wait()
            command = CommandRun(command_id="page", process=process, buffer_limit=capacity)
            command.append_stdout(data)
            command.append_stderr(data)
            self.runtime._remember_output_command(command)

    def call(self, **args):
        response = self.runtime.call_tool("read_output", args)
        self.assertFalse(response["isError"], response)
        return response["structuredContent"]

    def test_utf8_continuations_recover_each_character_once(self):
        for value, limits in [(" " * 4095 + "中文Z", [4096]), ("β😄中文X\n", range(1, 8))]:
            self.command(value.encode())
            for stream in ("stdout", "stderr"):
                for limit in limits:
                    with self.subTest(stream=stream, limit=limit):
                        page = self.call(output_ref="page", stream=stream, limit=limit)
                        text = page["content"]
                        while page.get("next_action"):
                            self.assertGreater(page["next_offset"], page["offset"])
                            self.assertLessEqual(page["next_offset"] - page["offset"], limit)
                            self.assertFalse(page["warnings"])
                            page = self.call(**page["next_action"]["arguments"])
                            text += page["content"]
                        self.assertEqual(text, value)
                        self.assertFalse(page["warnings"])

    def test_decoder_resumes_only_across_retained_bytes(self):
        # With a four-byte head and 28-byte tail, a multi-byte character
        # spans the two regions at capacity, and is cut by the first eviction.
        value = "abc🙂" + "z" * 25
        self.command(value.encode(), capacity=32)
        first = self.call(output_ref="page", limit=4)
        second = self.call(**first["next_action"]["arguments"])
        self.assertEqual(first["content"] + second["content"], "abc🙂z")
        self.command((value + "!").encode(), capacity=32)
        head = self.call(output_ref="page", limit=32)
        tail = self.call(**head["next_action"]["arguments"])
        self.assertEqual(head["evicted_gap_bytes"], 1)
        self.assertEqual(tail["omitted_bytes"], 1)
        self.assertTrue(tail["warnings"])
        self.assertNotIn("🙂", head["content"] + tail["content"])

    def test_invalid_output_is_explicit(self):
        self.command(b"a\xffb")
        page = self.call(output_ref="page")
        self.assertIn("UTF-8", " ".join(page["warnings"]))

    def test_batch_conflicts_are_rejected_before_writing_in_either_order(self):
        for paths in (["note", "note/sub/part"], ["note/sub/part", "note"]):
            changes = [{"action": "create", "path": path, "content": "x\n"} for path in paths]
            patch = "*** Begin Patch\n" + "".join(f"*** Add File: {path}\n+x\n" for path in paths) + "*** End Patch\n"
            for tool, request in [("apply_changes", {"changes": changes}), ("apply_patch", {"patch": patch})]:
                for dry in (True, False):
                    with self.subTest(paths=paths, tool=tool, dry=dry):
                        result = self.runtime.call_tool(tool, {**request, "dry_run": dry})
                        self.assertTrue(result["isError"], result)
                        error = result["structuredContent"]["error"]
                        self.assertEqual(error["code"], "PATCH_CONFLICT")
                        self.assertFalse(error["retryable"])
                        self.assertFalse((self.root / "note").exists())
