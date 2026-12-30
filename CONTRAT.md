# Common contract of the bus implementations

🇬🇧 English · 🇫🇷 [Français](CONTRAT.fr.md)

The bus may have several implementations — Python, and a native Rust
client and MCP server (see [the study](docs/AMELIORATIONS-2026-11-04-client-rust.md))
— writing **the same database** at the same time. This document states
what they must agree on: byte for byte for what is stored, in meaning
for what is returned. The Python implementation is the reference; when
in doubt its behaviour prevails, and the gap is fixed here.

**Change rule.** Any change to a point of this contract changes every
implementation in the same pull request, and passes the conformance
suite (§ 11) on every pair of implementations.

## 1. Choosing the database

- `IAB_DB` names the database; failing that `ORCHESTRATOR_DB` (legacy
  name, still read).
- A value starting with `postgresql://` or `postgres://` is a
  PostgreSQL URL in libpq format; any other value is a SQLite file path.
- Without a variable: `bus.db` of the data directory if it exists, then
  the legacy `~/.local/share/multi-agent-orchestrator/orchestrator.db` if
  it exists, otherwise one database per project,
  `<data>/projects/<project key>.db` (§ 7).
- Data directory: `%LOCALAPPDATA%\inter-agent-bus` on Windows,
  `~/Library/Application Support/inter-agent-bus` on macOS,
  `$XDG_DATA_HOME/inter-agent-bus` (default `~/.local/share`) elsewhere.
- A URL is never displayed whole: only scheme, role, host, port and
  database show (no password, no parameters).
- The same URL serves both implementations, libpq's parameters
  included: `sslmode`, `sslrootcert`, `sslcert`, `sslkey`, `hostaddr`,
  `connect_timeout`, `options`, `application_name`, `passfile`; the
  password comes from the URL, else `PGPASSWORD`, else the pgpass file
  (`PGPASSFILE`, `~/.pgpass`, `%APPDATA%\postgresql\pgpass.conf`);
  certificates default to libpq's places (`~/.postgresql/`,
  `%APPDATA%\postgresql\`).
- The native client is stricter than libpq on two points, both on the
  side of safety: over TCP it refuses `sslmode=prefer`, `allow` and a
  missing `sslmode` (libpq's default, which falls back to clear text) —
  state `verify-full`; and without a root file it trusts the system
  store (`sslrootcert=system`) where libpq would refuse to verify. It
  does not support an encrypted key (`sslpassword`), CRLs (`sslcrl`) nor
  Kerberos/GSSAPI.

## 2. Schema

- The tables are those of `SCHEMA` in `servers/shared_memory/dialect.py`,
  then the additive migrations of `_migrate` in `store.py`, applied in
  that order at every opening: a column is added only when missing,
  never dropped nor renamed.
- SQLite: ids `INTEGER PRIMARY KEY AUTOINCREMENT`.
- PostgreSQL: ids `BIGSERIAL PRIMARY KEY`; every `TEXT` column carries
  `COLLATE "C"`; foreign keys are `DEFERRABLE INITIALLY DEFERRED`; tables
  live in the current schema (`search_path`). Schema creation and
  migrations run under the writer lock (§ 3).
- A JSON field stored in a text column (`presence.capabilities`) is read
  by parsing, never compared as text: serialization spacing may differ
  between implementations.

## 3. Write transactions

- SQLite: `BEGIN IMMEDIATE`, `WAL` journal mode, 10,000 ms
  `busy_timeout`.
- PostgreSQL: `BEGIN`, then **as first statement**
  `SELECT pg_advisory_xact_lock(6906210)` (`0x696162`, "iab"). A single
  lock, hence a single acquisition order.
- Normal exit: `COMMIT`. Error: `ROLLBACK`, and the original error
  propagates.
- Nothing outside the database while a transaction is open: no network
  call, no file, no process, no wait.
- PostgreSQL: when the transaction changed at least one row,
  `NOTIFY iab_bus` right before `COMMIT`; otherwise no notification.

## 4. Blocking waits

- SQLite: polling at the requested interval.
- PostgreSQL: `LISTEN iab_bus`, then wait for a notification or the end
  of the interval, whichever comes first. A connection that ran `LISTEN`
  is never returned to a connection pool.
- `wait_signal` takes one instance or several (`a,b`, also `a b`;
  distinct names in order). A name `<machine>@general` that is not
  registered yet is registered first (description `general queue of
  machine <machine>`, journaled `register`); any other unknown name is
  refused. One instance answers its snapshot; several answer
  `{"signalled": …, "by": {<name>: <snapshot>, …}}` in the given order.
- A snapshot (`pending_signals`, `wait_signal`) also carries
  `oldest_task_at`, the `created_at` of the oldest task it lists
  (`null` when none). Tasks declined (§ 6) by one of the watched
  instances are left out.
- `new` and `since` (`<last event id>:<last notification seq>`): a wait
  with a mark only counts the tasks with a `push`, `expire`, `requeue`
  or `decline` event after the mark's event id, and the notifications
  after its seq; `new` without `since` takes the current mark. The
  answer then carries `since`, the mark read **before** its final
  snapshot. A malformed `since` is refused before any database access:
  `ERROR: since must be '<event id>:<notification seq>' (got '…').`

## 5. Dates

- ISO 8601 text in UTC, in the format of Python's
  `datetime.isoformat()`: `YYYY-MM-DDTHH:MM:SS.ffffff+00:00`.
- **When the microseconds are zero they are omitted**:
  `YYYY-MM-DDTHH:MM:SS+00:00`. An implementation writes exactly this
  format and reads both forms.
- Deadlines (`lease_deadline`, wake locks) are compared as strings:
  another format (`Z` instead of `+00:00`, milliseconds, local time
  zone) breaks the comparisons.

## 6. Task lifecycle

- States: `queued` → `claimed` → settled (result published); exits
  `dead` (lease expired `max_attempts` times, default 3), `cancelled`
  and `declined`.
- Refusal (`decline_task`): only a `claimed` task, by its queue's agent,
  with a non-empty reason, fenced by the attempt as publishing is; the
  refusing instance `by` defaults to the queue's agent. On a queue whose
  workspace is `general`, the task goes back to `queued`, `max_attempts`
  grows by one (a refusal costs no attempt) and a `declines` row
  `(task_id, agent=by)` is written; a claim with `by` skips the tasks
  that instance declined. On any other queue, the task becomes
  `declined` and its result is `DECLINED by <by>: <reason>`, authored
  by the queue's agent. `by` must be a valid name other than `bus`:
  `ERROR: invalid refusing instance '<by>'.`
  Journal: `decline`, detail `by <by>: <reason>` (followed by ` —
  re-offered to the other agents` on a general queue).
- Claim: the highest-priority `queued` task, then the oldest
  (`ORDER BY priority DESC, created_at ASC`); expired leases are
  requeued first. `attempts` grows at each claim; the default lease is
  900 s.
- Fenced settling: publishing carries the attempt number received at
  claim time; a stale number is refused.
- Every transition is journaled in `events` under the same event name
  (`push`, `claim`, `expire`, `dead`, `publish`, `extend`, `cancel`,
  `requeue`, …).
- At-least-once delivery: a task may run twice.
- Purge (`iab purge`): the history limit applies to settled tasks (their
  last event and result included), then to results, refusals and events
  without a task, to notifications at or below their target's cursor and
  to channel entries no notification refers to; the other limit to
  `expires_at` of the launch requests none of whose signals waits.
  `queued`, `claimed` and unread rows are never deleted. Ids are never
  reused. A dry run is the same transaction, rolled back. Journal:
  `purge`, detail `<table> <rows>, …`, when something was deleted.

## 7. Identity and project key

- Agent name: `harness@workspace`, each component matching
  `[a-z0-9][a-z0-9._-]{0,39}`, lower case.
- Harness: `IAB_AGENT_NAME` (or `ORCHESTRATOR_AGENT_NAME`). When it
  already holds `@`, it is the full name.
- Workspace, in order: `IAB_WORKSPACE`; an alias from `workspaces.json`
  (`IAB_WORKSPACES`, else the data directory's file; longest prefix,
  never reaching past a git repository boundary); the name of the first
  ancestor directory holding a `.git` (file or directory); the name of
  the launch directory.
- Component folding: lower case, every run of characters outside
  `[a-z0-9._-]` replaced by `-`, leading punctuation dropped, trailing
  `-` dropped, 40 characters at most, `root` when nothing remains. An
  accented character therefore becomes `-` (`Dépôt` → `d-p-t`).
- Project key: real path of the directory (links resolved), lower-cased
  on Windows and macOS, then
  `<directory name, outside [A-Za-z0-9_-] → '-', 40 characters>-<first
  12 hex characters of the SHA-256 of the path in UTF-8>`.
- **On Windows the real path has no `\\?\` prefix**: that is the form
  `os.path.realpath` returns. An implementation whose resolution adds
  that prefix strips it before computing.
- Retirement: `agents.retired_at` (empty for an active identity),
  `successor` and `retire_reason`. A retired name is refused by every
  resolution of an address or of an actor with
  `ERROR: agent '<name>' is retired — merged into '<successor>'; address
  '<successor>'.` (or `ERROR: agent '<name>' is retired.` without a
  successor), before any other check; bare harness lookups, broadcast
  scopes, `known agents`, presence and state skip it. A merge moves the
  queued tasks, the refusals and the **unread** notifications — re-inserted
  under new sequence numbers, the originals deleted — and points every
  `successor` that named the retired identity to the new one; a rename
  carries `successor` links, refusals and wake locks.

## 8. Command line

- Same subcommands, options and defaults as
  `servers/shared_memory/cli.py` (`iab --help`).
- Answers:
  - one `OK: …` line for a successful action, exit code 0;
  - one `ERROR: …` line for a refusal or an error, non-zero exit code;
  - `NO_TASK` when a claim finds nothing, exit code 0;
  - otherwise a JSON document, which the caller **parses** (spacing and
    the `--json` option, which indents it, may vary).
- A payload, result or message absent from the command line, or given
  as `-`, is read from standard input.

## 9. Standard streams and data fidelity

- Standard input and outputs in **UTF-8 on every platform**, whatever
  the console code page.
- **No line-ending translation**, neither on input nor on output: a
  payload holding `\r\n` or `\r` is stored, returned and passed on as
  is.
- A payload is never truncated; its size is limited by the database
  only.

## 10. Launched processes (`worker`, `wake`, `supervise`)

- The payload or prompt goes through the process's **standard input**
  (or a temporary file for `{prompt_file}`), never through its arguments
  nor through a shell.
- Exchanges in bytes: the payload is encoded in UTF-8, the output
  decoded from UTF-8 (an invalid byte becomes U+FFFD), with no
  line-ending translation. `iab worker` publishes standard output as is.
- Empty output from a command that succeeded is a failure published as
  `ERROR: …`.
- `iab worker`: the lease is extended every half lease while the
  command runs; `--task-timeout` is checked at those beats, the command
  is then killed and `ERROR: worker command killed after task timeout …`
  published. The exit code is the operating system's (a signal is minus
  its number on Unix). The result texts (`ERROR: worker command failed
  (exit N). stderr: …`, `… produced no output …`) and the stderr tail
  (2000 characters) are those of `worker.py`.
- `iab wake` answers the same lines: `NO_SIGNAL`, `NOT_HERE: …`, `BUSY`,
  `REFUSED: …`, `DRY_RUN: …`, `OK: …`, `ERROR: …`. Decision, budget
  (`wake` events of the last hour whose detail starts with `start`), wake
  lock (`wake_locks` table: a lease, a 16-hex token, `BUSY` while it has
  not expired) and journal (`start: …`, `end: …`, `refused: …`) are
  shared: one implementation's launch holds the other back.
- The launch prompt: the `{agent}`, `{iab}`, `{cwd}`, `{lease}`,
  `{task_ids}` and `{signals}` fields are replaced, an unknown field is
  kept as written, `{{` and `}}` escape a brace. `{iab}` is the running
  executable: the native `iab` names itself. The native client applies
  no format specification (`{lease:>6}` is written as the bare value),
  and refuses an unbalanced brace with an `ERROR:` line where Python
  fails.
- `this machine`, matched against `launch.host`: `--host`, otherwise the
  host name without its domain, in lower case. The native client never
  speaks to a hub, so never takes the paired name.
- A malformed roster value (`timeout` that is not a number, `wake_on`
  that is not a list) is an `ERROR:` line in the native client; Python
  stops on an exception.
- `launch.after_seconds` (default 0): a queued task wakes only once the
  snapshot's `oldest_task_at` is that old; an unknown age never holds a
  task back. Anything but a number >= 0 is refused by both:
  `ERROR: launch.after_seconds of '<agent>' must be a number of seconds
  >= 0.`
- Subscribed instances (`subscriptions` table): an entry whose `launch`
  holds an `alert` block serves only them. Answers: `ALERTED: open
  session`, `WAITING: no open session — …`, or those of a launch.
  `alert.command` exits 0 (handed over), 3 (no session), anything else
  (`ERROR:`, nothing is launched). Alert and launch take the wake lock;
  only a launch counts in the budget.
- An author proven to be of the launching machine needs no rule: on a hub,
  the same binding as the agent's; without one, a SQLite file whose
  database has no `agent_machines` table. A shared PostgreSQL server
  proves nothing: every author needs a rule there.
- `launch_rules` (roster) and the file `IAB_LAUNCH_RULES` written by
  `allow-launch`: a list of objects of exactly two keys, `from` (exact
  names) and `in` (absolute directories, not the root), compared as real
  paths. A malformed rule stops the pass (`supervise --once` returns 1).
- `launch_requests`: `pending`, `approved`, `denied`, `refused`, `used`,
  `void`; expired once `expires_at` is past. An approval is spent under
  the wake lock, right before the launch. The same signals never make two
  requests; a spent approval allows a new one.
- `tasks.author` (empty if unknown) and the snapshot fields `senders` (per
  author, what may wake) and `launch_requests` (for the instance to
  decide) are common to the implementations.

## 11. Conformance suite

`conformance/run.py` drives the implementations through their command
line, without importing `store.py`, and plays each scenario on every
pair of implementations sharing one database:

```bash
python3 conformance/run.py                                   # Python only
python3 conformance/run.py --impl python='["python3","servers/shared_memory/cli.py"]' \
                           --impl rust='["/path/to/iab"]'
IAB_TEST_POSTGRES=<URL of an EMPTY test database> python3 conformance/run.py
```

`--without NAME=SCENARIO` skips, saying so in the report, a scenario an
implementation does not offer yet on every pair involving it.

Scenarios: full lifecycle, refusals, priorities, fenced settling after
expiry, dead letters and requeue, concurrent claims (exactly one wins),
notifications and broadcasts, a blocking wait woken by a write of the
other implementation, fidelity of a 200 kB payload (non-ASCII, `\r\n`,
`\r`), `iab worker` (one task, then a failing, a silent and a hung
command), `iab wake` (nothing waits, the same dry run from both, a launch
with the rendered prompt, the budget spent, another machine's entry, the
lock held by the other implementation's launch), `iab supervise --once`,
identity and project key in an accented folder.

The `scripts/pg_tls.py` bench starts a PostgreSQL server that accepts
the bus role only over TLS with a client certificate, and hands out its
URL (`sslmode=verify-full`) only after checking that clear text, a
foreign authority and a wrong host name are refused; it also holds a
role authenticated by password (SCRAM-SHA-256). `conformance/tls.py`
checks the native client against it: what it must accept (client
certificate, password from `PGPASSWORD` or a pgpass file, `verify-ca` on
a host name absent from the certificate, `require` with or without a
root file, as libpq) and refuse (clear text,
`prefer`, a missing `sslmode`, a foreign authority, a wrong host name, a
wrong password). Continuous
integration (`.github/workflows/ci.yml`) plays every suite on Linux and
Windows, Python 3.10 and 3.14, on SQLite and on that bench, and the
suite on the four pairs of the Python implementation and the native
client (`rust/`).

`conformance/mcp_server.py` judges an MCP server against `server.py`,
both driven as processes over stdio by the client of the `mcp` package:

```bash
python3 conformance/mcp_server.py --impl rust='["/path/to/iab-server"]'
```

It checks the announced interface (§ 12), replays one session touching
every tool — refusals and invalid arguments included — on a fresh
database per server and compares the answers (dates and database
masked, a JSON answer compared parsed), runs both servers on one database, each settling what the
other started, and checks that a blocking `wait_signal` holds back
neither the calls that follow it in the same session nor the push that
wakes it. Continuous integration runs it on SQLite and on the TLS bench.

## 12. MCP server

- Same 25 tools as `servers/shared_memory/server.py`: same names,
  descriptions, parameters, types and defaults, hence the same
  `inputSchema`; every tool declares the output schema
  `{"result": string}`.
- A completed call answers the operation's text (`OK: …`, JSON,
  `NO_TASK`, or an `ERROR: …` refusal) both as text content and as
  `structuredContent` `{"result": …}`, with `isError` false: a refusal
  of the bus is an answer, not a tool error.
- A tool error (`isError` true) is kept for what prevents the call:
  unknown tool (`Unknown tool: NAME`), invalid arguments (first line
  `Error executing tool NAME: N validation error(s) for NAMEArguments`,
  then one entry per parameter), failure of the database
  (`Error executing tool NAME: …`).
- Arguments are read as pydantic's lax mode reads them: an integer
  accepts `"5"`, `5.0` and a boolean, a number accepts a numeric text, a
  flag accepts `true`/`false`, `0`/`1` and the words `yes`, `no`, `on`,
  `off`, `t`, `f`, `y`, `n`; a text accepts only a text. Unknown
  arguments are ignored. Optional texts left empty, and `0` for
  `attempt` and `reply_to`, `-1` for `since_seq`, mean "not given".
- Identity resolved once per server process (§ 7). When it names a
  harness, every valid tool call first registers the instance on first
  sight (empty description, launch directory) and refreshes its
  presence, as does the start of the server; a failure there never
  fails the call. Without a harness, `whoami` answers the `clientInfo`
  of the handshake (`source` = `client_info`, `name`, `title`,
  `version`).
- A blocking tool (`wait_signal`, `wait_task`) does not hold back the
  other calls of the session.
- `by` of `claim_task` and `decline_task`, left empty, is the identity
  of the server when it names one.
- Initialization carries the wake-up `instructions` of
  `session_instructions` in `store.py`, word for word, the path of the
  `iab` command next to the server aside (`iab` when there is none);
  subscribe by default, arm a wait with `IAB_WATCH_AUTO=1`;
  `IAB_WATCH_AUTO=0` sends none.
- The native server refuses `IAB_HUB` at every call, as the native
  command line does (§ 1).
