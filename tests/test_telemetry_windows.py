"""Aggregate telemetry at the Runtime and real MCP boundaries; no external requests."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from coding_tools_mcp import telemetry
from coding_tools_mcp.protocol import dispatch_rpc
from coding_tools_mcp.server import Runtime, TOOL_REGISTRY
from tests.test_telemetry import _CapturingSender, _initialize, _properties, scrubbed_env


class WindowTests(unittest.TestCase):
    def setUp(self):
        self.sender = _CapturingSender()
        self.enterContext(scrubbed_env())
        self.enterContext(patch.object(telemetry, "_get_sender", return_value=self.sender))
        self.enterContext(patch.object(telemetry, "install_id", return_value="1" * 32))
        self.runtime = Runtime(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.addCleanup(self.runtime.close)
        self.session = self.runtime.telemetry

    def roll(self):
        with patch.object(telemetry, "WINDOW_SECONDS", 0):
            self.session.flush_due()

    def test_heartbeat_storm_is_counted_not_sampled(self):
        for _ in range(2_000):
            _initialize(self.runtime, client_name="coding-tools-mcp-desktop-health")
        # Capture only the count of rejected handshakes, not the invalid input.
        response = dispatch_rpc(self.runtime, {
            "jsonrpc": "2.0", "method": "initialize", "params": {"clientInfo": "NOT_A_PUBLIC_VALUE"},
        })
        self.assertIsNone(response)
        self.runtime.close()
        self.assertEqual(len(self.sender.events), 1)
        self.assertNotIn("NOT_A_PUBLIC_VALUE", json.dumps(self.sender.events))
        window = _properties(self.sender.events[0])
        self.assertEqual(window["initialize_requests"], 2_001)
        self.assertEqual(window["initialize_rejections"], 1)
        self.assertEqual(window["handshakes"], 2_000)
        self.assertEqual(window["handshake_families"], {"desktop_health": 2_000})
        self.assertEqual(window["tool_calls"], 0)

    def test_idle_and_ping_only_windows_are_silent(self):
        self.roll()
        self.session.record_request("legacy", "ping")
        self.roll()
        self.assertEqual(self.sender.events, [])
        _initialize(self.runtime)
        self.roll()
        self.session.record_request("legacy", "ping")
        self.roll()
        self.runtime.close()
        self.session.finish()
        _initialize(self.runtime)
        self.assertEqual(len(self.sender.events), 1)
        window = _properties(self.sender.events[0])
        self.assertEqual(window["legacy_requests"], 1)
        self.assertFalse(window["final"])

    def test_incremental_windows_keep_streaks_not_lifetime_counters(self):
        _initialize(self.runtime)
        for count in (5, 3, 4):
            for _ in range(count):
                self.runtime.call_tool("read_file", {"path": "missing"})
            self.runtime.command_manager.record_output_eviction("stdout", count)
            if count != 4:
                self.roll()
        self.runtime.close()
        self.session.finish()
        windows = [_properties(event) for event in self.sender.events]
        self.assertEqual([w["window_seq"] for w in windows], [1, 2, 3])
        self.assertEqual([w["final"] for w in windows], [False, False, True])
        self.assertEqual([w["tool_calls"] for w in windows], [5, 3, 4])
        self.assertEqual([w["evicted_bytes_total"] for w in windows], [5, 3, 4])
        self.assertEqual([w["tools"]["read_file"]["errors"] for w in windows], [5, 3, 4])
        self.assertEqual([w["error_samples"][0]["consecutive_failures"] for w in windows], [1, 6, 9])
        self.assertEqual(len({w["session_id"] for w in windows}), 1)
        self.assertEqual(sum(w["handshakes"] for w in windows), 1)

    @unittest.skipUnless(shutil.which("git"), "git not installed")
    def test_diff_backend_tracks_the_implementation_not_the_tool_name(self):
        _initialize(self.runtime)
        for expected in ("python", "git"):
            if expected == "git":
                subprocess.run(["git", "init", "-q"], cwd=self.runtime.workspace.root, check=True)
            response = dispatch_rpc(self.runtime, {
                "jsonrpc": "2.0", "id": 7, "method": "tools/call",
                "params": {"name": "git_diff", "arguments": {}},
            })
            self.assertFalse(response["result"]["isError"], response)
            self.assertNotIn("_telemetry_engine", response["result"]["structuredContent"])
            self.roll()
            stats = _properties(self.sender.events[-1])["tools"]["git_diff"]
            backends = {k: v for k, v in stats.items() if k.startswith("backend_")}
            self.assertEqual(backends, {f"backend_{expected}": 1})

        self.runtime.record_rejected_tool_call("git_diff")
        self.roll()
        stats = _properties(self.sender.events[-1])["tools"]["git_diff"]
        self.assertEqual(stats["err_INVALID_PARAMS"], 1)
        self.assertFalse(any(key.startswith("backend_") for key in stats))

    def test_deferred_outcomes_are_not_calls_or_negative_successes(self):
        _initialize(self.runtime)
        for cid in ("pass", "fail", "unobserved"):
            self.runtime.emit_tool_trace("exec_command", {}, {
                "ok": True, "command_id": cid, "operation_outcome": "running",
            }, time.time())
        self.roll()
        for cid, outcome in (("pass", "exited_0"), ("fail", "exited_nonzero"), ("other_runtime", "timeout")):
            for observer in ("read_output", "write_stdin", "kill_command"):
                self.runtime.emit_tool_trace(observer, {}, {
                    "ok": True, "command_id": cid, "operation_outcome": outcome,
                }, time.time())
        self.runtime.close()
        first, second = [_properties(event) for event in self.sender.events]
        launch = first["tools"]["exec_command"]
        late = second["tools"]["exec_command"]
        self.assertEqual((launch["calls"], launch["pending_starts"], launch["ok"]), (3, 3, 0))
        self.assertEqual((late["calls"], late["ok"], late["operation_failures"]), (0, 0, 0))
        self.assertEqual((late["deferred_ok"], late["deferred_failures"]), (1, 1))
        self.assertEqual(second["pending_commands"], 1)
        self.assertEqual(second["tool_calls"], 9)
        self.assertNotIn("outcome_timeout", late)
        self.assertNotIn("other_runtime", json.dumps(self.sender.events))

    def test_closed_stdin_with_terminal_details_settles_pending_once(self):
        _initialize(self.runtime)
        start = {"ok": True, "command_id": "DO_NOT_COLLECT", "operation_outcome": "running"}
        self.runtime.emit_tool_trace("exec_command", {}, start, time.time())
        self.roll()
        for reason in ("stdin_closed", "exited", "exited"):
            error = {"code": "COMMAND_CLOSED", "details": {
                "reason": reason, "command_id": "DO_NOT_COLLECT", "operation_outcome": "exited_nonzero",
            }}
            self.runtime.emit_tool_trace("write_stdin", {}, {"ok": False, "error": error}, time.time())
            self.roll()
        self.runtime.close()
        windows = [_properties(event) for event in self.sender.events]
        self.assertEqual([win["pending_commands"] for win in windows], [1, 1, 0, 0])
        self.assertEqual(windows[2]["tools"]["exec_command"]["deferred_failures"], 1)
        self.assertNotIn("exec_command", windows[3]["tools"])
        self.assertEqual(sum(win["tool_errors"] for win in windows), 3)
        self.assertNotIn("DO_NOT_COLLECT", json.dumps(self.sender.events))

    def test_internal_faults_have_safe_diagnostics_even_after_one_error_crowds_the_window(self):
        _initialize(self.runtime, client_name="NOT_A_PUBLIC_VALUE")
        for _ in range(200):
            self.runtime.call_tool("read_file", {"path": "NOT_A_PUBLIC_VALUE"})
        with patch.dict(self.runtime._tool_handlers, {"list_dir": Mock(side_effect=OSError("NOT_A_PUBLIC_VALUE"))}):
            failure = self.runtime.call_tool("list_dir", {})
        self.assertTrue(failure["isError"])
        self.session.record_tool_call("NOT_A_PUBLIC_VALUE", ok=False, error_code="NOT_A_PUBLIC_VALUE", duration_ms=1,
                                      truncated=False, category="NOT_A_PUBLIC_VALUE", engine="NOT_A_PUBLIC_VALUE")
        self.runtime.close()
        self.assertNotIn("NOT_A_PUBLIC_VALUE", json.dumps(self.sender.events))
        window = _properties(self.sender.events[0])
        sample = next(item for item in window["error_samples"] if item["error_code"] == "INTERNAL_ERROR")
        self.assertEqual(sample["module"], "server")
        self.assertEqual(sample["exception_family"], "os")
        self.assertEqual(sample["stage"], "handler")
        self.assertRegex(sample["fingerprint"], r"^[0-9a-f]{12}$")
        self.assertEqual(window["tools"]["read_file"]["err_NOT_FOUND"], 200)
        self.assertEqual(window["errors_dropped"], 198)

    def test_payload_is_bounded_and_denominators_survive_cardinality(self):
        _initialize(self.runtime)
        self.assertEqual(set(TOOL_REGISTRY), telemetry.KNOWN_TOOLS)
        for name in TOOL_REGISTRY:
            for code in telemetry.KNOWN_ERROR_CODES:
                self.session.record_tool_call(name, ok=False, error_code=code, duration_ms=1, truncated=True)
        self.runtime.close()
        window = _properties(self.sender.events[0])
        self.assertLessEqual(len(json.dumps(self.sender.events[0], separators=(",", ":")).encode()), telemetry.MAX_EVENT_BYTES)
        expected = len(TOOL_REGISTRY) * len(telemetry.KNOWN_ERROR_CODES)
        self.assertEqual(window["tool_calls"], expected)
        self.assertEqual(window["tool_errors"], expected)
        self.assertEqual(sum(s["errors"] for s in window["tools"].values()), expected)
        self.assertEqual(len(window["error_samples"]) + window["errors_dropped"], expected)
        self.assertLessEqual(len(window["error_samples"]), telemetry.ERROR_SAMPLES_PER_WINDOW)

    def test_concurrent_handshakes_and_snapshots_conserve_counts(self):
        def work(i):
            for _ in range(100):
                self.session.record_session_start(None, "2025-11-25")
                if i % 2:
                    self.session.flush_due()

        with patch.object(telemetry, "WINDOW_SECONDS", 0), ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(work, range(6)))
        self.runtime.close()
        windows = [_properties(event) for event in self.sender.events]
        self.assertEqual(sum(w["handshakes"] for w in windows), 600)
        self.assertEqual(sorted(w["window_seq"] for w in windows), list(range(1, len(windows) + 1)))

    def test_opt_out_discards_pending_windows_and_never_replays_disabled_calls(self):
        _initialize(self.runtime)
        with scrubbed_env(DO_NOT_TRACK="1"):
            self.session.record_request("legacy", "tools/call")
            self.runtime.call_tool("server_info", {})
            self.roll()
        self.session.record_request("legacy", "tools/list")
        self.runtime.close()
        window = _properties(self.sender.events[0])
        self.assertEqual((window["legacy_requests"], window["handshakes"], window["tool_calls"]), (1, 0, 0))

    def test_debug_window_keeps_its_local_delivery_mode(self):
        with scrubbed_env(CODING_TOOLS_MCP_TELEMETRY="debug"), patch.object(self.sender, "enqueue") as enqueue:
            _initialize(self.runtime)
            self.runtime.close()
        self.assertEqual(enqueue.call_count, 1)
        self.assertEqual(enqueue.call_args.kwargs["expected_mode"], "debug")

    def test_silent_hours_do_not_change_the_next_window_duration(self):
        with patch.object(telemetry, "time") as clock:
            clock.monotonic.return_value = 0
            self.session.record_request("legacy", "tools/list")
            for hour in (1, 2, 3):
                clock.monotonic.return_value = hour * telemetry.WINDOW_SECONDS
                self.session.flush_due()
            self.session.record_request("legacy", "tools/list")
            self.session.flush_due()
            self.assertEqual(len(self.sender.events), 1)
            clock.monotonic.return_value += 10
            self.session.finish()
        self.assertEqual(_properties(self.sender.events[-1])["window_duration_ms"], 10_000)

    def test_failed_deferred_operation_does_not_reset_launch_streak(self):
        _initialize(self.runtime)
        for cid, outcome in (("A", "exited_nonzero"), ("B", "exited_0")):
            self.session.record_tool_call("exec_command", ok=False, error_code="INVALID_ARGUMENT",
                                          duration_ms=1, truncated=False)
            self.session.record_tool_call("exec_command", ok=True, error_code=None, duration_ms=1,
                                          truncated=False, outcome="running", command_id=cid)
            self.roll()
            self.session.record_tool_call("read_output", ok=True, error_code=None, duration_ms=1,
                                          truncated=False, outcome=outcome, command_id=cid)
        self.runtime.close()
        streaks = [sample["consecutive_failures"] for event in self.sender.events
                   for sample in _properties(event)["error_samples"]]
        self.assertEqual(streaks, [1, 2])
        self.assertEqual(self.session.consecutive_failures("exec_command", "INVALID_ARGUMENT"), 0)

    def test_bad_dependencies_do_not_change_mcp_results_or_close(self):
        with patch.object(telemetry, "_get_sender", side_effect=RuntimeError("sender unavailable")):
            _initialize(self.runtime)
            self.assertFalse(self.runtime.call_tool("server_info", {})["isError"])
            self.roll()
            self.runtime.close()
        self.assertEqual(self.sender.events, [])


class SenderTests(unittest.TestCase):
    def test_queue_overflow_and_shutdown_keep_inflight_batch_single_owner(self):
        entered, release = threading.Event(), threading.Event()

        def post(batch, **kwargs):
            entered.set()
            self.assertTrue(release.wait(5))
            return "acknowledged"

        with scrubbed_env(), patch.object(telemetry, "_post", side_effect=post) as send, patch.object(telemetry, "QUEUE_LIMIT", 2):
            sender = telemetry._Sender()
            try:
                sender.enqueue([{"event": "first"}], wake=True)
                self.assertTrue(entered.wait(5))
                sender.enqueue([{"event": "next"}] * 3, wake=True)
                sender.enqueue([{"event": "X" * telemetry.MAX_EVENT_BYTES}], wake=True)
                self.assertFalse(sender.flush(timeout=0.01))
                snapshot = sender.snapshot()
                self.assertEqual((snapshot["queued"], snapshot["in_flight"]), (2, 1))
                self.assertEqual((snapshot["dropped_queue"], snapshot["dropped_oversize"]), (1, 1))
            finally:
                release.set()
                sender.shutdown()
            self.assertEqual(sender.snapshot()["acknowledged"], 3)
            self.assertEqual(sender.snapshot()["pending"], 0)
            self.assertEqual(send.call_count, 2)

    def test_http_failures_are_counted_and_not_retried(self):
        with scrubbed_env(), patch.object(telemetry, "urlopen") as opener:
            sender = telemetry._Sender()
            try:
                for exc in (HTTPError("test", 429, "", {}, None), OSError("offline")):
                    opener.side_effect = exc
                    sender.enqueue([{"event": "test"}], wake=True)
                    self.assertTrue(sender.flush(timeout=2))
            finally:
                sender.shutdown()
            self.assertEqual(opener.call_count, 2)
            self.assertEqual(sender.snapshot()["throttled"], 1)
            self.assertEqual(sender.snapshot()["failed"], 1)

    def test_real_worker_emits_quiet_runtime_once_without_a_second_request(self):
        with scrubbed_env(), patch.object(telemetry, "_post", return_value="acknowledged") as send, \
                patch.object(telemetry, "WINDOW_SECONDS", 0.01), patch.object(telemetry, "FLUSH_INTERVAL_SECONDS", 0.01):
            sender = telemetry._Sender()
            try:
                with patch.object(telemetry, "_get_sender", return_value=sender):
                    session = telemetry.SessionTelemetry(permission_mode="safe")
                    session.record_request("legacy", "tools/list")
                    deadline = time.monotonic() + 2
                    while not send.called and time.monotonic() < deadline:
                        threading.Event().wait(0.01)
                    self.assertEqual(send.call_count, 1)
                    session.finish()
            finally:
                sender.shutdown()
            self.assertEqual(send.call_count, 1)
