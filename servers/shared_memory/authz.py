"""Authorization of the hub — who may do what, from the identity a machine
certificate proves (the study's § 7, phase 9d).

Locally, whoever writes the database drives the agents. Through a hub,
every request comes from an authenticated machine, which makes three
rules enforceable:

  1. BINDING — an agent instance belongs to the first machine that acts
     as it; no other machine may then claim its queue, publish, beat its
     heart, read its mailbox or take its wake lock in its name.
  2. ORCHESTRATOR operations — cancel, requeue, rename, retire, a forced publish,
     a broadcast to a pattern — need a principal listed in
     `policy.orchestrators` (default: the admin machines).
  3. ACCEPTS_FROM — who may push work to whom: the main defence against a
     prompt injection travelling from one machine's agents to another's.

The policy is configuration of the hub (`policy` in hub.json), never
code — mechanism, not cast:

    "policy": {
      "orchestrators": ["role:admin", "claude@homelab"],
      "accepts_from": {"kimi@*": ["claude@*", "machine:yggdrasil"]}
    }

Principals of a request: `machine:<name>`, `role:<role>` and, when the
client names itself (X-IAB-Caller) with an instance bound to that same
machine, that instance. Patterns use shell wildcards.
"""
from __future__ import annotations

import fnmatch

try:  # installed package (`iab` maps to this directory)
    from . import registry, store
except ImportError:  # bare script usage
    import registry
    import store

# Operation → the argument naming the instance the caller acts as.
ACTING = {
    "register_agent": "name", "rename_agent": "old", "retire_agent": "name",
    "claim_task": "agent_name", "publish_result": "agent_name",
    "decline_task": "agent_name",
    "heartbeat": "agent", "touch_presence": "agent",
    "announce": "author", "notify": "author", "broadcast": "author",
    "poll": "agent",
    "acquire_wake_lock": "agent", "renew_wake_lock": "agent",
    "release_wake_lock": "agent", "record_wake": "agent",
    # The author of a task is who may later confirm a launch: a machine
    # names only its own instances.
    "push_task": "author", "subscribe": "agent", "unsubscribe": "agent",
    "request_launch": "agent", "use_launch": "agent", "confirm_launch": "requester",
}
# Operations whose core function uses the name AS WRITTEN (no address
# resolution): the literal name is what must be bound — resolving it here
# could skip the check on an ambiguous bare harness the core accepts.
_LITERAL = {"register_agent", "rename_agent", "retire_agent", "publish_result", "decline_task",
            "touch_presence", "record_wake", "touch_identity", "acquire_wake_lock", "renew_wake_lock",
            "release_wake_lock", "use_launch"}
DEFAULT_ORCHESTRATORS = ("role:admin",)


def _is_pattern_scope(scope) -> bool:
    if not isinstance(scope, str):
        return False
    text = scope.strip().lower()
    return text == "*" or "@*" in text or text.startswith("*@") or text.startswith("model:")


def _strings(value) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def _matches(principals: list[str], patterns) -> bool:
    return any(fnmatch.fnmatchcase(p, str(pattern).lower())
               for p in principals for pattern in patterns)


def _who(principals: list[str]) -> str:
    return ", ".join(principals) or "an import bound to no machine (--bind)"


class Authz:
    def __init__(self, policy: dict | None = None) -> None:
        """Refuses a malformed policy (ValueError) — a hub must not start on
        rules it would apply wrongly (a string instead of a list would be
        matched character by character)."""
        policy = policy or {}
        if not isinstance(policy, dict):
            raise ValueError("hub policy must be an object")
        orchestrators = policy.get("orchestrators") or list(DEFAULT_ORCHESTRATORS)
        if not _strings(orchestrators):
            raise ValueError("policy.orchestrators must be a list of patterns")
        accepts = policy.get("accepts_from") or {}
        if not isinstance(accepts, dict) or not all(
                isinstance(k, str) and _strings(v) for k, v in accepts.items()):
            raise ValueError("policy.accepts_from must map a pattern to a list of patterns")
        self.orchestrators = tuple(orchestrators)
        self.accepts_from = {k.lower(): list(v) for k, v in accepts.items()}

    # -- principals --------------------------------------------------------

    def principals(self, machine: dict, caller: str) -> list[str]:
        """`machine:` and `role:` are proven by the certificate. An instance
        name counts only when an ADMIN bound it to this machine (`iab
        bind`): a binding made on first use proves first come, not trust,
        so it never grants policy power."""
        found = [f"machine:{machine['name']}", f"role:{machine['role']}"]
        caller = (caller or "").strip().lower()
        if caller and registry.pinned_machine(caller) == machine["name"]:
            found.append(caller)
        return found

    # -- the three rules ---------------------------------------------------

    def _acting(self, op: str, arguments: dict) -> tuple[str | None, str | None]:
        """(instance the operation acts as, None), (None, None) when it acts
        as nobody, or (None, ERROR) when it names an address that does not
        resolve — refused HERE, fail closed: the core resolves again later,
        and the address may resolve by then (a rename in between)."""
        if op == "touch_identity":
            identity = arguments.get("identity") or {}
            return str(identity.get("agent_name") or "").strip().lower() or None, None
        if op == "read_channel":
            if arguments.get("agent") is None or arguments.get("since_seq") is not None:
                return None, None
            name = arguments["agent"]
        elif op == "extend_lease":
            return store.task_agent(str(arguments.get("task_id", ""))), None
        else:
            key = ACTING.get(op)
            if key is None or not arguments.get(key):
                return None, None
            name = arguments[key]
        name = str(name)
        if op in _LITERAL:
            return name.strip().lower() or None, None
        return store.resolve_agent(name)

    def _orchestrator_op(self, op: str, arguments: dict) -> bool:
        if op in ("cancel_task", "requeue_task", "rename_agent", "retire_agent"):
            return True
        if op == "publish_result" and arguments.get("force"):
            return True
        return op == "broadcast" and _is_pattern_scope(arguments.get("scope", "*"))

    def _recipients(self, op: str, arguments: dict) -> tuple[list[str], str | None]:
        """Who receives work or a message from this operation, resolved like
        the core — or the ERROR of an address that does not resolve (refused
        here, fail closed, for the same reason as _acting)."""
        if op in ("push_task", "notify"):
            target, error = store.resolve_agent(str(arguments.get("target_agent", "")))
            return ([target], None) if error is None else ([], error)
        if op == "broadcast":
            return store.broadcast_recipients(arguments.get("scope", "*"))
        if op == "retire_agent" and str(arguments.get("into") or "").strip():
            # A merge hands the queued tasks to the successor: it receives work.
            target, error = store.resolve_agent(str(arguments["into"]))
            return ([target], None) if error is None else ([], error)
        return [], None

    def check(self, op: str, arguments: dict, machine: dict,
              caller: str) -> tuple[str | None, str | None]:
        """(None, reserved) when the operation may run for this machine —
        `reserved` names an instance bound to it by this very check, to
        release if the operation fails (see after) — else (ERROR line,
        None). Every rule is checked BEFORE anything is bound."""
        principals = self.principals(machine, caller)
        if op == "purge" and machine["role"] != "admin":
            # It deletes everybody's history: no policy opens it to others.
            return "ERROR: 'purge' needs an admin machine.", None
        if self._orchestrator_op(op, arguments) and not _matches(principals,
                                                                 self.orchestrators):
            return (f"ERROR: '{op}' is an orchestrator operation — not allowed for "
                    f"{', '.join(principals)} (hub policy: orchestrators)."), None
        acting, unresolved = self._acting(op, arguments)
        if unresolved:
            return unresolved, None
        owner = registry.bound_machine(acting) if acting else None
        if owner and owner != machine["name"]:
            return (f"ERROR: agent '{acting}' belongs to machine '{owner}' — refused from "
                    f"'{machine['name']}' (an admin can move it: "
                    f"`iab bind {acting} {machine['name']}`)."), None
        if acting and registry.pinned_machine(acting) == machine["name"] \
                and acting not in principals:
            principals.append(acting)
        # accepts_from applies to every recipient of work OR of a message: a
        # message reaches an agent's context too, and a wake launches it.
        recipients, unresolved = self._recipients(op, arguments)
        if unresolved:
            return unresolved, None
        for target in recipients:
            refused = self._refuses(principals, target,
                                    "work" if op in ("push_task", "retire_agent") else "messages")
            if refused:
                return refused, None
        if op in ("announce", "broadcast"):
            refused = self._refuses_channel(principals)
            if refused:
                return refused, None
        if (op == "request_launch" and arguments.get("allowed")) or (
                op == "confirm_launch" and arguments.get("approve")):
            # Within one machine its certificate is enough. Across machines
            # a launch rule names an instance: first come is not trust, only
            # an admin's binding says whose name it is.
            asker, unresolved = store.resolve_agent(str(arguments.get("requester", "")))
            if unresolved:
                return unresolved, None
            target = (acting if op == "request_launch"
                      else store.launch_target(str(arguments.get("request_id", ""))))
            asker_on = registry.bound_machine(asker)
            local = target and asker_on and asker_on == registry.bound_machine(target)
            if not local and registry.pinned_machine(asker) is None:
                return (f"ERROR: agent '{asker}' may not have an agent launched: no admin "
                        f"bound it to its machine (`iab bind {asker} <machine>`)."), None
        if op in ("claim_task", "decline_task"):
            # `by` names a second instance (who claims or refuses from a
            # shared queue): another machine's instance may not be named.
            by = str(arguments.get("by") or "").strip().lower()
            by_owner = registry.bound_machine(by) if by else None
            if by_owner and by_owner != machine["name"]:
                return (f"ERROR: agent '{by}' belongs to machine '{by_owner}' — refused "
                        f"as `by` from '{machine['name']}'."), None
        if op == "rename_agent":
            new = str(arguments.get("new", "")).strip().lower()
            new_owner = registry.bound_machine(new)
            if new_owner and new_owner != machine["name"]:
                return f"ERROR: agent '{new}' belongs to machine '{new_owner}'.", None
        if op == "retire_agent" and machine["role"] != "admin":
            # A merge into another machine's instance needs an admin machine.
            into, _ = store.resolve_agent(str(arguments.get("into") or ""))
            into_owner = registry.bound_machine(into) if into else None
            if into_owner and into_owner != machine["name"]:
                return (f"ERROR: agent '{into}' belongs to machine '{into_owner}' — only an "
                        "admin machine merges across machines."), None
        if not acting:
            return None, None
        refused, reserved = registry.reserve(acting, machine["name"])
        if refused:
            return refused, None
        return None, acting if reserved else None

    def _refuses(self, principals: list[str], target: str, what: str) -> str | None:
        allowed = [senders for pattern, senders in self.accepts_from.items()
                   if fnmatch.fnmatchcase(target, pattern)]
        if allowed and not any(_matches(principals, senders) for senders in allowed):
            return (f"ERROR: agent '{target}' does not accept {what} from "
                    f"{_who(principals)} (hub policy: accepts_from).")
        return None

    def _refuses_channel(self, principals: list[str]) -> str | None:
        # The global channel reaches every agent, present AND future — a
        # broadcast writes its message there too, whatever its scope: the
        # sender must satisfy every rule of the policy, not just those of
        # the agents registered right now.
        for pattern, senders in self.accepts_from.items():
            if not _matches(principals, senders):
                return (f"ERROR: the global channel reaches agents matching '{pattern}', "
                        f"which do not accept messages from {_who(principals)} "
                        "(hub policy: accepts_from).")
        return None

    def check_import(self, machine: dict | None, flows) -> str | None:
        """accepts_from on what an import brings (`iab hub import`), as if
        its source machine had sent it live: a sender's principals are that
        machine and its role — never the sending instance, which no admin
        vouched for — and none when the import names no machine. `flows`
        are (kind, sender, recipient): work, message or channel. Returns
        the first refusal, or None."""
        principals = [f"machine:{machine['name']}", f"role:{machine['role']}"] if machine else []
        for kind, _sender, target in flows:
            refused = (self._refuses_channel(principals) if kind == "channel"
                       else self._refuses(principals, target,
                                          "work" if kind == "work" else "messages"))
            if refused:
                return refused
        return None

    def after(self, op: str, arguments: dict, result, machine: dict,
              reserved: str | None) -> None:
        """Follow-ups: a binding made for an operation that then failed is
        released (no squat left behind by a refused call); a rename moves
        the binding with the name."""
        failed = isinstance(result, str) and result.startswith("ERROR")
        if failed and reserved:
            registry.release(reserved, machine["name"])
        if op == "rename_agent" and not failed:
            # An admin's binding vouches for a NAME: it follows a rename
            # only when an admin machine renames.
            registry.rename_binding(str(arguments["old"]), str(arguments["new"]),
                                    keep_pin=machine["role"] == "admin",
                                    machine=machine["name"])
