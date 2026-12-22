# Telemetry

Coding Tools MCP uses pseudonymous product telemetry to count active installs
and diagnose tool failures. It is on by default. Disabling it does not change
the tools, permission checks or command watchdog.

## Controls

Set the environment for **the server process**:

```bash
export CODING_TOOLS_MCP_TELEMETRY=off   # also accepts 0 / false / no
# or
export DO_NOT_TRACK=1
```

A truthy `CI` also disables uploads. The Makefile, local benchmark, dogfood,
agent-eval and test harnesses default to off. Set
`CODING_TOOLS_MCP_TELEMETRY=debug` to print the payload to stderr **instead**
of sending it. Debug is local even with CI or Do Not Track set. It may still
create an install id. Off creates no sender or install id.

Clear `~/.coding-tools-mcp/id` and restart to reset the random install id.
The id is unrelated to hardware or usernames; an unwritable home falls back
to an in-memory id. Installs are not people. Multiple users may share one
installation, and a single user may have several.

## Wire format (schema 2)

There is one event, `runtime_window`, per **nonempty** hour of a runtime,
plus a nonempty remainder on close. The shared sender checks the monotonic
clock about every 30 seconds, not at fixed local clock hours. Counters are
deltas, not cumulative snapshots; sum them, do not difference them. A
runtime is one workspace server, not a conversation, client or human.
A process with only pings or no valid requests sends nothing. A client
without a legacy handshake is counted too.

For example, a long-lived process handling 2,000 successful initializations
in one short window used to produce 2,002 events (start, handshakes and
end) even without any tool calls. It now produces **one** event containing
`handshakes` = 2,000. This is not a limit on requests, new processes,
installations or older releases. A process restarted for every probe can
still emit one window per restart. No ingest filter is installed by this code.

Envelope: event name, random install `distinct_id`, UTC `timestamp`
(when the window closed) and these properties:

| Properties | Meaning |
|---|---|
| `schema_version`, `sample_rate` | 2 and 1. Counters are unsampled; delivery is best effort. |
| `session_id`, `window_seq`, `window_duration_ms`, `final` | Random runtime id, sequence starting at 1, elapsed wall duration by monotonic clock (including idle time within a window; silent hours roll over), whether this is the final remainder. Deduplicate by id + sequence. No empty final event; missing final does not imply a crash. |
| `version`, `build`, `install` | Package version, 12 hex digits of the package-source fingerprint or `unknown`, installation category: `index`, `editable`, `local`, `vcs`, `source`, `unknown`. A fingerprint is diagnostic, **not** attestation. |
| `os`, `arch`, `python`, `transport`, `permission_mode`, `$process_person_profile` | Platform and CPU families, Python major.minor, transport, permission mode, false (no person profile requested). |
| `legacy_requests`, `modern_requests`, `discover_probes`, `initialize_requests`, `initialize_rejections` | Requests and notifications after envelope and params-object validation, excluding ping. Discover and initialize are subsets. Rejections are handshake validation errors; dispatch can straddle a window boundary. |
| `handshakes`, `handshake_families`, `handshake_versions` | Successful legacy initializations, by claimed client family and by negotiated protocol. Exact known names map to `desktop_health`, `conductor`, `watchdog`; everything else is `other` or `unknown`. These labels do not establish provenance. |
| `tool_calls`, `tool_errors`, `distinct_tools`, `unknown_tool_calls`, `breaker_blocks` | Known attempted calls, their errors, number of distinct attempted tools, unknown names (count only) and pre-handler breaker refusals. Last two are outside the calls and errors denominator. Do not sum distinct counts to get unique tools. |
| `tools`, `error_samples`, `errors_dropped`, `error_breakdown_omitted` | Per-tool counters and bounded examples below. Dropped means missing **examples**, not missing totals. The omission flag means per-code counts were omitted for the byte budget. |
| `pending_commands`, `pending_evictions` | Unresolved command count at snapshot (a gauge, **not** additive), and unresolved entries aged out of the 512-entry in-memory accounting ledger. Neither implies failure. |
| `retention_available`, `evict_events`, `evicted_bytes_total`, `read_output_omitted_hits`, `poll_omitted_hits` | Retained-output losses and attempts to recover dropped bytes. When an embedder supplies a shared command manager these totals are unavailable rather than duplicated across runtimes. |

### Per-tool counters

Each key of `tools` is a registered server tool. Zero-valued sparse
breakdowns need not appear.

* `calls` = `ok` + `errors` + `operation_failures` + `pending_starts`.
  A known tool rejected before execution with JSON-RPC invalid params is
  one call and one `err_INVALID_PARAMS`. A missing file may yield
  `err_NOT_FOUND`; a process that starts then exits nonzero is instead a
  failed operation. A spawn error counts only as a call error. A successful
  request to stop a command is not a failure.
* A background launch initially increments `pending_starts`, **not** `ok`.
  Its first observed terminal result adds one `deferred_ok` or
  `deferred_failures` to the launch tool, possibly in a later window with
  zero launches. The observing poll is still a separate call. Terminal
  `outcome_*` counts include both immediate and deferred outcomes; do not
  add them again. For observed command failure totals add
  `operation_failures` and `deferred_failures`. A command never observed
  finishing remains unknown; do not interpret a single hour's outcomes as a
  cohort of launches in that hour.
* `already_applied`, `idempotent_replays`, `breaker_blocks`,
  `truncated` and `incomplete` are separate counters. Available engines
  yield `backend_git`, `backend_python`, `backend_rg` or `backend_fd`.
  A non-repository `git_diff` uses the Python baseline, not Git. Calls
  rejected before dispatch do not count toward an engine.
  Omitted reads use `skipped_io_error`, `skipped_permission_denied` and
  `skipped_unsupported_encoding`. Duration buckets are `dur_lt_100ms`,
  `dur_lt_1s`, `dur_lt_10s`, `dur_gte_10s` (mutually exclusive).

### Error examples

A deterministic diagnostic cap (max 20 per window, up to two examples
per tool/code/fingerprint) keeps a repeating error from crowding out
new faults. A new internal fault may displace a noninternal example.
These are **not** random samples. Estimate rates from counters, never
by multiplying the number of examples. Each example has `tool`,
`error_code`, `category`, `stage`, `backend`, `duration_ms`,
`consecutive_failures` and `client_family`. Streaks track one tool and
error code within a runtime, not an individual user's recovery. A pending
launch is not a recovered operation. Only a modern request can name
its own family; other clients' handshakes are never attributed to a call.
For internal exceptions, `module`, `exception_family` and `fingerprint`
group a controlled module, source line and exception family into a short
hash. No exception text, raw stack, locals or arbitrary class names.

## Dashboard migration

Keep legacy and v2 queries separate. For v2, deduplicate on
`(session_id, window_seq)` before aggregation. Group by the reporting day,
build and transport. A short example for an already deduplicated event set:

```sql
SELECT toDate(timestamp) AS day,
       uniqExactIf(distinct_id, toInt64(properties.tool_calls) > 0) AS active_installs,
       sum(toInt64(properties.tool_errors)) / nullIf(sum(toInt64(properties.tool_calls)), 0) AS call_error_rate,
       count() AS event_volume
FROM events
WHERE event = 'runtime_window' AND toInt64(properties.schema_version) = 2
GROUP BY day
ORDER BY day
```

For older clients, `session_start` and `session_end` count runtime lifecycle
events, `handshake` is per successful initialization, `tool_summary` holds
the ordinary call denominators, and `tool_error` is capped. Do not add
legacy session totals to the matching tool totals. For v0.5.0 summaries
that counted pre-handler refusals as executions, subtract
`err_REPEATED_CALL_BLOCKED` from **both** errors and calls before comparing
execution error rates. Do not subtract separate `breaker_blocks` counters
or repeated failures that actually ran. Union distinct install identifiers before counting across versions. Expect shifts at day boundaries:
windows report observation time, not individual execution timestamps.
Inspect event volume separately from calls and handshakes. Missing coverage
or ingest outages are not zero failures.

## Privacy and delivery

The HTTPS batch destination is PostHog (`us.i.posthog.com`). The client
does not add raw IPs, paths, command lines, inputs, outputs, source,
repositories, usernames, free-form client names or client versions. A
network service still sees the connection address and may enrich events
according to its own settings. No server-side configuration is changed.

One daemon sends at most 50 events and 450,000 bytes per batch, using a
3-second request timeout. Each event is capped at 32,768 bytes. Queue
capacity is 500; overflow, oversize events and failed posts are not retried
or persisted. Shutdown waits at most one network timeout for the sender.
Abrupt exits can lose in-memory windows. `telemetry.delivery_snapshot()`
is process-local, not uploaded. Inspect queued, in-flight, acknowledged,
failed, rate-limited, debugged, disabled and dropped counts there. An HTTP
acknowledgement is not proof of downstream retention; check ingest and quota
health separately.

## First-appearance server log

Independent of telemetry, the server may note each protocol choice once
on stderr, never stdout. No event is sent for those local log lines.
