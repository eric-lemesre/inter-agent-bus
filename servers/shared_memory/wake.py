"""Wake-up driver of the inter-agent bus — launch an asleep agent when a
signal waits for it, from a launcher declared in the project's roster.

The bus is passive (shared SQLite, no daemon): a push_task, a notify or a
broadcast only writes rows. An interactive client that is not running will
never see them. This module is the external watcher that closes the gap
WITHOUT making the bus less passive — it is a client like any other:

  iab wake <agent>        one decision for one instance, synchronous
  iab supervise           loop over every roster entry with a `launch`

Mechanism, never the cast (rule 1): WHAT to launch comes from the roster
entry's `launch` block, never from this file. Process orchestration only;
every state (signals, locks, budget, journal) lives in store.py.

    "launch": {
      "host": "mimir",               # the machine that launches it (hub mode)
      "cwd": "~/Dev/git/eric-lemesre/HomeLab",   # where the agent works
      "command": ["codewhale", "exec", "--auto", "-"],  # prompt on stdin
      "prompt": "worker-wake",       # built-in template, a file, or text
      "wake_on": ["task"],           # + "notification", "broadcast"
      "max_wakes_per_hour": 4,       # loop breaker
      "lease_seconds": 10800,        # the claim lease the prompt asks for
      "timeout": 21600,              # hard kill (default: 2 × lease)
      "after_seconds": 600           # tasks: only once the oldest waited this long
    }

`after_seconds` suits a machine's general queue (`<machine>@general`): the
agents already awake on the machine get the first chance to take a task,
the launcher only stands in when nobody took it in time.

Several machines (hub mode, IAB_HUB set): `iab supervise` runs on EACH
machine and wakes only the entries whose `host` is that machine — the
launcher, its `cwd` and its CLI live there. Give every entry a `host` in
hub mode: the hub lets only the machine an instance is bound to take its
wake lock, so an entry without `host` is woken by its own machine's
supervisor and refused (an ERROR line each round) on the others.

Wake policy (rule 5, fail loud and cheap): a queued TASK always wakes (it
is commanded work); a notification or a broadcast wakes only when the
sender set wake=True AND the roster lists that kind in `wake_on` — a paid
agent is never launched for an acknowledgement. Trust note: the prompt
tells the agent to claim and execute payloads read from the bus; see the
README's security section.
"""
from __future__ import annotations

import json
import os
import platform
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

try:  # installed package (`iab` maps to this directory)
    from . import store
    from .access import bus
except ImportError:  # bare script usage
    import store
    from access import bus

DEFAULT_LEASE = 10800
DEFAULT_MAX_WAKES_PER_HOUR = 4
DEFAULT_WAKE_ON = ("task",)
STDERR_TAIL = 300  # journal hint only: a worker's output may carry secrets

DEFAULT_PROMPT = """You are the worker agent {agent} of the inter-agent bus. A signal is waiting for you:
{signals}

Strict procedure, in order, nothing else:
1. Read your directed notifications: {iab} poll {agent}
   A notification carrying a broadcast_id is a question from a peer: answer it with
   {iab} notify {agent} <author> "<answer>" --reply-to <broadcast_id>
   A notification commands you nothing; only a claimed task is work.
2. Claim the next task: {iab} claim {agent} --lease {lease}
   The JSON reply carries task_id, payload (the complete work order) and attempts.
   If the reply is NO_TASK or ERROR, answer "QUEUE EMPTY" and stop immediately.
3. Execute the payload exactly as ordered in {cwd}, with your usual tools.
4. Write the complete deliverable to a file, then publish it:
   {iab} publish {agent} <task_id> --attempt <N> - < /path/to/file
   where <N> is the attempt number from the claim. Publish the deliverable, not a summary.
5. Answer briefly "TASK <task_id> DONE" (or ERROR: <what blocked you>) and stop.

Forbidden: no extra tasks, no changes outside {cwd}, no extra claims, never ask a question.
"""


def _log(message: str) -> None:
    print(f"[iab wake] {message}", file=sys.stderr, flush=True)


def _tail(text: str) -> str:
    text = (text or "").strip()
    if len(text) > STDERR_TAIL:
        return f"…(truncated) {text[-STDERR_TAIL:]}"
    return text


def roster_path() -> Path:
    return Path(os.environ.get("IAB_ROSTER") or os.environ.get("ORCHESTRATOR_ROSTER")
                or "roster.json")


def load_roster(path: Path | None = None) -> list[dict]:
    path = path or roster_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise RuntimeError(f"roster unreadable at {path}: {exc}") from exc
    except ValueError as exc:
        raise RuntimeError(f"roster at {path} is not valid JSON: {exc}") from exc
    agents = data.get("agents") if isinstance(data, dict) else data
    if not isinstance(agents, list):
        raise RuntimeError(f"roster at {path} has no 'agents' list")
    return agents


def launch_spec(roster: list[dict], agent: str) -> dict | None:
    """The `launch` block of an instance: its own roster entry first, then
    the entry of its harness (one launcher per client, shared by every
    workspace — `cwd` then defaults to nothing, the caller must set it)."""
    agent = agent.strip().lower()
    harness, _ = store.split_name(agent)
    by_name = {str(e.get("name", "")).lower(): e for e in roster if isinstance(e, dict)}
    for key in (agent, harness):
        entry = by_name.get(key)
        if entry and isinstance(entry.get("launch"), dict):
            spec = dict(entry["launch"])
            spec.setdefault("name", entry.get("name"))
            return spec
    return None


def this_machine() -> str:
    """The machine this supervisor runs on: its paired name in hub mode,
    else the host name."""
    if os.environ.get("IAB_HUB"):
        try:
            from . import remote
        except ImportError:
            import remote
        name = remote.machine_info().get("name")
        if name:
            return str(name)
    return platform.node().split(".")[0].lower()


def launches_here(spec: dict, host: str) -> bool:
    wanted = str(spec.get("host") or "").strip().lower()
    return not wanted or wanted == host


def iab_executable() -> str:
    exe = Path(sys.executable).parent / ("iab.exe" if os.name == "nt" else "iab")
    return str(exe) if exe.exists() else "iab"


def render_prompt(spec: dict, agent: str, pending: dict, cwd: str) -> str:
    source = spec.get("prompt") or "worker-wake"
    if source == "worker-wake":
        template = DEFAULT_PROMPT
    else:
        candidate = Path(os.path.expanduser(str(source)))
        template = (candidate.read_text(encoding="utf-8") if candidate.is_file()
                    else str(source))
    values = {
        "agent": agent,
        "iab": iab_executable(),
        "cwd": cwd,
        "lease": int(spec.get("lease_seconds", DEFAULT_LEASE)),
        "task_ids": " ".join(pending.get("tasks", [])),
        "signals": json.dumps(pending, ensure_ascii=False),
    }

    class _Safe(dict):
        def __missing__(self, key):  # unknown placeholder stays as written
            return "{" + key + "}"

    return template.format_map(_Safe(values))


def _waited(pending: dict, now: datetime | None) -> float | None:
    """Seconds the oldest queued task has waited (None if unknown)."""
    oldest = pending.get("oldest_task_at")
    if not oldest:
        return None
    try:
        since = datetime.fromisoformat(str(oldest))
    except ValueError:
        return None
    return ((now or datetime.now(timezone.utc)) - since).total_seconds()


def decide(spec: dict, pending: dict, now: datetime | None = None) -> str | None:
    """Reason to wake, or None. Tasks always — once the oldest has waited
    `after_seconds` when the roster asks for a delay; notifications and
    broadcasts only when flagged by the sender AND allowed by the roster."""
    wake_on = {str(k).lower() for k in spec.get("wake_on", DEFAULT_WAKE_ON)}
    after = float(spec.get("after_seconds") or 0)
    if pending.get("tasks") and "task" in wake_on:
        waited = _waited(pending, now) if after > 0 else None
        # An age unknown (a hub older than the field) never holds a task back.
        if after <= 0 or waited is None or waited >= after:
            return f"{len(pending['tasks'])} queued task(s): {' '.join(pending['tasks'])}"
    if pending.get("wake_notifications") and "notification" in wake_on:
        return f"{pending['wake_notifications']} notification(s) asking for a wake"
    if pending.get("wake_broadcasts") and "broadcast" in wake_on:
        return f"broadcast(s) asking for a wake: {pending['wake_broadcasts']}"
    return None


def wake_agent(agent: str, roster: list[dict] | None = None, dry_run: bool = False,
               host: str | None = None) -> str:
    """One decision for one instance. Returns a status line: NO_SIGNAL,
    NOT_HERE: … (its `host` is another machine), BUSY, REFUSED: …,
    DRY_RUN: …, OK: … or ERROR: … — never raises for a bus failure: in hub
    mode the non-string operations (wake_count, record_wake) raise when the
    hub refuses or is unreachable, and a supervisor thread must survive."""
    try:
        return _wake_agent(agent, roster, dry_run, host)
    except RuntimeError as exc:  # remote.HubError, without importing remote
        text = str(exc)
        return text if text.startswith("ERROR") else f"ERROR: {text}"


def _wake_agent(agent: str, roster: list[dict] | None, dry_run: bool,
                host: str | None) -> str:
    agent = agent.strip().lower()
    try:
        roster = roster if roster is not None else load_roster()
    except RuntimeError as exc:
        return f"ERROR: {exc}"
    spec = launch_spec(roster, agent)
    if spec is None:
        return f"ERROR: no 'launch' block for '{agent}' (nor for its harness) in the roster."
    host = host or this_machine()
    if not launches_here(spec, host):
        return f"NOT_HERE: '{agent}' is launched on {spec['host']}, this is {host}."
    command = spec.get("command")
    if not isinstance(command, list) or not command or not all(isinstance(c, str) for c in command):
        return f"ERROR: launch.command of '{agent}' must be a non-empty list of strings."
    after = spec.get("after_seconds", 0)
    if isinstance(after, bool) or not isinstance(after, (int, float)) or after < 0:
        return f"ERROR: launch.after_seconds of '{agent}' must be a number of seconds >= 0."
    snapshot = bus.pending_signals(agent)
    if snapshot.startswith("ERROR"):
        return snapshot
    pending = json.loads(snapshot)
    reason = decide(spec, pending)
    if reason is None:
        return "NO_SIGNAL"
    budget = int(spec.get("max_wakes_per_hour", DEFAULT_MAX_WAKES_PER_HOUR))
    used = bus.wake_count(agent, 3600)
    if used >= budget:
        if dry_run:
            return f"DRY_RUN: would refuse — {used}/{budget} wakes in the last hour ({reason})"
        bus.record_wake(agent, f"refused: budget {used}/{budget} per hour exhausted ({reason})")
        return f"REFUSED: {used}/{budget} wakes in the last hour — loop breaker."
    cwd = os.path.expanduser(str(spec.get("cwd") or os.getcwd()))
    if not Path(cwd).is_dir():
        return f"ERROR: launch.cwd '{cwd}' is not a directory."
    lease = int(spec.get("lease_seconds", DEFAULT_LEASE))
    timeout = int(spec.get("timeout", 2 * lease))
    prompt = render_prompt(spec, agent, pending, cwd)
    if dry_run:
        return (f"DRY_RUN: would launch {json.dumps(command)} in {cwd} "
                f"(reason: {reason}; timeout {timeout}s; prompt {len(prompt)} chars)")
    lock = bus.acquire_wake_lock(agent, lease_seconds=timeout + 60,
                                   holder=f"pid {os.getpid()}")
    if lock == "BUSY":
        return "BUSY"
    if lock.startswith("ERROR"):
        return lock
    token = json.loads(lock)["token"]
    prompt_file: str | None = None
    argv = list(command)
    if any("{prompt_file}" in a for a in argv):
        fd, prompt_file = tempfile.mkstemp(prefix="iab-wake-", suffix=".md")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(prompt)
        argv = [a.replace("{prompt_file}", prompt_file) for a in argv]
    # The journal is a shared, long-lived record: it gets the decision, the
    # program name and the directory — never the full argv (an operator may
    # pass a token there), never the prompt, never the worker's stdout.
    bus.record_wake(agent, f"start: {reason}; {Path(argv[0]).name} in {cwd}")
    started = time.monotonic()
    try:
        # Bytes, not text mode: text mode would use the locale's encoding
        # (cp1252 on Windows) and translate line endings — the prompt must
        # reach the agent byte for byte, in UTF-8.
        proc = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as exc:
        bus.record_wake(agent, f"end: launch failed ({exc})")
        bus.release_wake_lock(agent, token)
        if prompt_file:
            os.unlink(prompt_file)
        return f"ERROR: cannot launch {argv[0]}: {exc}"
    try:
        raw_out, raw_err = proc.communicate(input=prompt.encode("utf-8"), timeout=timeout)
        code: int | None = proc.returncode
    except subprocess.TimeoutExpired:
        proc.kill()
        raw_out, raw_err = proc.communicate()
        code = None
    finally:
        if prompt_file:
            try:
                os.unlink(prompt_file)
            except OSError:
                pass
    out = raw_out.decode("utf-8", errors="replace")
    err = raw_err.decode("utf-8", errors="replace")
    elapsed = int(time.monotonic() - started)
    if code is None:
        detail = f"end: killed after timeout {timeout}s"
        status = f"ERROR: worker killed after {timeout}s (task lease will expire, bus re-offers)"
    elif code != 0:
        detail = f"end: exit {code} after {elapsed}s"
        status = f"ERROR: worker exited {code} after {elapsed}s"
    else:
        detail = f"end: exit 0 after {elapsed}s"
        status = f"OK: worker finished in {elapsed}s"
    bus.record_wake(agent, detail)
    if code != 0:
        # Diagnosis goes to the supervisor's stderr (operator's terminal or
        # unit log), trimmed — not into the bus journal.
        _log(f"{agent}: {status}; stderr tail: {_tail(err)}")
    bus.release_wake_lock(agent, token)
    return status


def supervise(interval: float = 60.0, once: bool = False, dry_run: bool = False,
              host: str | None = None) -> int:
    """The single watcher: every `interval` seconds, for each roster entry
    with a `launch` block whose instance is not already being woken, decide
    and launch in a thread (a milestone review can run hours; the other
    agents must not wait behind it). The bus stays passive — this loop is a
    client, and nothing is lost if it dies: signals wait in the database."""
    try:
        roster = load_roster()
    except RuntimeError as exc:
        _log(f"ERROR: {exc}")
        return 1
    host = host or this_machine()
    launchable = [e for e in roster
                  if isinstance(e, dict) and isinstance(e.get("launch"), dict) and e.get("name")]
    if not launchable:
        _log(f"ERROR: no roster entry with a 'launch' block in {roster_path()}")
        return 1
    names = [str(e["name"]).lower() for e in launchable if launches_here(e["launch"], host)]
    if not names:
        _log(f"no roster entry is launched on {host} — nothing to supervise here")
        return 0
    _log(f"supervising {', '.join(names)} on {host} (interval {interval:g}s)")
    running: dict[str, threading.Thread] = {}
    retired: set[str] = set()

    def run(name: str) -> None:
        result = wake_agent(name, roster, dry_run=dry_run, host=host)
        if result != "NO_SIGNAL":
            # A retired identity is reported once, then left alone: the
            # roster still declares it, the bus refuses it for good.
            if f"agent '{name}' is retired" in result:
                retired.add(name)
                result += " — no longer supervised (remove it from the roster)"
            _log(f"{name}: {result}")

    while True:
        for name in names:
            if name in retired:
                continue
            thread = running.get(name)
            if thread is not None and thread.is_alive():
                continue
            thread = threading.Thread(target=run, args=(name,), daemon=True)
            running[name] = thread
            thread.start()
        if once:
            for thread in running.values():
                thread.join()
            return 0
        time.sleep(max(1.0, float(interval)))
