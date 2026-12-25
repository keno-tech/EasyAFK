//! What the engine's own log says about joining and leaving a game.
//!
//! Adapted from Cordial's `game_log.rs` (GPL-3.0-or-later), stripped of plugin
//! presence/BloxstrapRPC publication. Logs sanitized place/universe/server
//! markers only; user ids parsed from join lines are never printed.

use std::collections::HashMap;
use std::io::{BufRead, BufReader, Seek, SeekFrom};
use std::path::{Path, PathBuf};
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant};

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Event {
    Joined {
        place_id: u64,
        universe_id: u64,
        user_id: u64,
    },
    Joining {
        job_id: String,
        place_id: u64,
    },
    Server {
        address: String,
        port: u16,
    },
    Left,
    /// The engine answers a `Game.launch` itself.
    LaunchStarted,
    SettingsRefreshed,
    Disconnected(String),
}

pub fn parse_line(line: &str) -> Option<Event> {
    if line.contains("[FLog::SingleSurfaceApp] leaveUGCGameInternal") {
        return Some(Event::Left);
    }
    if line.contains("[FLog::NativeDM]") && line.contains("experience-launch request") {
        return Some(Event::LaunchStarted);
    }
    if line.contains("[FLog::DynamicFastVariableReloader]")
        && (line.contains("finished flag fetch") || line.contains("Skipping flag cache write"))
    {
        return Some(Event::SettingsRefreshed);
    }
    if line.contains("[FLog::GameJoinLoadTime]") && line.contains("game_join_loadtime") {
        let place_id = field_u64(line, "placeid:")?;
        let universe_id = field_u64(line, "universeid:")?;
        let user_id = field_u64(line, "userid:")?;
        return Some(Event::Joined {
            place_id,
            universe_id,
            user_id,
        });
    }
    if line.contains("! Joining game '") {
        let job_id = field_after(line, "! Joining game '", &['\''])?.to_owned();
        if job_id.len() != 36 || !job_id.bytes().all(|b| b.is_ascii_hexdigit() || b == b'-') {
            return None;
        }
        let place_id = field_u64(line, "' place ")?;
        return Some(Event::Joining { job_id, place_id });
    }
    if line.contains("[FLog::Network] UDMUX Address") {
        let address = field_after(line, "UDMUX Address = ", &[',', ' ', '|'])?;
        let rest = line.split_once("UDMUX Address")?.1;
        let port = field_after(rest, "Port = ", &[',', ' ', '|'])?
            .parse()
            .ok()?;
        return Some(Event::Server {
            address: address.to_owned(),
            port,
        });
    }
    None
}

/// A network disconnect or kick, kept separate from `parse_line` so a
/// disconnect is never mistaken for a leave. Websocket 401s from
/// `SignalRCoreError` are unrelated and ignored.
pub fn parse_disconnect(line: &str) -> Option<String> {
    if line.contains("[DFLog::SignalRCoreError]") {
        return None;
    }
    let disconnect = line.contains("Disconnection Notification")
        || (line.contains("[DFLog::NetworkClient]") && line.contains("Client:Disconnect"));
    if !disconnect {
        return None;
    }
    let reason = line
        .split_once("Reason:")
        .map(|(_, rest)| rest.trim().trim_end_matches('.').trim().to_owned())
        .filter(|r| !r.is_empty());
    Some(reason.unwrap_or_else(|| {
        if line.contains("Disconnection Notification") {
            "Disconnection Notification".to_owned()
        } else {
            "Client:Disconnect".to_owned()
        }
    }))
}

fn field_u64(line: &str, key: &str) -> Option<u64> {
    let rest = line.split_once(key)?.1;
    let digits: String = rest.chars().take_while(char::is_ascii_digit).collect();
    digits.parse().ok()
}

fn field_after<'a>(line: &'a str, key: &str, stop: &[char]) -> Option<&'a str> {
    let rest = line.split_once(key)?.1;
    let end = rest.find(|c| stop.contains(&c)).unwrap_or(rest.len());
    let value = &rest[..end];
    (!value.is_empty()).then_some(value)
}

const RESCAN: Duration = Duration::from_secs(1);

pub struct Watcher {
    dir: PathBuf,
    current: Option<(PathBuf, u64)>,
    previous: HashMap<PathBuf, (u64, String)>,
    last_scan: Option<Instant>,
    partial: String,
}

impl Watcher {
    pub fn new(dir: impl Into<PathBuf>) -> Self {
        Self {
            dir: dir.into(),
            current: None,
            previous: HashMap::new(),
            last_scan: None,
            partial: String::new(),
        }
    }

    pub fn poll(&mut self) -> Vec<Event> {
        self.rescan_if_due();
        let Some((path, offset)) = self.current.clone() else {
            return Vec::new();
        };
        let Ok(file) = std::fs::File::open(&path) else {
            return Vec::new();
        };
        let len = file.metadata().map(|m| m.len()).unwrap_or(0);
        if len < offset {
            self.current = Some((path.clone(), 0));
            self.partial.clear();
            return Vec::new();
        }
        if len == offset {
            return Vec::new();
        }
        let mut reader = BufReader::new(file);
        if reader.seek(SeekFrom::Start(offset)).is_err() {
            return Vec::new();
        }
        let mut events = Vec::new();
        let mut read = offset;
        // Invalid engine log bytes must not pin the cursor before later events.
        let mut line = Vec::new();
        loop {
            line.clear();
            match reader.read_until(b'\n', &mut line) {
                Ok(0) => break,
                Ok(n) => {
                    read += n as u64;
                    let line = String::from_utf8_lossy(&line);
                    if line.ends_with('\n') {
                        let whole = std::mem::take(&mut self.partial) + line.trim_end();
                        if let Some(event) = parse_line(&whole) {
                            events.push(event);
                        } else if let Some(reason) = parse_disconnect(&whole) {
                            events.push(Event::Disconnected(reason));
                        }
                    } else {
                        self.partial.push_str(&line);
                    }
                }
                Err(_) => break,
            }
        }
        self.current = Some((path, read));
        events
    }

    fn rescan_if_due(&mut self) {
        let now = Instant::now();
        if self
            .last_scan
            .is_some_and(|t| now.duration_since(t) < RESCAN)
        {
            return;
        }
        self.last_scan = Some(now);
        let Some(newest) = newest_log(&self.dir) else {
            return;
        };
        if self.current.as_ref().is_some_and(|(p, _)| *p == newest) {
            return;
        }
        self.select_log(newest);
    }

    fn select_log(&mut self, newest: PathBuf) {
        // Concurrent engine logs can alternate as the newest file. Never replay
        // a previous join or leave, or combine partial lines from different logs.
        if let Some((path, offset)) = self.current.take() {
            self.previous
                .insert(path, (offset, std::mem::take(&mut self.partial)));
        }
        let (offset, partial) = self.previous.remove(&newest).unwrap_or_default();
        self.current = Some((newest, offset));
        self.partial = partial;
    }
}

fn newest_log(dir: &Path) -> Option<PathBuf> {
    let mut best: Option<(std::time::SystemTime, PathBuf)> = None;
    for entry in std::fs::read_dir(dir).ok()?.flatten() {
        let path = entry.path();
        if !path.extension().map(|e| e == "log").unwrap_or(false) {
            continue;
        }
        let Ok(modified) = entry.metadata().and_then(|m| m.modified()) else {
            continue;
        };
        let replace = match &best {
            None => true,
            Some((t, _)) => modified > *t,
        };
        if replace {
            best = Some((modified, path));
        }
    }
    best.map(|(_, p)| p)
}

fn logs_dir() -> PathBuf {
    crate::profile::engine_data().join("files/appData/logs")
}

fn close_on_leave() -> bool {
    static ON: OnceLock<bool> = OnceLock::new();
    *ON.get_or_init(|| close_on_leave_for(std::env::var("TONIC_CLOSE_ON_LEAVE").ok().as_deref()))
}

pub fn set_close_on_leave(on: bool) {
    // Kept for callers building a control; the live pump reads the env once.
    let _ = on;
}

fn close_on_leave_for(v: Option<&str>) -> bool {
    matches!(v, Some("1") | Some("true") | Some("yes"))
}

/// How a log event changes the coarse control state. Disconnects are
/// transient state changes that preserve the active place; a rejoin moves
/// through `joining`/`in_game` and resets any previous disconnected/idle state.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum ActivityChange {
    Activity(&'static str, Option<u64>),
    State(&'static str),
    None,
}

fn activity_change(event: &Event) -> ActivityChange {
    match event {
        Event::Joined { place_id, .. } => ActivityChange::Activity("in_game", Some(*place_id)),
        Event::Joining { place_id, .. } => ActivityChange::Activity("joining", Some(*place_id)),
        Event::Left => ActivityChange::Activity("idle", None),
        Event::Disconnected(_) => ActivityChange::State("disconnected"),
        Event::Server { .. } | Event::LaunchStarted | Event::SettingsRefreshed => {
            ActivityChange::None
        }
    }
}

/// Poll the engine log once and act on whatever it said. Called every pump
/// housekeeping tick.
pub fn poll() {
    static WATCHER: Mutex<Option<Watcher>> = Mutex::new(None);
    let mut guard = WATCHER.lock().unwrap_or_else(|e| e.into_inner());
    let watcher = guard.get_or_insert_with(|| Watcher::new(logs_dir()));
    for event in watcher.poll() {
        match &event {
            Event::SettingsRefreshed => {
                println!("[game] settings refresh observed");
                crate::flag_reapply::note_engine_refresh();
            }
            Event::LaunchStarted => crate::game_launch::note_engine_start(),
            Event::Joined {
                place_id,
                universe_id,
                user_id: _,
            } => {
                println!("[game] joined place {place_id} (universe {universe_id})");
                crate::game_launch::note_join();
            }
            Event::Joining { job_id, place_id } => {
                println!("[game] joining server {job_id} of place {place_id}");
                crate::game_launch::note_join();
            }
            Event::Server { address, port } => {
                println!("[game] server {address}:{port}");
            }
            Event::Left => {
                println!("[game] left experience");
                if close_on_leave() {
                    println!("[game] TONIC_CLOSE_ON_LEAVE set; closing");
                    crate::android::looper::request_quit();
                }
            }
            Event::Disconnected(reason) => {
                println!("[game] disconnected: {reason}");
                crate::game_launch::note_disconnected();
            }
        }
        match activity_change(&event) {
            ActivityChange::Activity(state, place_id) => {
                crate::control::note_activity(state, place_id);
            }
            ActivityChange::State(state) => crate::control::note_state(state),
            ActivityChange::None => {}
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;

    const JOIN: &str = "2026-08-31T03:14:18.878Z,159.878708,bf08c6c0,6 [FLog::GameJoinLoadTime] \
         Report game_join_loadtime: sid:6baeb082-4060-42cf-85f4-e8282c7a8bfd, \
         clienttime:1788146058.128000021, join_time:1.2011154180000005454, referral_page:, \
         placeid:17625359962, userid:1826805362, universeid:6035872082, ";
    const UDMUX: &str = "2026-08-31T03:14:18.884Z,159.884491,bf08c6c0,7 [FLog::Network] \
         UDMUX Address = 128.116.51.33, Port = 50363 | RCC Server Address = 10.60.2.168, Port = 50363";
    const LEAVE: &str =
        "2026-08-31T03:14:53.310Z,194.310760,bd3bd6c0,6 [FLog::SingleSurfaceApp] leaveUGCGameInternal";

    #[test]
    fn the_engine_answering_a_launch_is_noticed() {
        let line = "2026-12-25T05:05:24.005Z,4.005000,55e2ed40,6,Info [FLog::NativeDM] \
             (messageBus callback): ... experience-launch request.";
        assert_eq!(parse_line(line), Some(Event::LaunchStarted));
        assert_eq!(activity_change(&Event::LaunchStarted), ActivityChange::None);
    }

    #[test]
    fn a_join_yields_every_id_on_the_line() {
        assert_eq!(
            parse_line(JOIN),
            Some(Event::Joined {
                place_id: 17625359962,
                universe_id: 6035872082,
                user_id: 1826805362,
            })
        );
    }

    #[test]
    fn joining_yields_the_job_id() {
        let line = "2026-08-31T03:14:17.000Z,1,a,6 [FLog::Output] ! Joining game \
                    '3182c122-8e1c-4f50-b0ac-6fb67ba0082f' place 17625359962 at 10.60.2.168";
        assert_eq!(
            parse_line(line),
            Some(Event::Joining {
                job_id: "3182c122-8e1c-4f50-b0ac-6fb67ba0082f".into(),
                place_id: 17625359962,
            })
        );
    }

    #[test]
    fn a_job_id_that_is_not_a_uuid_is_refused() {
        for bad in [
            "short",
            "../../etc/passwd",
            "3182c122 8e1c 4f50 b0ac 6fb67ba0082f!!",
        ] {
            let line = format!("[FLog::Output] ! Joining game '{bad}' place 1 at 10.0.0.1");
            assert_eq!(parse_line(&line), None, "{bad}");
        }
    }

    #[test]
    fn the_server_is_the_udmux_address_and_not_the_rcc_one() {
        assert_eq!(
            parse_line(UDMUX),
            Some(Event::Server {
                address: "128.116.51.33".into(),
                port: 50363
            })
        );
    }

    #[test]
    fn leaving_is_recognised() {
        assert_eq!(parse_line(LEAVE), Some(Event::Left));
    }

    #[test]
    fn a_disconnect_is_not_a_leave() {
        for line in [
            "2026-08-31T03:11:44.510Z,5.510133,409d16c0,6 [DFLog::SignalRCoreError] ID: 1 Disconnected - Websocket error: 401 Unauthorized",
            "2026-08-31T03:14:53.338Z,194.338837,bf08c6c0,6,Info [DFLog::NetworkClient] Client:Disconnect",
            "2026-08-31T03:16:55.333Z,316.333099,5b43f6c0,7 [FLog::Network] Disconnection Notification. Reason: 267",
        ] {
            assert_eq!(parse_line(line), None, "{line}");
        }
    }

    #[test]
    fn disconnects_are_reported_separately_from_leaves() {
        let client = "2026-08-31T03:14:53.338Z,194.338837,bf08c6c0,6,Info [DFLog::NetworkClient] Client:Disconnect";
        let kicked = "2026-08-31T03:16:55.333Z,316.333099,5b43f6c0,7 [FLog::Network] Disconnection Notification. Reason: 267";
        let kicked_304 = "2026-08-31T03:16:55.333Z,316.333099,5b43f6c0,7 [FLog::Network] Disconnection Notification. Reason: 304.";
        let websocket = "2026-08-31T03:11:44.510Z,5.510133,409d16c0,6 [DFLog::SignalRCoreError] ID: 1 Disconnected - Websocket error: 401 Unauthorized";
        assert_eq!(parse_disconnect(client), Some("Client:Disconnect".into()));
        assert_eq!(parse_disconnect(kicked), Some("267".into()));
        assert_eq!(parse_disconnect(kicked_304), Some("304".into()));
        assert_eq!(parse_disconnect(websocket), None);
        assert_eq!(parse_disconnect(LEAVE), None);
        assert_eq!(parse_disconnect(""), None);
    }

    #[test]
    fn a_disconnect_is_transient_while_leave_and_rejoin_transition_cleanly() {
        let disconnected = Event::Disconnected("Client:Disconnect".into());
        assert_eq!(
            activity_change(&disconnected),
            ActivityChange::State("disconnected")
        );
        let joining = Event::Joining {
            job_id: "3182c122-8e1c-4f50-b0ac-6fb67ba0082f".into(),
            place_id: 1818,
        };
        assert_eq!(
            activity_change(&joining),
            ActivityChange::Activity("joining", Some(1818))
        );
        let joined = Event::Joined {
            place_id: 1818,
            universe_id: 9,
            user_id: 123,
        };
        assert_eq!(
            activity_change(&joined),
            ActivityChange::Activity("in_game", Some(1818))
        );
        assert_eq!(
            activity_change(&Event::Left),
            ActivityChange::Activity("idle", None)
        );
        let client =
            "2026-08-31T03:14:53.338Z,194.338837,bf08c6c0,6,Info [DFLog::NetworkClient] Client:Disconnect";
        assert_eq!(
            parse_disconnect(client).as_deref(),
            Some("Client:Disconnect")
        );
        assert_eq!(parse_line(client), None);
    }

    #[test]
    fn the_watcher_reports_a_disconnect_when_the_line_lands() {
        let dir =
            std::env::temp_dir().join(format!("tonic-gamelog-disconnect-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        let log = dir.join("player.log");
        std::fs::write(&log, format!("{JOIN}\n")).unwrap();
        let mut w = Watcher::new(&dir);
        assert_eq!(w.poll().len(), 1);
        let line = "2026-08-31T03:16:55.333Z,316.333099,5b43f6c0,7 [FLog::Network] Disconnection Notification. Reason: 267\n";
        let mut f = std::fs::OpenOptions::new().append(true).open(&log).unwrap();
        f.write_all(line.as_bytes()).unwrap();
        assert_eq!(w.poll(), vec![Event::Disconnected("267".into())]);
        let websocket = "2026-08-31T03:11:44.510Z,5.510133,409d16c0,6 [DFLog::SignalRCoreError] ID: 1 Disconnected - Websocket error: 401 Unauthorized\n";
        let mut f = std::fs::OpenOptions::new().append(true).open(&log).unwrap();
        f.write_all(websocket.as_bytes()).unwrap();
        assert_eq!(w.poll(), Vec::new());
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn a_line_that_arrives_in_two_pieces_is_still_parsed() {
        let dir = std::env::temp_dir().join(format!("tonic-gamelog-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        let log = dir.join("session.log");
        let (head, tail) = JOIN.split_at(60);
        std::fs::write(&log, head).unwrap();
        let mut w = Watcher::new(&dir);
        assert_eq!(w.poll(), Vec::new());
        std::fs::write(&log, format!("{head}{tail}\n")).unwrap();
        assert_eq!(
            w.poll(),
            vec![Event::Joined {
                place_id: 17625359962,
                universe_id: 6035872082,
                user_id: 1826805362,
            }]
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn alternating_logs_do_not_replay_joins() {
        let dir = std::env::temp_dir().join(format!("tonic-alternating-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let a = dir.join("a.log");
        let b = dir.join("b.log");
        std::fs::write(&a, format!("{JOIN}\n")).unwrap();
        std::fs::write(&b, "unrelated\n").unwrap();
        let mut w = Watcher::new(&dir);
        w.last_scan = Some(Instant::now());
        w.select_log(a.clone());
        assert_eq!(w.poll().len(), 1);
        w.select_log(b);
        assert!(w.poll().is_empty());
        w.select_log(a);
        assert!(w.poll().is_empty());
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn invalid_log_bytes_do_not_hide_later_events() {
        let dir = std::env::temp_dir().join(format!("tonic-nonutf8-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let log = dir.join("player.log");
        let mut data = b"invalid \xff\n".to_vec();
        std::fs::write(&log, &data).unwrap();
        let mut watcher = Watcher::new(&dir);
        assert!(watcher.poll().is_empty());
        data.extend_from_slice(JOIN.as_bytes());
        data.push(b'\n');
        std::fs::write(&log, data).unwrap();
        assert!(matches!(watcher.poll().as_slice(), [Event::Joined { .. }]));
        assert!(watcher.poll().is_empty());
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn closing_on_leave_is_opt_in() {
        assert!(!close_on_leave_for(None));
        for off in ["0", "", "off", "no"] {
            assert!(!close_on_leave_for(Some(off)));
        }
        for on in ["1", "true", "yes"] {
            assert!(close_on_leave_for(Some(on)));
        }
    }

    #[test]
    fn a_refresh_is_an_event_and_a_failed_fetch_is_not() {
        let finished = "2026-08-24T02:40:30.525Z,120.525764,c616d6c0,6,Info \
             [FLog::DynamicFastVariableReloader] DynamicFastVariableReloader finished flag fetch. Tombstone status: invalid";
        let failed = "2026-08-02T04:25:33.438Z,120.438156,348886c0,6,Warning \
             [FLog::DynamicFastVariableReloader] Could not fetch settings";
        assert_eq!(parse_line(finished), Some(Event::SettingsRefreshed));
        assert_eq!(parse_line(failed), None);
    }

    #[test]
    fn the_watcher_reports_a_refresh_when_the_line_lands() {
        let dir =
            std::env::temp_dir().join(format!("tonic-gamelog-refresh-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        let log = dir.join("player.log");
        let line = "2026-08-24T02:40:30.525Z,120.525764,c616d6c0,6,Info \
             [FLog::DynamicFastVariableReloader] DynamicFastVariableReloader finished flag fetch. Tombstone status: invalid";
        std::fs::write(
            &log,
            "2026-08-24T02:40:30.489Z,120.4,c6,6 [FLog::Output] Settings Date header\n",
        )
        .unwrap();
        let mut w = Watcher::new(&dir);
        assert_eq!(w.poll(), Vec::new());
        let (head, tail) = line.split_at(40);
        std::fs::OpenOptions::new()
            .append(true)
            .open(&log)
            .unwrap()
            .write_all(head.as_bytes())
            .unwrap();
        assert_eq!(w.poll(), Vec::new());
        let mut f = std::fs::OpenOptions::new().append(true).open(&log).unwrap();
        f.write_all(tail.as_bytes()).unwrap();
        f.write_all(b"\n").unwrap();
        assert_eq!(w.poll(), vec![Event::SettingsRefreshed]);
        assert_eq!(w.poll(), Vec::new());
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn nothing_to_watch_is_not_a_failure() {
        let mut w = Watcher::new("/nonexistent/tonic/logs");
        assert_eq!(w.poll(), Vec::new());
        assert_eq!(w.poll(), Vec::new());
    }
}
