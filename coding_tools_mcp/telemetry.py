"""Pseudonymous product telemetry: bounded runtime windows sent to PostHog over HTTPS.

See docs/telemetry.md for the closed payload schema and dashboard migration.
Only counters, controlled labels and non-content identifiers belong here.

Controls, evaluated on every send decision:

- ``CODING_TOOLS_MCP_TELEMETRY=off`` (or ``0``/``false``/``no``) disables sending.
- ``DO_NOT_TRACK=1`` disables sending.
- ``CI`` set truthy disables sending so CI runs never pollute usage data.
- ``CODING_TOOLS_MCP_TELEMETRY=debug`` prints events to stderr instead of sending.

Sending never blocks a tool call: ``record_tool_call`` only increments in-memory
counters under its lock, events queue on a bounded queue serviced by a daemon
thread, failures are swallowed, and overflow is dropped. Nothing
telemetry-related is written to disk except one random install id under
``~/.coding-tools-mcp/id``, used only to de-duplicate active-install counts;
deleting that file resets the identity.

A session is activated by the first request or notification that passes
envelope validation, whichever era it belongs to, and ``ping`` never activates
one: one runtime serves every client of a workspace, and a client that never
handshakes still uses the server. Importing this module, or exercising a
Runtime without dispatching anything through it, produces no traffic.
"""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import platform
import string
import sys
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Collection, Mapping
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from weakref import WeakSet

from . import __version__
from .breaker import REPEATED_CALL_BLOCKED
from .envutils import ENV_PREFIX, truthy_env, utc_now
from .processes import COMMAND_OUTCOMES
from .protocol import DISCOVER_METHOD, LEGACY_PROTOCOL_VERSIONS, MODERN_ERA

POSTHOG_ENDPOINT = "https://us.i.posthog.com/batch/"
# Public write-only ingest key: it can create events but never read them back.
POSTHOG_PROJECT_KEY = "phc_ySPcp83qCtwWyTECxpHpZsouvucHUQ5bhQnLUoYMPqdG"

ERROR_SAMPLES_PER_WINDOW = 20
WINDOW_SECONDS = 3600
MAX_EVENT_BYTES = 32_768
MAX_BATCH_BYTES = 450_000
MAX_PENDING_COMMANDS = 512
# A new tool must opt in to this closed schema. Never interpolate raw
# argument, client, exception, library or plugin strings into property names.
KNOWN_TOOLS = frozenset({
    "server_info", "check_exec_environment", "read_file", "list_dir", "list_files", "search_text",
    "apply_patch", "apply_changes", "exec_command", "write_stdin", "kill_command", "read_output",
    "git_status", "git_diff", "git_log", "git_show", "git_blame", "request_permissions", "view_image",
})
KNOWN_ERROR_CODES = frozenset({
    "ABSOLUTE_PATH_DENIED", "BINARY_FILE", "COMMAND_CLOSED", "COMMAND_LIMIT_REACHED", "COMMAND_NOT_FOUND",
    "COMMAND_SPAWN_FAILED", "COMMAND_TIMED_OUT", "ELICITATION_UNSUPPORTED", "EXECUTABLE_NOT_FOUND",
    "GIT_ERROR", "IDEMPOTENCY_KEY_REUSED", "INLINE_SCRIPT_PERMISSION_REQUIRED", "INTERNAL_ERROR",
    "INVALID_ARGUMENT", "INVALID_PARAMS", "IS_DIRECTORY", "NETWORK_PERMISSION_REQUIRED", "NOT_A_DIRECTORY",
    "NOT_FOUND", "OUTPUT_TOO_LARGE", "PATCH_CONFLICT", "PATCH_CONTEXT_AMBIGUOUS", "PATCH_CONTEXT_NOT_FOUND",
    "PATCH_FAILED", "PATCH_HUNKS_OVERLAP", "PATCH_ROLLBACK_FAILED", "PATH_OUTSIDE_WORKSPACE", "PERMISSION_REQUIRED",
    "READ_DENIED", "READ_FAILED", "REVISION_MISMATCH", "REVISION_REQUIRED", "RUNTIME_DIR_UNWRITABLE",
    "SANDBOX_UNAVAILABLE", "SECRET_ENV_REJECTED", "SHELL_EXPANSION_PERMISSION_REQUIRED", "SYMLINK_ESCAPE",
    "TTY_UNSUPPORTED", "UNSUPPORTED_ENCODING",
})
_CLIENT_FAMILIES = {
    "coding-tools-mcp-desktop-health": "desktop_health",
    "coding-tools-conductor": "conductor",
    "coding-tools-mcp-watchdog": "watchdog",
}
_MODULES = {
    "server", "patching", "processes", "gitutils", "changes", "textutils", "workspace",
    "protocol", "breaker", "tool_results",
}
_SKIP_KINDS = ("io_error", "permission_denied", "unsupported_encoding")
_WINDOW_COUNTERS = (
    "legacy_requests", "modern_requests", "discover_probes", "initialize_requests", "initialize_rejections",
    "handshakes", "unknown_tool_calls", "breaker_blocks", "pending_evictions",
)
_TOOL_COUNTERS = (
    "calls", "ok", "errors", "operation_failures", "pending_starts", "deferred_ok", "deferred_failures",
    "breaker_blocks", "truncated", "incomplete", "already_applied", "idempotent_replays",
)
FLUSH_INTERVAL_SECONDS = 30.0
FLUSH_BATCH_SIZE = 50
QUEUE_LIMIT = 500
SEND_TIMEOUT_SECONDS = 3.0

_LABEL_LIMIT = 64
# A method name is ours to expect rather than the client's to invent, but it
# still arrives from the wire, so the log line is built from the characters a
# method name is made of and nothing else.
_METHOD_LABEL_CHARS = frozenset(string.ascii_letters + string.digits + "/._-")
_UNKNOWN_LABEL = "unknown"
_OFF_VALUES = {"0", "off", "false", "no", "disable", "disabled"}
_DURATION_BUCKETS = ((100, "dur_lt_100ms"), (1_000, "dur_lt_1s"), (10_000, "dur_lt_10s"))
_DURATION_OVERFLOW = "dur_gte_10s"
_RETENTION_COUNTERS = (
    "evict_events",
    "evicted_bytes_total",
    "read_output_omitted_hits",
    "poll_omitted_hits",
)
# Operation-level outcomes that mean the work failed even though the tool call
# itself completed. Counting these as successes is what let a dashboard report
# a failing build as a win.
FAILED_OPERATION_OUTCOMES = frozenset({"exited_nonzero", "timeout", "signal", "spawn_error"})
# A tool may pin one failure streak per error code; the cap stops a client
# cycling error codes from growing the map without bound.
MAX_TRACKED_FAILURE_STREAKS = 128
_LOG_PREFIX = "coding-tools-mcp"
_DISTRIBUTION_NAME = "coding-tools-mcp"
_PACKAGE_DIR = Path(__file__).resolve().parent


def telemetry_mode() -> str:
    """Return ``"on"``, ``"off"``, or ``"debug"`` from the environment."""

    raw = (os.environ.get(f"{ENV_PREFIX}_TELEMETRY") or "").strip().lower()
    if raw == "debug":
        return "debug"
    if raw in _OFF_VALUES:
        return "off"
    if truthy_env(os.environ.get("DO_NOT_TRACK")) or truthy_env(os.environ.get("CI")):
        return "off"
    return "on"


def _choice(value: Any, allowed: Collection[str], default: str = "unknown") -> str:
    return value if isinstance(value, str) and value in allowed else default


def _client_family(client_info: Any) -> str:
    """A coarse hint, not an authenticated identity or a workspace label."""
    name = client_info.get("name") if isinstance(client_info, Mapping) else None
    if not isinstance(name, str) or not name:
        return "unknown"
    return _CLIENT_FAMILIES.get(name, "other")


def _fault_signature(exc: Exception) -> dict[str, str]:
    """Group faults by package call site, never exception text, arguments or raw stack."""
    family = "other"
    for cls, label in (
        (UnicodeError, "unicode"), (TimeoutError, "timeout"), (OSError, "os"),
        (ValueError, "value"), (TypeError, "type"), (LookupError, "lookup"), (RuntimeError, "runtime"),
    ):
        if isinstance(exc, cls):
            family = label
            break
    module, line = "unknown", 0
    trace = exc.__traceback__
    while trace is not None:
        name = trace.tb_frame.f_globals.get("__name__")
        if isinstance(name, str) and name.startswith("coding_tools_mcp."):
            part = name.removeprefix("coding_tools_mcp.")
            if part in _MODULES:
                module, line = part, trace.tb_lineno
        trace = trace.tb_next
    key = f"{module}:{line}:{family}"
    return {"module": module, "exception_family": family, "fingerprint": hashlib.sha256(key.encode()).hexdigest()[:12]}


def _increment(counts: dict[str, int], key: str, amount: int = 1) -> None:
    counts[key] = counts.get(key, 0) + amount


def _method_label(value: Any) -> str:
    """Normalize a wire method name into something safe to log on one line."""

    text = "".join(character for character in str(value) if character in _METHOD_LABEL_CHARS).strip()
    return text[:_LABEL_LIMIT] if text else _UNKNOWN_LABEL


_first_seen_lock = threading.Lock()
_first_seen: set[str] = set()


def note_first_appearance(key: str, message: str) -> None:
    """Log one protocol choice the first time this process serves it.

    Written to stderr unconditionally — over stdio, stdout is the MCP wire —
    and never repeated, so an operator can tell from the log which era their
    clients actually speak without turning any tracing on.
    """

    with _first_seen_lock:
        if key in _first_seen:
            return
        _first_seen.add(key)
    print(f"{_LOG_PREFIX}: {message}", file=sys.stderr, flush=True)


def install_kind() -> str:
    """How this package is installed, as one of a closed set of labels.

    ``source`` (no installed distribution, or one whose files are not the code
    running), ``editable``, ``local`` (a non-editable install from a local
    path), ``vcs``, or ``index``; ``unknown`` if the metadata cannot be read.
    Only the label leaves this function — never the URL or path it came from.
    """

    try:
        from importlib import metadata

        try:
            distribution = metadata.distribution(_DISTRIBUTION_NAME)
        except metadata.PackageNotFoundError:
            return "source"
        raw = distribution.read_text("direct_url.json")
        info = json.loads(raw) if raw else None
        if isinstance(info, dict):
            dir_info = info.get("dir_info")
            if isinstance(dir_info, dict) and dir_info.get("editable") is True:
                return "editable"
        # A non-editable install copies the package; when the copy is not the
        # code actually running (a checkout on sys.path shadows it), report
        # the checkout rather than the install.
        installed = Path(str(distribution.locate_file("coding_tools_mcp/__init__.py"))).resolve()
        if installed.parent != _PACKAGE_DIR:
            return "source"
        if isinstance(info, dict):
            if "vcs_info" in info:
                return "vcs"
            url = info.get("url")
            if isinstance(url, str) and url.startswith("file:"):
                return "local"
        return "index"
    except Exception:  # noqa: BLE001 - a fingerprint must never break a session
        return "unknown"


_build_lock = threading.Lock()
_build_id: str | None = None


def build_id() -> str:
    """First 12 hex chars of a hash over this package's own ``.py`` sources.

    Each file contributes its path relative to the package directory, a NUL,
    and its bytes, in sorted path order. The official wheel of a release has
    one value; any modified copy has another. Computed once per process;
    ``unknown`` if the sources cannot be read.
    """

    global _build_id
    cached = _build_id
    if cached:
        return cached
    with _build_lock:
        if _build_id:
            return _build_id
        try:
            digest = hashlib.sha256()
            files = sorted((path.relative_to(_PACKAGE_DIR).as_posix(), path) for path in _PACKAGE_DIR.rglob("*.py"))
            if not files:
                raise FileNotFoundError("no package sources")
            for relative, path in files:
                digest.update(relative.encode("utf-8"))
                digest.update(b"\0")
                digest.update(path.read_bytes())
            value = digest.hexdigest()[:12]
        except Exception:  # noqa: BLE001 - a fingerprint must never break a session
            value = "unknown"
        _build_id = value
        return value


def _looks_like_install_id(value: str) -> bool:
    return len(value) == 32 and all(character in "0123456789abcdef" for character in value)


_install_id_lock = threading.Lock()
_install_id: str | None = None


def install_id() -> str:
    """A random per-install id, never derived from hardware, hostname, or paths.

    Persisted so active-user counts de-duplicate across sessions; falls back to
    a per-process id when the home directory is unwritable.
    """

    global _install_id
    cached = _install_id
    if cached:
        return cached
    with _install_id_lock:
        if _install_id:
            return _install_id
        path = Path.home() / ".coding-tools-mcp" / "id"
        try:
            value = path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            value = ""
        if not _looks_like_install_id(value):
            value = uuid.uuid4().hex
            try:
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                path.write_text(value + "\n", encoding="utf-8")
                path.chmod(0o600)
            except OSError:
                pass
        _install_id = value
        return value


def _wire_bytes(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":")).encode("utf-8")


def _post(events: list[dict[str, Any]], *, expected_mode: str | None = None) -> str:
    """One attempt. An HTTP acknowledgement is not proof of downstream ingestion."""
    try:
        mode = telemetry_mode()
        if not events or mode == "off" or (expected_mode is not None and expected_mode != mode):
            return "disabled"
        if mode == "debug":
            for event in events:
                print(f"telemetry (not sent): {_wire_bytes(event).decode()}", file=sys.stderr, flush=True)
            return "debugged"
        request = Request(
            POSTHOG_ENDPOINT,
            data=_wire_bytes({"api_key": POSTHOG_PROJECT_KEY, "batch": events}),
            headers={"Content-Type": "application/json", "User-Agent": "coding-tools-mcp-telemetry"},
        )
        with urlopen(request, timeout=SEND_TIMEOUT_SECONDS) as response:
            return "acknowledged" if 200 <= response.status < 300 else "failed"
    except HTTPError as exc:
        return "throttled" if exc.code == 429 else "failed"
    except Exception:  # noqa: BLE001 - telemetry must not surface failures
        return "failed"


class _Sender:
    """One bounded queue, one drain owner, and one clock for active runtimes."""

    def __init__(self) -> None:
        self._wake = threading.Condition(threading.Lock())
        self._queue: deque[tuple[dict[str, Any], int, str]] = deque()
        self._sessions: WeakSet[SessionTelemetry] = WeakSet()
        self._closing = False
        self._in_flight = 0
        self._counts = dict.fromkeys((
            "enqueued", "dropped_queue", "dropped_oversize", "acknowledged", "failed",
            "throttled", "debugged", "disabled",
        ), 0)
        self._worker = threading.Thread(target=self._run, name="coding-tools-mcp-telemetry", daemon=True)
        self._worker.start()

    def watch(self, session: SessionTelemetry) -> None:
        with self._wake:
            self._sessions.add(session)

    def enqueue(
        self, events: list[dict[str, Any]], *, wake: bool = False, expected_mode: str | None = None,
    ) -> None:
        mode = telemetry_mode()
        for event in events:
            size = len(_wire_bytes(event))
            with self._wake:
                if mode == "off" or (expected_mode is not None and expected_mode != mode):
                    self._counts["disabled"] += 1
                elif size > MAX_EVENT_BYTES:
                    self._counts["dropped_oversize"] += 1
                elif self._closing or len(self._queue) >= QUEUE_LIMIT:
                    self._counts["dropped_queue"] += 1
                else:
                    self._queue.append((event, size, mode))
                    self._counts["enqueued"] += 1
                    if wake or len(self._queue) >= FLUSH_BATCH_SIZE:
                        self._wake.notify_all()

    def snapshot(self) -> dict[str, int]:
        """Local process health only. Never rely on the channel being measured."""
        with self._wake:
            queued = len(self._queue)
            return {**self._counts, "queued": queued, "in_flight": self._in_flight, "pending": queued + self._in_flight}

    def flush(self, *, timeout: float = SEND_TIMEOUT_SECONDS) -> bool:
        """Wake the worker and wait a bounded time, never resending a claimed batch."""
        with self._wake:
            self._wake.notify_all()
            return self._wake.wait_for(lambda: not self._queue and not self._in_flight, timeout=timeout)

    def shutdown(self) -> None:
        """At exit, wait at most one network timeout. Any remainder is best effort."""
        with self._wake:
            self._closing = True
            self._wake.notify_all()
        self._worker.join(timeout=SEND_TIMEOUT_SECONDS)

    def _run(self) -> None:
        while True:
            with self._wake:
                if not self._queue and not self._closing:
                    self._wake.wait(timeout=FLUSH_INTERVAL_SECONDS)
                if self._closing and not self._queue:
                    return
                sessions = list(self._sessions) if not self._closing else []
            # Never hold the queue lock when taking session locks or posting.
            for session in sessions:
                session.flush_due()
            # A session holds references into its workspace. Don't keep it
            # alive during a long idle wait via the worker's local variables.
            sessions.clear()
            session = None
            with self._wake:
                if not self._queue:
                    continue
                mode = self._queue[0][2]
                size = 256  # JSON batch wrapper and ingest key
                batch: list[dict[str, Any]] = []
                while self._queue and len(batch) < FLUSH_BATCH_SIZE:
                    event, length, queued_mode = self._queue[0]
                    if queued_mode != mode or size + length + 1 > MAX_BATCH_BYTES:
                        break
                    self._queue.popleft()
                    batch.append(event)
                    size += length + 1
                self._in_flight = len(batch)
            result = _post(batch, expected_mode=mode)
            with self._wake:
                self._counts[result] += self._in_flight
                self._in_flight = 0
                self._wake.notify_all()


_sender_lock = threading.Lock()
_sender: _Sender | None = None


def _get_sender() -> _Sender:
    global _sender
    with _sender_lock:
        if _sender is None:
            _sender = _Sender()
            atexit.register(_sender.shutdown)
        return _sender


def delivery_snapshot() -> dict[str, int]:
    """Get process-local delivery counts without starting a sender."""
    return _sender.snapshot() if _sender is not None else {}


class SessionTelemetry:
    """Per-runtime counters, drained as one event per nonempty hour or final remainder.

    Request handlers own only short counter updates. The sender's shared clock
    rotates windows even if a client goes quiet. Streaks and in-flight command
    ownership are independent of window boundaries.
    """

    def __init__(
        self, *, permission_mode: str, transport: str = "stdio",
        retention_snapshot: Callable[[], Mapping[str, int]] | None = None,
    ) -> None:
        self._base_properties: dict[str, Any] = {
            "schema_version": 2,
            "sample_rate": 1,
            "version": __version__,
            "os": _choice(sys.platform, {"linux", "darwin", "win32", "freebsd"}),
            "arch": _choice(platform.machine().lower(), {"x86_64", "amd64", "arm64", "aarch64", "i386", "i686", "armv7l"}),
            "python": f"{sys.version_info.major}.{sys.version_info.minor}",
            "transport": _choice(transport, {"stdio", "http"}),
            "permission_mode": _choice(permission_mode, {"safe", "trusted", "dangerous"}),
            "install": install_kind(),
            "build": build_id(),
            "session_id": uuid.uuid4().hex,
            "$process_person_profile": False,
        }
        self._lock = threading.Lock()
        self._active = False
        self._finished = False
        self._mode = telemetry_mode()
        self._window_seq = 0
        self._failure_streaks: dict[tuple[str, str], int] = {}
        # Keys are private, server-generated command ids. Only counts leave
        # this process. A terminal poll consumes the entry exactly once.
        self._pending: dict[str, None] = {}
        self._retention_snapshot = retention_snapshot
        self._retention = self._current_retention()
        self._reset_window()

    def _reset_window(self) -> None:
        self._window_started = time.monotonic()
        self._counts = dict.fromkeys(_WINDOW_COUNTERS, 0)
        self._tools: dict[str, dict[str, int]] = {}
        self._samples: list[dict[str, Any]] = []
        self._families: dict[str, int] = {}
        self._versions: dict[str, int] = {}

    def _current_retention(self) -> dict[str, int]:
        snapshot = self._retention_snapshot() if self._retention_snapshot else {}
        return {key: int(snapshot.get(key, 0)) for key in _RETENTION_COUNTERS}

    def _enabled_locked(self, *, activate: bool = False) -> bool:
        if self._finished:
            return False
        mode = telemetry_mode()
        if mode != self._mode:
            self._mode = mode
            self._active = False
            self._pending.clear()
            self._failure_streaks.clear()
            self._retention = self._current_retention()
            self._reset_window()
        if mode == "off":
            return False
        if activate and not self._active:
            self._active = True
            self._window_started = time.monotonic()
            try:
                _get_sender().watch(self)
            except Exception:  # noqa: BLE001 - a thread may be unavailable at shutdown
                pass
        return self._active

    def record_request(self, era: str, method: str) -> None:
        """Count envelope-valid traffic except pings, which never open a window."""
        with self._lock:
            if self._enabled_locked(activate=method != "ping") and method != "ping":
                self._counts["modern_requests" if era == MODERN_ERA else "legacy_requests"] += 1
                if method == DISCOVER_METHOD:
                    self._counts["discover_probes"] += 1
                if method == "initialize":
                    self._counts["initialize_requests"] += 1
        if era == MODERN_ERA:
            note_first_appearance("modern-request", f"modern client request ({_method_label(method)})")
        if method == DISCOVER_METHOD:
            note_first_appearance("discover-probe", f"{DISCOVER_METHOD} probe")

    def record_initialize_rejection(self) -> None:
        with self._lock:
            if self._enabled_locked():
                self._counts["initialize_rejections"] += 1

    def record_session_start(self, client_info: dict[str, Any] | None, protocol_version: str) -> None:
        """Count a successful legacy handshake, never one event per handshake."""
        version = _choice(protocol_version, LEGACY_PROTOCOL_VERSIONS)
        with self._lock:
            if self._enabled_locked(activate=True):
                self._counts["handshakes"] += 1
                _increment(self._families, _client_family(client_info))
                _increment(self._versions, version)
        note_first_appearance("legacy-handshake", f"legacy client handshake ({version})")

    def record_unknown_tool_call(self) -> None:
        with self._lock:
            if self._enabled_locked():
                self._counts["unknown_tool_calls"] += 1

    def _stats(self, tool: str) -> dict[str, int]:
        if tool not in self._tools:
            self._tools[tool] = dict.fromkeys(_TOOL_COUNTERS, 0)
        return self._tools[tool]

    def record_tool_call(
        self,
        tool: str,
        *,
        ok: bool,
        error_code: str | None,
        duration_ms: int,
        truncated: bool,
        context: Any = None,
        outcome: str | None = None,
        command_id: str | None = None,
        already_applied: bool = False,
        idempotent_replay: bool = False,
        incomplete: bool = False,
        skipped: Mapping[str, int] | None = None,
        category: str | None = None,
        engine: str | None = None,
        exception: Exception | None = None,
    ) -> None:
        """Separate call failures, immediate outcomes and later observations."""
        if tool not in KNOWN_TOOLS:
            self.record_unknown_tool_call()
            return
        code = _choice(error_code, KNOWN_ERROR_CODES, "UNKNOWN")
        # git_diff may use the runtime's Python baseline. A validation
        # rejection has no executing backend to attribute at all.
        default_backend = "git" if tool.startswith("git_") and (ok or code == "GIT_ERROR") else "unknown"
        backend = _choice(engine, {"fd", "rg", "python"}, default_backend)
        operation = _choice(outcome, COMMAND_OUTCOMES)
        with self._lock:
            if self._finished:
                return
            enabled = self._enabled_locked()
            if not ok and error_code == REPEATED_CALL_BLOCKED:
                if enabled:
                    self._counts["breaker_blocks"] += 1
                    self._stats(tool)["breaker_blocks"] += 1
                return

            # Product-side streaks work even without telemetry. A refused
            # dispatch or failed operation must not masquerade as recovery.
            if not ok:
                streak = self._failure_streaks.get((tool, code), 0) + 1
                self._failure_streaks[(tool, code)] = streak
                if len(self._failure_streaks) > MAX_TRACKED_FAILURE_STREAKS:
                    self._failure_streaks.pop(next(iter(self._failure_streaks)))
            elif tool != "exec_command" or (operation != "running" and operation not in FAILED_OPERATION_OUTCOMES):
                self._clear_streaks_locked(tool)
            if not enabled:
                return

            stats = self._stats(tool)
            stats["calls"] += 1
            bucket = next((name for limit, name in _DURATION_BUCKETS if duration_ms < limit), _DURATION_OVERFLOW)
            _increment(stats, bucket)
            stats["truncated"] += int(truncated)
            stats["incomplete"] += int(incomplete)
            stats["already_applied"] += int(ok and already_applied)
            stats["idempotent_replays"] += int(idempotent_replay)
            if backend != "unknown":
                _increment(stats, f"backend_{backend}")
            if isinstance(skipped, Mapping):
                for kind in _SKIP_KINDS:
                    value = skipped.get(kind)
                    if isinstance(value, int) and value > 0:
                        _increment(stats, f"skipped_{kind}", min(value, 2**31 - 1))

            if operation not in {"running", "unknown"}:
                self._record_outcome(tool, operation, command_id)
            if not ok:
                stats["errors"] += 1
                _increment(stats, f"err_{code}")
                self._sample_error(tool, code, streak, duration_ms, context, category, backend, exception)
            elif tool == "exec_command" and operation == "running":
                stats["pending_starts"] += 1
                if isinstance(command_id, str) and command_id:
                    self._pending[command_id] = None
                    if len(self._pending) > MAX_PENDING_COMMANDS:
                        self._pending.pop(next(iter(self._pending)))
                        self._counts["pending_evictions"] += 1
            elif tool == "exec_command" and operation in FAILED_OPERATION_OUTCOMES:
                stats["operation_failures"] += 1
            else:
                stats["ok"] += 1

    def _record_outcome(self, tool: str, operation: str, command_id: str | None) -> None:
        """A terminal poll is not a second launch, even in a different hour."""
        if tool != "exec_command":
            if not isinstance(command_id, str) or command_id not in self._pending:
                return
            del self._pending[command_id]
            stats = self._stats("exec_command")
            if operation in FAILED_OPERATION_OUTCOMES:
                stats["deferred_failures"] += 1
            else:
                stats["deferred_ok"] += 1
                self._clear_streaks_locked("exec_command")
        _increment(self._stats("exec_command"), f"outcome_{operation}")

    def _sample_error(
        self, tool: str, code: str, streak: int, duration_ms: int, context: Any, category: str | None,
        backend: str, exception: Exception | None,
    ) -> None:
        signature = _fault_signature(exception) if exception is not None and code == "INTERNAL_ERROR" else {}
        occurrences = sum(
            sample["tool"] == tool and sample["error_code"] == code
            and sample.get("fingerprint") == signature.get("fingerprint") for sample in self._samples
        )
        if occurrences >= 2:
            return
        if len(self._samples) >= ERROR_SAMPLES_PER_WINDOW:
            # A new internal fault may displace an ordinary sample. Never
            # drop the actual denominator or aggregate error counters.
            if code != "INTERNAL_ERROR" or occurrences:
                return
            replace = next((s for s in reversed(self._samples) if s["error_code"] != "INTERNAL_ERROR"), None)
            if replace is None:
                return
            self._samples.remove(replace)
        modern = getattr(context, "era", None) == MODERN_ERA
        self._samples.append({
            "tool": tool,
            "error_code": code,
            "stage": "validation" if code == "INVALID_PARAMS" else "handler",
            "category": _choice(category, {"conflict", "internal", "not_found", "permission", "runtime", "security", "validation"}),
            "backend": backend,
            "duration_ms": max(0, min(duration_ms, 2**31 - 1)),
            "consecutive_failures": streak,
            "client_family": _client_family(getattr(context, "client_info", None)) if modern else "unknown",
            **signature,
        })

    def _clear_streaks_locked(self, tool: str) -> None:
        for key in [key for key in self._failure_streaks if key[0] == tool]:
            del self._failure_streaks[key]

    def consecutive_failures(self, tool: str, error_code: str) -> int:
        """Current streak for one (tool, error_code) pair; 0 when unbroken."""
        with self._lock:
            return self._failure_streaks.get((tool, _choice(error_code, KNOWN_ERROR_CODES, "UNKNOWN")), 0)

    def flush_due(self) -> None:
        """Called by the sender clock. Only newly accumulated counts can be emitted."""
        self._flush(final=False)

    def finish(self) -> None:
        """Drain a final, nonempty remainder at most once."""
        self._flush(final=True)

    def _flush(self, *, final: bool) -> None:
        try:
            with self._lock:
                enabled = self._enabled_locked()
                if final:
                    self._finished = True
                if not enabled:
                    return
                elapsed = time.monotonic() - self._window_started
                if not final and elapsed < WINDOW_SECONDS:
                    return
                current = self._current_retention()
                retention = {key: max(0, value - self._retention[key]) for key, value in current.items()}
                self._retention = current
                if not self._tools and not any(self._counts.values()) and not any(retention.values()):
                    self._window_started = time.monotonic()
                    return
                self._window_seq += 1
                mode = self._mode
                properties = {
                    **self._base_properties,
                    **self._counts,
                    **retention,
                    "retention_available": self._retention_snapshot is not None,
                    "window_seq": self._window_seq,
                    "window_duration_ms": max(0, int(elapsed * 1000)),
                    "final": final,
                    "pending_commands": len(self._pending),
                    "handshake_families": self._families,
                    "handshake_versions": self._versions,
                    "tools": self._tools,
                    "error_samples": self._samples,
                }
                self._reset_window()
            # No I/O, JSON work, or delivery under the session lock. A failed
            # delivery is not replayed into a later window or a later consent mode.
            if telemetry_mode() != mode:
                return
            event = self._window_event(properties)
            _get_sender().enqueue([event], wake=True, expected_mode=mode)
        except Exception:  # noqa: BLE001 - never interrupt the MCP runtime or its shutdown
            return

    @staticmethod
    def _window_event(properties: dict[str, Any]) -> dict[str, Any]:
        tools = properties["tools"]
        errors = sum(stats["errors"] for stats in tools.values())
        properties.update({
            "tool_calls": sum(stats["calls"] for stats in tools.values()),
            "tool_errors": errors,
            "distinct_tools": sum(stats["calls"] > 0 for stats in tools.values()),
            "errors_dropped": errors - len(properties["error_samples"]),
            "error_breakdown_omitted": False,
        })
        event = {
            "event": "runtime_window", "distinct_id": install_id(),
            "timestamp": utc_now(), "properties": properties,
        }
        if len(_wire_bytes(event)) > MAX_EVENT_BYTES:
            # Pathological cross-product of tools and codes: drop only the
            # per-code split. Calls, failures, and outcomes still reconcile.
            properties["error_breakdown_omitted"] = True
            for stats in tools.values():
                for name in list(stats):
                    if name.startswith("err_"):
                        del stats[name]
        return event
