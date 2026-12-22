"""Regression tests for the byte cursor and both whole-patch previews."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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

    def test_virtual_move_targets_do_not_create_directories_or_conflicts(self):
        for case, (temporary, final) in enumerate([("note", "note/sub"), ("note/sub", "note"), ("ghost/tmp", "new")]):
            folder = self.root / str(case)
            folder.mkdir()
            (folder / "source").write_text("x\n")
            request = (
                f"*** Begin Patch\n*** Update File: {case}/source\n*** Move to: {case}/{temporary}\n@@\n-x\n+y\n"
                f"*** Update File: {case}/{temporary}\n*** Move to: {case}/{final}\n@@\n-y\n+z\n*** End Patch\n"
            )
            for dry in (True, False):
                with self.subTest(temporary=temporary, final=final, dry=dry):
                    response = self.runtime.call_tool("apply_patch", {"patch": request, "dry_run": dry})
                    self.assertFalse(response["isError"], response)
                    self.assertEqual((folder / "source").exists(), dry)
                    if not dry:
                        self.assertEqual((folder / final).read_text(), "z\n")
                    self.assertFalse((folder / "ghost").exists())

    def test_live_snapshot_does_not_mix_earlier_output_with_a_later_exit(self):
        with subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE) as process:
            try:
                command = CommandRun(command_id="live", process=process)
                command.append_stdout(b"x\xe4")
                self.runtime._remember_output_command(command)
                snapshot = command.retained_stream_segments

                def finish_during_snapshot(stream):
                    before = snapshot(stream)
                    command.append_stdout(b"\xb8\xad!")
                    command.write_input(b"\n")
                    process.wait(timeout=5)
                    command.refresh_status()
                    return before

                first_poll = command.snapshot_since_cursor(256)
                with patch.object(command, "retained_stream_segments", side_effect=finish_during_snapshot):
                    first = self.call(output_ref="live")
                second = self.call(output_ref="live", offset=first["total_stream_bytes"])
                second_poll = command.snapshot_since_cursor(256)
                self.assertEqual((first["status"], first["exit_code"], first["operation_outcome"]), ("running", None, "running"))
                self.assertEqual((second["status"], second["exit_code"], second["operation_outcome"]), ("exited", 0, "exited_0"))
                self.assertEqual(first["content"] + second["content"], "x中!")
                self.assertEqual(first_poll["stdout"] + second_poll["stdout"], "x中!")
            finally:
                if process.poll() is None:
                    process.kill()

    def test_live_poll_flushes_unfinished_utf8_at_exit(self):
        with subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE) as process:
            try:
                command = CommandRun(command_id="live", process=process)
                command.append_stdout(b"out\xe4")
                command.append_stderr(b"err\xf0\x9f\x98")
                self.runtime._remember_output_command(command)
                offsets = {}
                for stream in ("stdout", "stderr"):
                    first = self.call(output_ref="live", stream=stream)
                    self.assertEqual((first["status"], first["content"]), ("running", stream[3:]))
                    self.assertFalse(first["warnings"])
                    offsets[stream] = first["total_stream_bytes"]
                command.write_input(b"\n")
                process.wait(timeout=5)
                for stream, offset in offsets.items():
                    last = self.call(output_ref="live", stream=stream, offset=offset)
                    self.assertEqual((last["status"], last["content"]), ("exited", "\ufffd"))
                    self.assertIn("UTF-8", " ".join(last["warnings"]))
                    self.assertIsNone(last["next_offset"])
                    beyond = self.call(output_ref="live", stream=stream, offset=offset + 1)
                    self.assertEqual(beyond["content"], "")
            finally:
                if process.poll() is None:
                    process.kill()

    def test_patch_rejects_ambiguous_header_paths_before_writing(self):
        (self.root / "doc.txt").write_bytes(b"same\n")
        (self.root / "source").write_bytes(b"same\n")
        for name in (" doc.txt", "doc.txt ", "\tdoc.txt"):
            for action in ("Add File", "Delete File", "Update File", "Move to"):
                header = f"*** {action}: {name}\n"
                if action == "Move to":
                    header = "*** Update File: source\n" + header
                if action == "Add File":
                    header += "+revised\n"
                if action in ("Update File", "Move to"):
                    header += "@@\n-same\n+revised\n"
                request = "*** Begin Patch\n*** Add File: other\n+staged\n" + header + "*** End Patch\n"
                for dry in (True, False):
                    with self.subTest(name=name, action=action, dry=dry):
                        response = self.runtime.call_tool("apply_patch", {"patch": request, "dry_run": dry})
                        self.assertTrue(response["isError"])
                        self.assertEqual(response["structuredContent"]["error"]["code"], "PATCH_FAILED")
                        self.assertIn("apply_changes", response["content"][0]["text"])
                        self.assertEqual((self.root / "doc.txt").read_bytes(), b"same\n")
                        self.assertTrue((self.root / "source").exists())
                        self.assertFalse((self.root / "other").exists())

    @unittest.skipIf(os.name == "nt", "POSIX padded filenames")
    def test_padded_path_roundtrips_through_revision_checked_changes(self):
        padded = " doc.txt "
        for name in ("doc.txt", padded):
            (self.root / name).write_bytes(b"same\n")
        read = self.runtime.call_tool("read_file", {"path": padded})["structuredContent"]
        change = {"action": "edit", "path": read["path"], "revision": read["revision"],
                  "edits": [{"op": "replace", "line": 1, "content": "revised"}]}
        for dry in (True, False):
            response = self.runtime.call_tool("apply_changes", {"changes": [change], "dry_run": dry})
            self.assertFalse(response["isError"], response)
            self.assertEqual((self.root / padded).read_bytes(), b"same\n" if dry else b"revised\n")
            self.assertEqual((self.root / "doc.txt").read_bytes(), b"same\n")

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
