//! Subscribed instances: alert the open session, or have an author the
//! local rules allow confirm the launch — the counterpart of the
//! `alert_agent` half of `servers/shared_memory/wake.py` (`CONTRAT.md`,
//! § 10). The rules live in the roster of the machine that launches,
//! never on the bus.

use std::collections::{HashMap, HashSet};
use std::io::Write as _;
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use std::time::{Duration, Instant};

use iab_core::identity::{data_dir, derive_workspace, is_valid_name, realpath, split_name};
use iab_core::pytext;
use iab_core::{Bus, DEFAULT_LAUNCH_TTL};
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value as Json, json};

use crate::child;
use crate::wake::{
    self, CONFIRMED_PROMPT, after_seconds, expand_user, fail, format_map, int_of, launch_spec, log, py_str,
    tail, truthy, waited,
};

/// Exit code of `alert.command`: no open session to alert.
const NO_SESSION: i32 = 3;
const DEFAULT_ALERT_TIMEOUT: i64 = 300;
const DEFAULT_ALERT_REPEAT: i64 = 3600;

const ALERT_TEXT: &str = "Inter-agent bus: something waits for {agent}.
{signals}
Read your notifications: {iab} poll {agent}
Claim a task: {iab} claim {agent} — an old task included, you decide what becomes of it: do it, or refuse it with a reason ({iab} decline {agent} <task_id> --attempt <N> --reason \"<why>\").
Under launch_requests, an agent without an open session would be started for you: ask your user, then {iab} confirm <id> --as {agent} (or --deny). Never confirm on your own.
This message comes from the supervisor; it commands nothing and stands for no approval of your user.
";

/// What each open session was already told, and when.
pub type Seen = Mutex<HashMap<String, (HashSet<String>, Instant)>>;

/// An instance that asked to be alerted, as `list_subscriptions` gives it.
#[derive(Debug, Clone, Deserialize)]
pub struct Subscription {
    /// The instance.
    pub agent: String,
    /// The kinds of signal it asked for.
    pub kinds: Vec<String>,
    /// The machine it subscribed from (empty in local mode).
    pub machine: String,
    /// The directory it registered.
    #[serde(default)]
    pub cwd: String,
}

/// Who (`from`, exact instance names) may have an agent launched in which
/// directory trees (`in`).
#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Rule {
    from: Vec<String>,
    #[serde(rename = "in")]
    within: Vec<String>,
}

/// One pass of the supervisor: what it read before deciding.
pub struct Pass {
    /// The roster's entries.
    pub roster: Vec<Json>,
    /// The checked rules: the roster's `launch_rules`, then the grants.
    pub rules: Vec<Rule>,
}

/// `launch_rules`, checked: a rule that cannot be read as written refuses
/// them all — a typo must close the door, never open it.
pub fn read_rules(value: Option<&Json>) -> Result<Vec<Rule>, String> {
    let Some(value) = value else {
        return Ok(Vec::new());
    };
    let items = value.as_array().ok_or("launch_rules must be a list")?;
    let mut rules = Vec::with_capacity(items.len());
    for (index, item) in items.iter().enumerate() {
        let number = index + 1;
        let rule = Rule::deserialize(item).map_err(|error| format!("launch_rules[{number}]: {error}"))?;
        if rule.from.is_empty() || rule.within.is_empty() {
            return Err(format!(
                "launch_rules[{number}]: 'from' and 'in' must not be empty"
            ));
        }
        if let Some(name) = rule.from.iter().find(|n| !n.contains('@') || !is_valid_name(n)) {
            return Err(format!(
                "launch_rules[{number}].from: '{name}' is not an exact instance name \
                 harness@workspace (no pattern)"
            ));
        }
        if let Some(folder) = rule.within.iter().find(|folder| {
            let path = expand_user(folder);
            !path.is_absolute() || path.parent().is_none()
        }) {
            return Err(format!(
                "launch_rules[{number}].in: '{folder}' must be an absolute directory other than \
                 the root"
            ));
        }
        rules.push(rule);
    }
    Ok(rules)
}

/// The rules granted on this machine: a local file, never the bus —
/// writing it takes a process of this machine.
fn granted_path() -> PathBuf {
    std::env::var_os("IAB_LAUNCH_RULES")
        .filter(|value| !value.is_empty())
        .map_or_else(|| data_dir().join("launch_rules.json"), PathBuf::from)
}

/// What an agent of this machine granted with [`allow_launch`].
pub fn granted_rules() -> Result<Vec<Rule>, String> {
    let path = granted_path();
    let text = match std::fs::read_to_string(&path) {
        Ok(text) => text,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(Vec::new()),
        Err(error) => return Err(format!("{}: {error}", path.display())),
    };
    serde_json::from_str::<Json>(&text)
        .map_err(|error| error.to_string())
        .and_then(|value| read_rules(Some(&value)))
        .map_err(|error| format!("{}: {error}", path.display()))
}

/// The grants as `iab launch-rules` prints them.
pub fn list_rules() -> Result<String, String> {
    let rules = granted_rules().map_err(|error| format!("ERROR: {error}"))?;
    pytext::dumps(&rules).map_err(|error| format!("ERROR: JSON: {error}"))
}

/// Let an agent of another machine have agents launched here, in these
/// directory trees — or, with `remove`, no longer anywhere.
pub fn allow_launch(agent: &str, folders: &[String], remove: bool) -> Result<String, String> {
    let agent = pytext::fold(agent);
    if !agent.contains('@') || !is_valid_name(&agent) {
        return Err(format!(
            "ERROR: '{agent}' is not an exact instance name harness@workspace (no pattern)."
        ));
    }
    if folders.is_empty() != remove {
        return Err("ERROR: name the directories to allow, or --remove alone.".to_owned());
    }
    let mut rules = granted_rules().map_err(|error| format!("ERROR: {error}"))?;
    let done = if remove {
        if !rules.iter().any(|rule| rule.from.contains(&agent)) {
            return Err(format!("ERROR: nothing was granted to '{agent}' here."));
        }
        for rule in &mut rules {
            rule.from.retain(|name| *name != agent);
        }
        rules.retain(|rule| !rule.from.is_empty());
        format!("OK: what was granted to '{agent}' here is withdrawn.")
    } else {
        let mut places = Vec::with_capacity(folders.len());
        for folder in folders {
            let place = realpath(&expand_user(folder));
            if !place.is_dir() || place.parent().is_none() {
                return Err(format!(
                    "ERROR: '{folder}' must be an existing directory other than the root."
                ));
            }
            places.push(place.to_string_lossy().into_owned());
        }
        let index = rules
            .iter()
            .position(|rule| rule.from.len() == 1 && rule.from.contains(&agent));
        let mut rule = index.map_or_else(
            || Rule {
                from: vec![agent.clone()],
                within: Vec::new(),
            },
            |index| rules[index].clone(),
        );
        for place in places {
            if !rule.within.contains(&place) {
                rule.within.push(place);
            }
        }
        let done = format!(
            "OK: '{agent}' may ask for launches here, in: {}.",
            rule.within.join(", ")
        );
        match index {
            Some(index) => rules[index] = rule,
            None => rules.push(rule),
        }
        done
    };
    let path = granted_path();
    write_rules(&path, &rules).map_err(|error| format!("ERROR: cannot write {}: {error}", path.display()))?;
    Ok(done)
}

/// A new file (owner-only) moved into place: never read half-written.
fn write_rules(path: &Path, rules: &[Rule]) -> std::io::Result<()> {
    let dir = path.parent().unwrap_or(Path::new("."));
    std::fs::create_dir_all(dir)?;
    let mut file = tempfile::Builder::new()
        .prefix("launch_rules-")
        .tempfile_in(dir)?;
    writeln!(file, "{}", pytext::dumps_indented(&rules)?)?;
    file.persist(path)?;
    Ok(())
}

/// May `requester` have an agent launched in `cwd` (a real path)? Real
/// paths on both sides: a symbolic link does not widen a rule.
fn rule_allows(rules: &[Rule], requester: &str, cwd: &Path) -> bool {
    rules
        .iter()
        .filter(|rule| rule.from.iter().any(|name| name == requester))
        .flat_map(|rule| &rule.within)
        .any(|folder| cwd.starts_with(realpath(&expand_user(folder))))
}

/// The subscribed instances this machine alerts.
pub fn subscribed_here(bus: &Bus, host: &str) -> Result<Vec<Subscription>, String> {
    let reply = bus.list_subscriptions().map_err(fail)?;
    let all: Vec<Subscription> =
        serde_json::from_str(&reply).map_err(|error| format!("ERROR: JSON: {error}"))?;
    Ok(all
        .into_iter()
        .filter(|s| s.machine.is_empty() || s.machine == host)
        .collect())
}

/// A command of the roster with `{agent}` and `{cwd}` filled in, each
/// inside its own argument (no shell); `None` when malformed.
fn argv(command: Option<&Json>, agent: &str, cwd: &str) -> Option<Vec<String>> {
    command?
        .as_array()
        .filter(|items| !items.is_empty())?
        .iter()
        .map(|item| {
            item.as_str()
                .map(|arg| arg.replace("{agent}", agent).replace("{cwd}", cwd))
        })
        .collect()
}

fn positive(spec: &Map<String, Json>, key: &str, default: i64) -> Result<i64, String> {
    match spec.get(key) {
        None => Ok(default),
        Some(value) => value
            .as_f64()
            .filter(|n| *n > 0.0 && n.is_finite())
            .map(|n| n.trunc() as i64)
            .ok_or_else(|| format!("ERROR: launch.{key} must be a number of seconds > 0.")),
    }
}

/// The snapshot reduced to what the subscription asks for.
fn wanted(pending: &Map<String, Json>, kinds: &[String], after: f64) -> Map<String, Json> {
    let asked = |kind: &str| kinds.iter().any(|k| k == kind);
    let tasks = asked("task") && (after <= 0.0 || waited(pending).is_none_or(|w| w >= after));
    let keep = |list: Option<&Json>, kept: bool| list.filter(|_| kept).cloned().unwrap_or_else(|| json!([]));
    let mut senders = Map::new();
    for (author, sent) in pending
        .get("senders")
        .and_then(Json::as_object)
        .into_iter()
        .flatten()
    {
        let kept = [
            ("tasks", tasks),
            ("notifications", asked("notification")),
            ("broadcasts", asked("broadcast")),
        ]
        .map(|(field, kept)| (field.to_owned(), keep(sent.get(field), kept)));
        if kept.iter().any(|(_, list)| truthy(Some(list))) {
            senders.insert(author.clone(), Json::Object(kept.into_iter().collect()));
        }
    }
    let mut out = Map::new();
    out.insert("tasks".into(), keep(pending.get("tasks"), tasks));
    out.insert(
        "oldest_task_at".into(),
        pending.get("oldest_task_at").cloned().unwrap_or(Json::Null),
    );
    out.insert("senders".into(), Json::Object(senders));
    out.insert(
        "launch_requests".into(),
        keep(pending.get("launch_requests"), true),
    );
    out
}

fn senders_of(wanted: &Map<String, Json>) -> impl Iterator<Item = (&String, &Json)> {
    wanted
        .get("senders")
        .and_then(Json::as_object)
        .into_iter()
        .flatten()
}

fn signature(wanted: &Map<String, Json>) -> HashSet<String> {
    let requests = wanted
        .get("launch_requests")
        .and_then(Json::as_array)
        .into_iter()
        .flatten();
    let mut found: HashSet<String> = requests
        .filter_map(|request| request.get("id"))
        .map(|id| format!("launch {}", py_str(id)))
        .collect();
    for (_, sent) in senders_of(wanted) {
        for (field, kind) in [
            ("tasks", "task"),
            ("notifications", "notice"),
            ("broadcasts", "notice"),
        ] {
            let items = sent.get(field).and_then(Json::as_array).into_iter().flatten();
            found.extend(items.map(|item| format!("{kind} {}", py_str(item))));
        }
    }
    found
}

/// The real directory of the instance: the roster's `cwd`, else the one it
/// registered — bus data, hence believed only if the identity derived from
/// that directory is the instance's own.
fn workplace(agent: &str, spec: &Map<String, Json>, registered: &str) -> Result<PathBuf, String> {
    let fixed = truthy(spec.get("cwd"));
    let source = if fixed {
        spec.get("cwd").map_or_else(String::new, py_str)
    } else {
        registered.to_owned()
    };
    let cwd = realpath(&expand_user(&source));
    if source.is_empty() || !cwd.is_dir() {
        return Err(format!(
            "ERROR: the directory of '{agent}' ('{source}') does not exist."
        ));
    }
    if !fixed {
        let (workspace, _) = derive_workspace(&cwd);
        if workspace != split_name(agent).1 {
            return Err(format!(
                "ERROR: '{agent}' registered {}, which is the workspace '{workspace}' — not \
                 launched there.",
                cwd.display()
            ));
        }
    }
    Ok(cwd)
}

/// Run `alert.command` under the wake lock: `Ok(true)` when a session took
/// the alert, `Ok(false)` without an open session, else a status line.
fn alert(
    bus: &Bus,
    agent: &str,
    argv: &[String],
    cwd: &Path,
    text: String,
    timeout: i64,
) -> Result<bool, String> {
    let token = wake::lock(bus, agent, timeout)?;
    let ran = child::start(argv, Some(cwd), text.into_bytes()).and_then(|mut running| {
        let limit = Duration::from_secs(u64::try_from(timeout).unwrap_or(0));
        Ok(match running.wait_for(limit)? {
            Some(status) => running.finish(status),
            None => running.kill(),
        })
    });
    let released = bus.release_wake_lock(agent, &token).map_err(fail);
    let done = ran.map_err(|error| {
        let program = argv.first().map_or("", String::as_str);
        format!("ERROR: cannot run {program}: {error}")
    })?;
    released?;
    match done.code {
        Some(0) => Ok(true),
        Some(NO_SESSION) => Ok(false),
        None => Err(format!("ERROR: alert.command killed after {timeout}s")),
        Some(code) => {
            log(&format!("{agent}: alert stderr tail: {}", tail(&done.err)));
            Err(format!("ERROR: alert.command exited {code}"))
        }
    }
}

/// One decision for one subscribed instance: alert its open session, or
/// ask the authors allowed by the rules, or launch what one of them
/// confirmed.
pub fn alert_agent(
    bus: &Bus,
    subscription: &Subscription,
    pass: &Pass,
    dry_run: bool,
    seen: &Seen,
) -> String {
    decide(bus, subscription, pass, dry_run, seen).unwrap_or_else(|text| text)
}

fn decide(
    bus: &Bus,
    subscription: &Subscription,
    pass: &Pass,
    dry_run: bool,
    seen: &Seen,
) -> Result<String, String> {
    let agent = subscription.agent.as_str();
    let spec = launch_spec(&pass.roster, agent).unwrap_or_default();
    let Some(Json::Object(block)) = spec.get("alert") else {
        return Err(format!(
            "ERROR: '{agent}' is subscribed, but neither its roster entry nor its harness's has a \
             launch.alert block."
        ));
    };
    let snapshot = bus.pending_signals(agent).map_err(fail)?;
    if snapshot.starts_with("ERROR") {
        return Err(snapshot);
    }
    let pending: Map<String, Json> =
        serde_json::from_str(&snapshot).map_err(|error| format!("ERROR: JSON: {error}"))?;
    let wanted = wanted(&pending, &subscription.kinds, after_seconds(&spec, agent)?);
    let signature = signature(&wanted);
    let repeat = positive(block, "repeat_seconds", DEFAULT_ALERT_REPEAT)?;
    if signature.is_empty() {
        forget(seen, agent);
        return Ok("NO_SIGNAL".to_owned());
    }
    let already = seen.lock().is_ok_and(|told| {
        told.get(agent).is_some_and(|(known, at)| {
            signature.is_subset(known) && at.elapsed().as_secs() < u64::try_from(repeat).unwrap_or(0)
        })
    });
    if already {
        return Ok("NO_SIGNAL".to_owned());
    }
    let cwd = workplace(agent, &spec, &subscription.cwd)?;
    let shown = cwd.to_string_lossy();
    let (Some(alert_argv), Some(command)) = (
        argv(block.get("command"), agent, &shown),
        argv(spec.get("command"), agent, &shown),
    ) else {
        return Err(format!(
            "ERROR: launch.command and launch.alert.command of '{agent}' must be non-empty lists \
             of strings."
        ));
    };
    if dry_run {
        let verdicts: Vec<String> = senders_of(&wanted)
            .map(|(author, _)| {
                let name = if author.is_empty() {
                    "an unnamed author"
                } else {
                    author
                };
                let verdict = if rule_allows(&pass.rules, author, &cwd) {
                    "asked to confirm"
                } else {
                    "asked to confirm if on this machine, else refused"
                };
                format!("{name}: {verdict}")
            })
            .collect();
        return Ok(format!(
            "DRY_RUN: would alert an open session in {shown}; without one — {}",
            or_nothing(&verdicts)
        ));
    }
    let text = format_map(
        ALERT_TEXT,
        &[
            ("agent", agent.to_owned()),
            ("iab", wake::iab_executable()),
            (
                "signals",
                pytext::dumps(&wanted).map_err(|error| format!("ERROR: JSON: {error}"))?,
            ),
        ],
    )?;
    let timeout = positive(block, "timeout", DEFAULT_ALERT_TIMEOUT)?;
    if alert(bus, agent, &alert_argv, &cwd, text, timeout)? {
        if let Ok(mut told) = seen.lock() {
            told.insert(agent.to_owned(), (signature, Instant::now()));
        }
        bus.record_wake(agent, "alerted: open session").map_err(fail)?;
        return Ok("ALERTED: open session".to_owned());
    }
    forget(seen, agent);
    let ttl = positive(&spec, "confirm_seconds", DEFAULT_LAUNCH_TTL)?;
    let mut waiting = Vec::new();
    for (author, _) in senders_of(&wanted).filter(|(author, _)| *author != agent) {
        if author.is_empty() {
            waiting.push("task(s) without author, nobody to ask".to_owned());
            continue;
        }
        let allowed = rule_allows(&pass.rules, author, &cwd);
        let reply = bus.request_launch(agent, author, allowed, ttl).map_err(fail)?;
        if reply.starts_with("ERROR") {
            waiting.push(reply);
            continue;
        }
        let request: Request =
            serde_json::from_str(&reply).map_err(|error| format!("ERROR: JSON: {error}"))?;
        // Never answered to an author who is not allowed.
        if request.status == "approved" {
            return launch_confirmed(bus, agent, &spec, &command, &shown, &request);
        }
        waiting.push(format!("{author} {} ({})", request.status, request.id));
    }
    Ok(format!("WAITING: no open session — {}", or_nothing(&waiting)))
}

/// The answer of `request_launch`.
#[derive(Debug, Deserialize)]
struct Request {
    id: String,
    status: String,
    requester: String,
    tasks: Vec<String>,
    messages: Vec<Json>,
}

fn or_nothing(parts: &[String]) -> String {
    if parts.is_empty() {
        "nothing to launch".to_owned()
    } else {
        parts.join("; ")
    }
}

fn forget(seen: &Seen, agent: &str) {
    if let Ok(mut told) = seen.lock() {
        told.remove(agent);
    }
}

fn launch_confirmed(
    bus: &Bus,
    agent: &str,
    spec: &Map<String, Json>,
    command: &[String],
    cwd: &str,
    request: &Request,
) -> Result<String, String> {
    let budget = int_of(
        spec,
        "max_wakes_per_hour",
        wake::DEFAULT_MAX_WAKES_PER_HOUR,
        agent,
    )?;
    let used = bus.wake_count(agent, 3600).map_err(fail)?;
    if used >= budget {
        return Ok(format!(
            "REFUSED: {used}/{budget} wakes in the last hour — loop breaker."
        ));
    }
    let lease = int_of(spec, "lease_seconds", wake::DEFAULT_LEASE, agent)?;
    let timeout = int_of(spec, "timeout", 2 * lease, agent)?;
    // The launched agent sees what was confirmed, nothing else that waits.
    let mut confirmed = Map::new();
    confirmed.insert("tasks".into(), json!(request.tasks));
    confirmed.insert("messages".into(), json!(request.messages));
    let prompt = wake::render_prompt(
        spec,
        agent,
        &confirmed,
        cwd,
        lease,
        (CONFIRMED_PROMPT, &request.requester),
    )?;
    let reason = format!("confirmed by {} ({})", request.requester, request.id);
    wake::lock_and_launch(
        bus,
        agent,
        command,
        cwd,
        &prompt,
        &reason,
        timeout,
        Some(&request.id),
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    fn rules(value: Json) -> Result<Vec<Rule>, String> {
        read_rules(Some(&value))
    }

    #[test]
    fn read_rules_should_refuse_a_pattern() {
        assert!(rules(json!([{"from": ["*@lab"], "in": ["/srv"]}])).is_err());
    }

    #[test]
    fn read_rules_should_refuse_the_root() {
        assert!(rules(json!([{"from": ["a@lab"], "in": ["/"]}])).is_err());
    }

    #[test]
    fn read_rules_should_refuse_an_unknown_key() {
        assert!(rules(json!([{"from": ["a@lab"], "in": ["/srv"], "or": 1}])).is_err());
    }

    #[test]
    fn read_rules_should_allow_nobody_when_absent() {
        assert!(read_rules(None).is_ok_and(|rules| rules.is_empty()));
    }

    #[test]
    fn rule_allows_should_not_cover_a_namesake_prefix() {
        let tmp = tempfile::tempdir().unwrap();
        let base = realpath(tmp.path());
        let rules = rules(json!([{"from": ["a@lab"], "in": [base.join("proj")]}])).unwrap();
        let allowed = ["proj/sub", "proj-2"].map(|sub| rule_allows(&rules, "a@lab", &base.join(sub)));
        assert_eq!(allowed, [true, false]);
    }

    #[test]
    fn workplace_should_refuse_the_directory_of_another_workspace() {
        let tmp = tempfile::tempdir().unwrap();
        let dir = tmp.path().join("other");
        std::fs::create_dir_all(dir.join(".git")).unwrap();
        assert!(workplace("bot@proj", &Map::new(), &dir.to_string_lossy()).is_err());
    }
}
