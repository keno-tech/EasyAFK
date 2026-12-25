//! `Game.launch` -> `nativeAppBridgeV2StartGameWithParam`: the Java half of a
//! join for a bring-up driven through the app bridge directly.
//!
//! Adapted from Cordial's `game_launch.rs` (GPL-3.0-or-later). Tonic boots the
//! app shell through the app bridge rather than Roblox's Java
//! `ActivityNativeMain`, so the Rust subscriber is armed by default.
//!
//! **Current engines answer `Game.launch` themselves**, and then a call from here
//! is a second join. It drops the connection the first one just made, or the
//! screen of a security check, and Roblox lets the account wait for a server. So
//! a launch waits here for the engine's own log line about it, and only one the
//! engine leaves unanswered is started from here.

use std::ffi::{c_char, c_int, c_void, CString};
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant};
use tonic_linker_sys::game_activity::StartGame;

use crate::roblox_abi::{resolve, HookId};

const GAME_LAUNCH: &str = "Game.launch";
const BUS: &str = "com/roblox/universalapp/messagebus/MessageBus";

extern "C" {
    fn cordial_messagebus_subscribe(
        f: *mut c_void,
        message_id: *const c_char,
        sink: Option<extern "C" fn(*const c_char)>,
        err: *mut c_char,
        n: usize,
    ) -> c_int;
    fn cordial_take_game_left() -> c_int;
}

struct Armed {
    start_game: usize,
    leave_game: Option<usize>,
    session: [Option<usize>; 4],
    start_app: Option<usize>,
    update_surface_app: Option<usize>,
    assets: String,
    width: i32,
    height: i32,
}

static ARMED: OnceLock<Armed> = OnceLock::new();
static PENDING: Mutex<Vec<String>> = Mutex::new(Vec::new());
static ARRIVED: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);
static LEAVE_ASKED: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);
static LEAVE: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);

/// Mocktail caps the pending launch queue at 8 and acknowledges duplicates
/// without queueing them again.
const MAX_PENDING_LAUNCHES: usize = 8;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum EnqueueOutcome {
    Enqueued,
    Duplicate,
    Full,
}

fn enqueue_pending(pending: &mut Vec<String>, payload: &str) -> EnqueueOutcome {
    if pending.iter().any(|queued| queued == payload) {
        return EnqueueOutcome::Duplicate;
    }
    if pending.len() >= MAX_PENDING_LAUNCHES {
        return EnqueueOutcome::Full;
    }
    pending.push(payload.to_owned());
    EnqueueOutcome::Enqueued
}

#[derive(Default)]
struct LeaveState {
    handled: bool,
}

impl LeaveState {
    const fn new() -> Self {
        Self { handled: false }
    }

    fn reset(&mut self) {
        self.handled = false;
    }

    fn claim(&mut self) -> bool {
        if self.handled {
            return false;
        }
        self.handled = true;
        true
    }
}

/// How long the engine gets to show that it answers a launch itself. It logs that
/// at once, but its log can reach the file a little later.
const ENGINE_ANSWER: Duration = Duration::from_secs(3);

/// When the engine last said it is starting a launch itself.
static ENGINE_STARTED: Mutex<Option<Instant>> = Mutex::new(None);

/// When [`tick`] first saw the queued launch, even if it could not start yet.
static WAITING_SINCE: Mutex<Option<Instant>> = Mutex::new(None);

/// The engine's log says it answers a `Game.launch` itself.
pub(crate) fn note_engine_start() {
    *ENGINE_STARTED.lock().unwrap_or_else(|e| e.into_inner()) = Some(Instant::now());
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Starter {
    Engine,
    Tonic,
    Undecided,
}

/// Who starts a launch that has waited since `since`. The engine can log its
/// answer just before the launch is seen here, so a recent one counts too.
fn starter(engine: Option<Instant>, since: Instant, now: Instant) -> Starter {
    if engine.is_some_and(|at| at + ENGINE_ANSWER >= since) {
        Starter::Engine
    } else if now.saturating_duration_since(since) >= ENGINE_ANSWER {
        Starter::Tonic
    } else {
        Starter::Undecided
    }
}

/// The wait for the engine begins when a launch arrives. Signing in and loading
/// the home screen can take longer than [`ENGINE_ANSWER`].
fn note_waiting(now: Instant) {
    WAITING_SINCE
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .get_or_insert(now);
}

/// Decide for the queued launches, and forget the engine's answer once it is used,
/// so it never counts for a later launch.
fn decide_starter(now: Instant) -> Starter {
    let mut since = WAITING_SINCE.lock().unwrap_or_else(|e| e.into_inner());
    let mut engine = ENGINE_STARTED.lock().unwrap_or_else(|e| e.into_inner());
    let decision = starter(*engine, *since.get_or_insert(now), now);
    if decision != Starter::Undecided {
        *since = None;
        *engine = None;
    }
    decision
}

static LEAVE_STATE: Mutex<LeaveState> = Mutex::new(LeaveState::new());
static ACTIVE_LAUNCH: Mutex<Option<String>> = Mutex::new(None);

fn clear_active_launch() {
    *ACTIVE_LAUNCH.lock().unwrap_or_else(|e| e.into_inner()) = None;
}

fn active_launch_matches(json: &str) -> bool {
    ACTIVE_LAUNCH
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .as_deref()
        == Some(json)
}

fn claim_leave_once() -> bool {
    let claimed = LEAVE_STATE
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .claim();
    if claimed {
        clear_active_launch();
    }
    claimed
}

fn reset_leave_state() {
    LEAVE_STATE
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .reset();
}

/// A joining/joined log transition or a dispatched launch begins a new game
/// session, so a later leave must be able to run cleanup again.
pub(crate) fn note_join() {
    reset_leave_state();
}

/// A log-detected disconnect ends the active launch even when the shell never
/// delivers `gameDidLeave`. Clearing the active payload lets a rejoin to the
/// same place dispatch again, while leaving the leave-cleanup guard untouched
/// so the next real leave still runs once.
pub(crate) fn note_disconnected() {
    clear_active_launch();
}

/// A server-targeted or private-server launch requested through the control
/// socket. Codes are credentials and are never logged.
#[derive(Clone, PartialEq, Eq)]
pub struct LaunchTarget {
    pub place_id: u64,
    pub job_id: Option<String>,
    pub access_code: Option<String>,
    pub link_code: Option<String>,
}

impl LaunchTarget {
    pub fn validate(&self) -> Result<(), String> {
        if self.place_id == 0 {
            return Err("placeId 0".into());
        }
        for (field, value) in [
            ("job_id", self.job_id.as_deref()),
            ("access_code", self.access_code.as_deref()),
            ("link_code", self.link_code.as_deref()),
        ] {
            if let Some(value) = value {
                tonic_core::ipc::validate_launch_field(field, value)?;
            }
        }
        Ok(())
    }

    fn carried_names(&self) -> Vec<&'static str> {
        let mut names = Vec::new();
        if self.job_id.is_some() {
            names.push("gameId");
        }
        if self.access_code.is_some() {
            names.push("accessCode");
        }
        if self.link_code.is_some() {
            names.push("linkCode");
        }
        names
    }
}

fn control_launch_payload(target: &LaunchTarget) -> Result<String, String> {
    target.validate()?;
    let mut fields: Vec<(&str, &str)> = Vec::new();
    if let Some(job_id) = target.job_id.as_deref() {
        fields.push(("gameId", job_id));
    }
    if let Some(access_code) = target.access_code.as_deref() {
        fields.push(("accessCode", access_code));
    }
    if let Some(link_code) = target.link_code.as_deref() {
        fields.push(("linkCode", link_code));
    }
    crate::deeplink::build_game_launch_payload(target.place_id, &fields)
}

static JOIN: Mutex<Option<LaunchTarget>> = Mutex::new(None);

pub fn arrived() -> bool {
    ARRIVED.load(std::sync::atomic::Ordering::Acquire)
}

extern "C" fn on_launch(json: *const c_char) {
    // SAFETY: the C side passes a NUL-terminated string valid for the call.
    let Some(raw) = (unsafe { crate::ffi_util::borrow_request(json) }) else {
        println!("[launch] {GAME_LAUNCH} published with a null payload");
        return;
    };
    let payload = raw.to_string_lossy().into_owned();
    if active_launch_matches(&payload) {
        println!(
            "[launch] duplicate active {GAME_LAUNCH} ignored ({} bytes)",
            payload.len()
        );
        return;
    }
    let outcome = {
        let mut pending = PENDING.lock().unwrap_or_else(|e| e.into_inner());
        enqueue_pending(&mut pending, &payload)
    };
    match outcome {
        EnqueueOutcome::Enqueued => ARRIVED.store(true, std::sync::atomic::Ordering::Release),
        EnqueueOutcome::Duplicate => println!(
            "[launch] duplicate queued {GAME_LAUNCH} ignored ({} bytes)",
            payload.len()
        ),
        EnqueueOutcome::Full => println!(
            "[launch] pending {GAME_LAUNCH} queue full ({MAX_PENDING_LAUNCHES}); ignored ({} bytes)",
            payload.len()
        ),
    }
}

pub fn arm(lib: tonic_linker_sys::Library, assets: &str, width: i32, height: i32) {
    if std::env::var_os("TONIC_NO_GAME_LAUNCH").is_some() {
        println!("  launch: not subscribing to {GAME_LAUNCH} (TONIC_NO_GAME_LAUNCH)");
        return;
    }
    let Some(start_game) = resolve(&lib, HookId::NativeAppBridgeV2StartGameWithParam) else {
        println!(
            "  launch: nativeAppBridgeV2StartGameWithParam is not exported; Play will do nothing"
        );
        return;
    };
    let Some(subscribe) = resolve(&lib, HookId::MessageBusDoSubscribeRaw) else {
        println!("  launch: MessageBus.doSubscribeRaw is not exported; Play will do nothing");
        return;
    };
    let leave_game = resolve(&lib, HookId::NativeAppBridgeV2LeaveGame).map(|p| p as usize);
    let session = SESSION_NATIVES.map(|hook| resolve(&lib, hook).map(|p| p as usize));
    let start_app = resolve(&lib, HookId::NativeAppBridgeV2StartAppWithParams).map(|p| p as usize);
    let update_surface_app = resolve(
        &lib,
        HookId::NativeAppBridgeV2UpdateSurfaceAppWithPlatformParams,
    )
    .map(|p| p as usize);
    if ARMED
        .set(Armed {
            start_game: start_game as usize,
            leave_game,
            session,
            start_app,
            update_surface_app,
            assets: assets.to_owned(),
            width,
            height,
        })
        .is_err()
    {
        println!("  launch: arm() called twice; keeping the first");
        return;
    }
    let id = CString::new(GAME_LAUNCH).expect("literal");
    let mut err = vec![0u8; 512];
    // SAFETY: `subscribe` is the resolved doSubscribeRaw export; buffers outlive the call.
    let rc = unsafe {
        cordial_messagebus_subscribe(
            subscribe,
            id.as_ptr(),
            Some(on_launch),
            err.as_mut_ptr() as *mut c_char,
            err.len(),
        )
    };
    if rc == 0 {
        println!("  launch: subscribed to {GAME_LAUNCH}");
    } else {
        let end = err.iter().position(|&b| b == 0).unwrap_or(err.len());
        println!(
            "  launch: subscribing to {GAME_LAUNCH} failed: {}",
            String::from_utf8_lossy(&err[..end])
        );
    }
}

const SESSION_NATIVES: [HookId; 4] = [
    HookId::NativeOnExperienceSessionResume,
    HookId::NativeOnFragmentStart,
    HookId::NativeOnExperienceSessionPause,
    HookId::NativeOnFragmentStop,
];

fn lifecycle() -> bool {
    static ON: OnceLock<bool> = OnceLock::new();
    *ON.get_or_init(|| std::env::var_os("TONIC_NO_GAME_LIFECYCLE").is_none())
}

fn session(armed: &Armed, which: &[usize]) {
    for &i in which {
        let name = SESSION_NATIVES[i].spec().short_name();
        let Some(native) = armed.session[i] else {
            println!("[launch] {name} is not exported; skipped");
            continue;
        };
        // SAFETY: `native` is a `()V` static native resolved from libroblox.so.
        match unsafe {
            tonic_linker_sys::game_activity::appbridge_leave_game(native as *mut c_void)
        } {
            Ok(()) => println!("[launch] {name}"),
            Err(e) => println!("[launch] {name} failed: {e}"),
        }
    }
}

pub fn request_leave() -> Result<(), String> {
    match ARMED.get() {
        None => Err("not armed (only under app-bridge bring-up)".into()),
        Some(a) if a.leave_game.is_none() => {
            Err("nativeAppBridgeV2LeaveGame is not exported".into())
        }
        Some(_) => {
            LEAVE_ASKED.store(true, std::sync::atomic::Ordering::Release);
            LEAVE.store(true, std::sync::atomic::Ordering::Release);
            Ok(())
        }
    }
}

pub fn request_join(target: LaunchTarget) -> Result<(), String> {
    if ARMED.get().is_none() {
        return Err("not armed (only under app-bridge bring-up)".into());
    }
    target.validate()?;
    *JOIN.lock().unwrap_or_else(|e| e.into_inner()) = Some(target);
    Ok(())
}

/// How long to wait after `LUA_HOME_PAGE_LOADED` for `HOME_PAGE_INTERACTIVE`
/// before treating the loaded home page as ready. The two notifications arrive
/// back-to-back on a healthy boot; a warm restarted shell may emit only the
/// former.
const HOME_PAGE_LOADED_SETTLE: Duration = Duration::from_millis(250);

static HOME_PAGE_LOADED_AT: Mutex<Option<(u32, Instant)>> = Mutex::new(None);

/// Elapsed time since the current app-shell boot first observed
/// `LUA_HOME_PAGE_LOADED`, keyed by `home_ready` so a `true -> false -> true`
/// transition between two polls still starts a fresh settle window.
fn home_page_loaded_elapsed(
    state: &mut Option<(u32, Instant)>,
    home_ready: u32,
    loaded: bool,
    now: Instant,
) -> Option<Duration> {
    if !loaded {
        *state = None;
        return None;
    }
    let started = match *state {
        Some((boot, started)) if boot == home_ready => started,
        _ => {
            *state = Some((home_ready, now));
            now
        }
    };
    Some(now.saturating_duration_since(started))
}

fn home_page_loaded_for(home_ready: u32) -> Option<Duration> {
    let mut at = HOME_PAGE_LOADED_AT
        .lock()
        .unwrap_or_else(|e| e.into_inner());
    home_page_loaded_elapsed(
        &mut at,
        home_ready,
        tonic_linker_sys::game_activity::home_page_loaded(),
        Instant::now(),
    )
}

fn should_dispatch_launch(
    needs_auth: bool,
    signed_in: bool,
    home_interactive: bool,
    home_ready: u32,
    home_page_loaded_for: Option<Duration>,
) -> bool {
    if !needs_auth {
        return true;
    }
    if !signed_in {
        return false;
    }
    if home_interactive {
        return true;
    }
    // Single-boot fallback: a warm shell can report LUA_HOME_PAGE_LOADED
    // without HOME_PAGE_INTERACTIVE. Only treat it as ready after Home has
    // been observed and the notification has settled.
    home_ready >= 1
        && home_page_loaded_for.is_some_and(|elapsed| elapsed >= HOME_PAGE_LOADED_SETTLE)
}

pub fn tick() {
    // A cold-start deeplink can make the app shell publish Game.launch before
    // it has finished signing in and before its home screen is interactive.
    // For an authenticated launch the engine confirms sign-in with DID_LOG_IN
    // and announces readiness with HOME_PAGE_INTERACTIVE; a StartGameParams
    // issued before then launches a DataModel that is immediately finalized
    // instead of joining. If the shell emits LUA_HOME_PAGE_LOADED without
    // HOME_PAGE_INTERACTIVE, a 250 ms settle fallback after Home treats the
    // loaded home page as ready. Guests keep the immediate path because
    // HOME_PAGE_INTERACTIVE may not fire on a guest/login screen.
    let needs_auth = crate::identity::enabled() && crate::identity::known();
    let home_ready = tonic_linker_sys::game_activity::home_ready();
    let launch_ready = should_dispatch_launch(
        needs_auth,
        crate::identity::engine_signed_in(),
        tonic_linker_sys::game_activity::home_interactive(),
        home_ready,
        home_page_loaded_for(home_ready),
    );
    let queued = !PENDING.lock().unwrap_or_else(|e| e.into_inner()).is_empty();
    if queued {
        note_waiting(Instant::now());
    }
    if launch_ready && queued {
        let starter = decide_starter(Instant::now());
        if starter != Starter::Undecided {
            let pending = std::mem::take(&mut *PENDING.lock().unwrap_or_else(|e| e.into_inner()));
            for json in pending {
                start(&json, starter);
            }
        }
    }
    if LEAVE.swap(false, std::sync::atomic::Ordering::Acquire) {
        let explicit = LEAVE_ASKED.swap(false, std::sync::atomic::Ordering::AcqRel);
        if claim_leave_once() {
            leave();
            if explicit {
                end_session();
            }
        } else {
            println!("[launch] duplicate leave request ignored");
        }
    }
    let target = JOIN.lock().unwrap_or_else(|e| e.into_inner()).take();
    if let Some(target) = target {
        crate::control::note_activity("joining", Some(target.place_id));
        match control_launch_payload(&target) {
            Ok(payload) => {
                println!(
                    "[launch] publishing {GAME_LAUNCH} for placeId {} carrying [{}]",
                    target.place_id,
                    target.carried_names().join(", ")
                );
                let lib = LIVE_LIB.lock().ok().and_then(|g| *g);
                match lib {
                    Some(lib) => {
                        // An explicit control-socket rejoin must be able to
                        // publish the same place again even when the previous
                        // launch is still marked active.
                        clear_active_launch();
                        if let Err(e) = publish_game_launch(lib, &payload) {
                            println!("[launch] could not publish {GAME_LAUNCH}: {e}");
                        }
                    }
                    None => println!("[launch] could not publish {GAME_LAUNCH}: library not armed"),
                }
            }
            Err(e) => println!("[launch] could not build {GAME_LAUNCH}: {e}"),
        }
    }
    // SAFETY: plain atomic exchange in the native shim.
    if unsafe { cordial_take_game_left() } != 0 {
        left();
    }
}

static LIVE_LIB: Mutex<Option<tonic_linker_sys::Library>> = Mutex::new(None);

pub fn arm_live(lib: tonic_linker_sys::Library) {
    *LIVE_LIB.lock().unwrap_or_else(|e| e.into_inner()) = Some(lib);
}

fn publish_message(
    lib: tonic_linker_sys::Library,
    message_id: &str,
    payload: &str,
) -> Result<(), String> {
    let Some(publish) = resolve(&lib, HookId::MessageBusPublishRaw) else {
        return Err("MessageBus.publishRaw is not exported".into());
    };
    // SAFETY: resolved publishRaw export; strings outlive the call.
    unsafe {
        tonic_linker_sys::game_activity::call_static_strings(publish, BUS, &[message_id, payload])
    }
}

/// Publish a `Game.launch` payload for the cold-start deeplink path (#151).
/// Returns whether the engine's message bus accepted the call, not whether a
/// join followed; the engine's own log says that. Tonic's own subscriber
/// receives it, and once sign-in and Home readiness allow, starts the game if the
/// engine did not.
pub(crate) fn publish_game_launch(
    lib: tonic_linker_sys::Library,
    payload: &str,
) -> Result<(), String> {
    publish_message(lib, GAME_LAUNCH, payload)
}

fn left() {
    if !lifecycle() {
        return;
    }
    let Some(armed) = ARMED.get() else { return };
    if !claim_leave_once() {
        println!("[launch] duplicate game-left callback ignored");
        return;
    }
    println!("[launch] game left; ending session and returning app surface");
    session(armed, &[2, 3]);
    leave();
    give_the_app_its_surface(armed);
}

fn end_session() {
    if !lifecycle() {
        return;
    }
    let Some(armed) = ARMED.get() else { return };
    session(armed, &[2, 3]);
    if std::env::var_os("TONIC_NO_APP_RESTART").is_none() {
        restart_app(armed);
    }
    give_the_app_its_surface(armed);
}

fn give_the_app_its_surface(armed: &Armed) {
    let Some(native) = armed.update_surface_app else {
        return;
    };
    // SAFETY: resolved UpdateSurfaceApp export; strings outlive the call.
    match unsafe {
        tonic_linker_sys::game_activity::appbridge_update_surface(
            native as *mut c_void,
            &armed.assets,
            armed.width,
            armed.height,
            false,
        )
    } {
        Ok(()) => println!("[launch] app surface redelivered"),
        Err(e) => println!("[launch] app surface redelivery failed: {e}"),
    }
}

fn restart_app(armed: &Armed) {
    let Some(native) = armed.start_app else {
        return;
    };
    // SAFETY: resolved StartApp export; strings outlive the call.
    match unsafe {
        tonic_linker_sys::game_activity::appbridge_start_app(
            native as *mut c_void,
            &armed.assets,
            armed.width,
            armed.height,
        )
    } {
        Ok(()) => println!("[launch] nativeAppBridgeV2StartAppWithParams returned"),
        Err(e) => println!("[launch] nativeAppBridgeV2StartAppWithParams failed: {e}"),
    }
}

fn leave() {
    let Some(native) = ARMED.get().and_then(|a| a.leave_game) else {
        return;
    };
    // SAFETY: resolved LeaveGame export.
    match unsafe { tonic_linker_sys::game_activity::appbridge_leave_game(native as *mut c_void) } {
        Ok(()) => println!("[launch] nativeAppBridgeV2LeaveGame returned"),
        Err(e) => println!("[launch] nativeAppBridgeV2LeaveGame failed: {e}"),
    }
}

fn start(json: &str, starter: Starter) {
    let Some(armed) = ARMED.get() else { return };
    if active_launch_matches(json) {
        println!("[launch] duplicate active {GAME_LAUNCH} ignored");
        return;
    }
    let (fields, carried, dropped) = match parse(json) {
        Ok(p) => p,
        Err(why) => {
            println!(
                "[launch] {GAME_LAUNCH} arrived ({} bytes) but was not used: {why}",
                json.len()
            );
            return;
        }
    };
    println!(
        "[launch] {GAME_LAUNCH} arrived: placeId {}, carrying [{}]{}",
        fields.place_id,
        carried.join(", "),
        if dropped.is_empty() {
            String::new()
        } else {
            format!(", not carried [{}]", dropped.join(", "))
        },
    );
    if starter == Starter::Engine {
        println!("[launch] the engine starts this one itself");
        began(armed, json);
        return;
    }
    // SAFETY: resolved StartGameWithParam export; fields strings outlive the call.
    match unsafe {
        tonic_linker_sys::game_activity::appbridge_start_game(
            armed.start_game as *mut c_void,
            &armed.assets,
            armed.width,
            armed.height,
            &fields,
        )
    } {
        Ok(rc) => {
            println!("[launch] nativeAppBridgeV2StartGameWithParam -> {rc}");
            began(armed, json);
        }
        Err(e) => println!("[launch] nativeAppBridgeV2StartGameWithParam failed: {e}"),
    }
}

/// A game session begins, whoever started it.
fn began(armed: &Armed, json: &str) {
    reset_leave_state();
    *ACTIVE_LAUNCH.lock().unwrap_or_else(|e| e.into_inner()) = Some(json.to_owned());
    if lifecycle() {
        session(armed, &[0, 1]);
    }
}

const STRING_KEYS: [&str; 13] = [
    "accessCode",
    "callId",
    "eventId",
    "gameId",
    "gameIdToExclude",
    "gameJoinContext",
    "isoContext",
    "joinAttemptId",
    "joinAttemptOrigin",
    "launchData",
    "linkCode",
    "referralPage",
    "reservedServerAccessCode",
];
const LONG_KEYS: [&str; 3] = ["placeId", "conversationId", "referredByPlayerId"];
const INT_KEYS: [&str; 1] = ["joinRequestType"];

pub(crate) fn parse(json: &str) -> Result<(StartGame, Vec<String>, Vec<String>), String> {
    let v: serde_json::Value = serde_json::from_str(json).map_err(|e| format!("not JSON: {e}"))?;
    let obj = v.as_object().ok_or("not a JSON object")?;
    let mut f = StartGame::default();
    let mut carried = Vec::new();
    let mut dropped = Vec::new();
    for (k, val) in obj {
        let k = k.as_str();
        if let Some(i) = STRING_KEYS.iter().position(|&s| s == k) {
            let s = match val {
                serde_json::Value::String(s) => s.clone(),
                serde_json::Value::Number(n) => n.to_string(),
                serde_json::Value::Null => String::new(),
                _ => return Err(format!("{k} is not a string")),
            };
            let slot = match i {
                0 => &mut f.access_code,
                1 => &mut f.call_id,
                2 => &mut f.event_id,
                3 => &mut f.game_id,
                4 => &mut f.game_id_to_exclude,
                5 => &mut f.game_join_context,
                6 => &mut f.iso_context,
                7 => &mut f.join_attempt_id,
                8 => &mut f.join_attempt_origin,
                9 => &mut f.launch_data,
                10 => &mut f.link_code,
                11 => &mut f.referral_page,
                _ => &mut f.reserved_server_access_code,
            };
            *slot = s;
        } else if LONG_KEYS.contains(&k) || INT_KEYS.contains(&k) {
            let n = match val {
                serde_json::Value::Number(n) => n.as_i64(),
                serde_json::Value::String(s) => s.parse::<i64>().ok(),
                _ => None,
            }
            .ok_or_else(|| format!("{k} is not an integer"))?;
            match k {
                "placeId" => f.place_id = n,
                "conversationId" => f.conversation_id = n,
                "referredByPlayerId" => f.referred_by_player_id = n,
                _ => {
                    f.join_request_type =
                        i32::try_from(n).map_err(|_| format!("{k} is out of range"))?
                }
            }
        } else {
            dropped.push(k.to_owned());
            continue;
        }
        carried.push(k.to_owned());
    }
    if f.place_id <= 0 {
        return Err("no placeId".into());
    }
    Ok((f, carried, dropped))
}

#[cfg(test)]
mod tests {
    use super::*;

    static STATE_TEST_LOCK: Mutex<()> = Mutex::new(());

    #[test]
    fn a_launch_the_engine_answers_is_not_started_twice() {
        let seen = Instant::now() + Duration::from_secs(60);
        let soon = seen + Duration::from_millis(50);
        let late = seen + ENGINE_ANSWER;
        assert_eq!(starter(None, seen, soon), Starter::Undecided);
        assert_eq!(starter(Some(soon), seen, soon), Starter::Engine);
        // Logged a moment before the launch was seen here.
        let before = seen - Duration::from_secs(2);
        assert_eq!(starter(Some(before), seen, soon), Starter::Engine);
        // An engine that stays silent still gets its launch, but not at once.
        assert_eq!(starter(None, seen, late), Starter::Tonic);
        // The answer to an older launch says nothing about this one.
        let old = seen - ENGINE_ANSWER - Duration::from_millis(1);
        assert_eq!(starter(Some(old), seen, soon), Starter::Undecided);
        assert_eq!(starter(Some(old), seen, late), Starter::Tonic);
    }

    #[test]
    fn an_engine_answer_counts_for_one_launch_only() {
        let _guard = STATE_TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        *WAITING_SINCE.lock().unwrap() = None;
        *ENGINE_STARTED.lock().unwrap() = None;
        let now = Instant::now();
        assert_eq!(decide_starter(now), Starter::Undecided);
        note_engine_start();
        assert_eq!(decide_starter(now), Starter::Engine);
        assert_eq!(decide_starter(now), Starter::Undecided);
        assert_eq!(decide_starter(now + ENGINE_ANSWER), Starter::Tonic);
        assert_eq!(decide_starter(now + ENGINE_ANSWER), Starter::Undecided);
        // The home screen took a minute, long after the engine answered.
        *WAITING_SINCE.lock().unwrap() = None;
        note_waiting(now);
        note_engine_start();
        let ready = now + Duration::from_secs(60);
        note_waiting(ready);
        assert_eq!(decide_starter(ready), Starter::Engine);
    }

    #[test]
    fn disconnect_and_explicit_rejoin_clear_the_active_launch_without_claiming_leave() {
        let _guard = STATE_TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        let payload = r#"{"placeId":1818}"#;
        clear_active_launch();
        reset_leave_state();
        PENDING.lock().unwrap().clear();
        *ACTIVE_LAUNCH.lock().unwrap_or_else(|e| e.into_inner()) = Some(payload.to_owned());

        // While active, the same payload is still rejected as a duplicate.
        assert!(active_launch_matches(payload));
        let payload_c = CString::new(payload).unwrap();
        on_launch(payload_c.as_ptr());
        assert!(
            PENDING.lock().unwrap().is_empty(),
            "duplicate active launch must not be queued"
        );

        // A disconnect clears the active launch without consuming leave cleanup.
        note_disconnected();
        assert!(!active_launch_matches(payload));
        on_launch(payload_c.as_ptr());
        assert_eq!(
            PENDING.lock().unwrap().as_slice(),
            &[payload.to_owned()],
            "same place launch is accepted after a disconnect"
        );
        assert!(claim_leave_once(), "disconnect did not claim leave cleanup");
        assert!(!claim_leave_once(), "duplicate leave cleanup stays ignored");

        // An explicit control-socket rejoin clears the guard before publishing.
        reset_leave_state();
        PENDING.lock().unwrap().clear();
        *ACTIVE_LAUNCH.lock().unwrap_or_else(|e| e.into_inner()) = Some(payload.to_owned());
        assert!(active_launch_matches(payload));
        clear_active_launch();
        on_launch(payload_c.as_ptr());
        assert_eq!(
            PENDING.lock().unwrap().as_slice(),
            &[payload.to_owned()],
            "explicit rejoin publishes the same payload again"
        );
        assert!(
            claim_leave_once(),
            "a rejoin leaves leave cleanup available again"
        );
        assert!(!claim_leave_once());

        PENDING.lock().unwrap().clear();
        clear_active_launch();
        reset_leave_state();
        ARRIVED.store(false, std::sync::atomic::Ordering::Release);
    }

    #[test]
    fn pending_launches_are_deduplicated_and_capped_at_eight() {
        let mut pending = Vec::new();
        assert_eq!(
            enqueue_pending(&mut pending, r#"{"placeId":1818}"#),
            EnqueueOutcome::Enqueued
        );
        assert_eq!(
            enqueue_pending(&mut pending, r#"{"placeId":1818}"#),
            EnqueueOutcome::Duplicate
        );
        assert_eq!(pending.len(), 1);
        for place in 2..=8 {
            assert_eq!(
                enqueue_pending(&mut pending, &format!(r#"{{"placeId":{place}}}"#)),
                EnqueueOutcome::Enqueued
            );
        }
        assert_eq!(pending.len(), MAX_PENDING_LAUNCHES);
        assert_eq!(
            enqueue_pending(&mut pending, r#"{"placeId":9}"#),
            EnqueueOutcome::Full
        );
        assert_eq!(pending.len(), MAX_PENDING_LAUNCHES);
        assert_eq!(pending[0], r#"{"placeId":1818}"#);
        assert_eq!(pending[7], r#"{"placeId":8}"#);
    }

    #[test]
    fn leave_cleanup_is_claimed_once_until_a_new_join_resets_it() {
        let mut state = LeaveState::new();
        assert!(state.claim());
        assert!(!state.claim(), "duplicate leave callback is ignored");
        state.reset();
        assert!(state.claim(), "a rejoin can leave again");
        assert!(!state.claim());
    }

    #[test]
    fn the_deep_link_payload_is_carried_whole() {
        let (f, carried, dropped) = parse(
            r#"{"placeId":1818,"referralPage":"DeepLink","joinAttemptId":"00000000-0000-0000-0000-000000000000"}"#,
        )
        .unwrap();
        assert_eq!(f.place_id, 1818);
        assert_eq!(f.referral_page, "DeepLink");
        assert_eq!(f.join_request_type, 0);
        assert_eq!(carried.len(), 3);
        assert!(dropped.is_empty());
    }

    #[test]
    fn control_launch_payload_carries_server_and_private_codes() {
        let target = LaunchTarget {
            place_id: 1818,
            job_id: Some("server-abc".into()),
            access_code: Some("access-secret".into()),
            link_code: Some("link-secret".into()),
        };
        let payload = control_launch_payload(&target).unwrap();
        let v: serde_json::Value = serde_json::from_str(&payload).unwrap();
        assert_eq!(v["placeId"], 1818);
        assert_eq!(v["referralPage"], "DeepLink");
        assert_eq!(v["gameId"], "server-abc");
        assert_eq!(v["accessCode"], "access-secret");
        assert_eq!(v["linkCode"], "link-secret");
        let id = v["joinAttemptId"].as_str().unwrap();
        assert_eq!(id.len(), 36);
        let (f, carried, dropped) = parse(&payload).unwrap();
        assert_eq!(f.place_id, 1818);
        assert_eq!(f.game_id, "server-abc");
        assert_eq!(f.access_code, "access-secret");
        assert_eq!(f.link_code, "link-secret");
        assert!(dropped.is_empty(), "all keys carried: {carried:?}");

        let place_only = control_launch_payload(&LaunchTarget {
            place_id: 1818,
            job_id: None,
            access_code: None,
            link_code: None,
        })
        .unwrap();
        let v: serde_json::Value = serde_json::from_str(&place_only).unwrap();
        assert_eq!(v["placeId"], 1818);
        assert!(v.get("gameId").is_none());
        assert!(v.get("accessCode").is_none());
        assert!(v.get("linkCode").is_none());
    }

    #[test]
    fn control_launch_validation_is_bounded_and_never_echoes_codes() {
        let base = LaunchTarget {
            place_id: 1818,
            job_id: None,
            access_code: None,
            link_code: None,
        };
        assert!(base.validate().is_ok());

        let zero = LaunchTarget {
            place_id: 0,
            ..base.clone()
        };
        assert!(zero.validate().is_err());

        for (field, bad, target) in [
            (
                "job_id",
                "",
                LaunchTarget {
                    job_id: Some(String::new()),
                    ..base.clone()
                },
            ),
            (
                "access_code",
                "secret\nvalue",
                LaunchTarget {
                    access_code: Some("secret\nvalue".into()),
                    ..base.clone()
                },
            ),
            (
                "link_code",
                "link-secret",
                LaunchTarget {
                    link_code: Some(format!(
                        "{}{}",
                        "x".repeat(tonic_core::ipc::MAX_LAUNCH_FIELD_BYTES),
                        "link-secret"
                    )),
                    ..base.clone()
                },
            ),
        ] {
            let err = target.validate().unwrap_err();
            assert!(err.contains(field), "{field}: {err}");
            if !bad.is_empty() {
                assert!(!err.contains("secret"), "{field}: {err}");
                assert!(!err.contains("value"), "{field}: {err}");
            }
        }
        let target = LaunchTarget {
            access_code: Some("secret\nvalue".into()),
            ..base
        };
        let err = control_launch_payload(&target).unwrap_err();
        assert!(!err.contains("secret"), "{err}");
    }

    #[test]
    fn a_key_with_no_accessor_is_named_and_not_mapped() {
        let (f, _, dropped) =
            parse(r#"{"placeId":"1818","instanceId":"abc","isPlayTogetherGame":false}"#).unwrap();
        assert_eq!(f.place_id, 1818);
        assert_eq!(f.game_id, "");
        assert_eq!(
            dropped,
            vec!["instanceId".to_string(), "isPlayTogetherGame".to_string()]
        );
    }

    #[test]
    fn a_payload_without_a_place_is_refused() {
        assert!(parse(r#"{"referralPage":"DeepLink"}"#).is_err());
        assert!(parse("not json").is_err());
        assert!(parse("[]").is_err());
    }

    #[test]
    fn a_number_of_the_wrong_shape_is_refused_rather_than_zeroed() {
        assert!(parse(r#"{"placeId":1818,"joinRequestType":"soon"}"#).is_err());
        assert!(parse(r#"{"placeId":{"id":1818}}"#).is_err());
    }

    #[test]
    fn a_guest_launches_immediately_but_a_signed_in_launch_waits_for_home_and_login() {
        assert!(should_dispatch_launch(false, false, false, 0, None));
        assert!(should_dispatch_launch(false, true, false, 0, None));
        assert!(!should_dispatch_launch(true, false, true, 1, None));
        assert!(!should_dispatch_launch(true, true, false, 0, None));
        assert!(!should_dispatch_launch(true, true, false, 1, None));
        assert!(should_dispatch_launch(true, true, true, 0, None));
        assert!(should_dispatch_launch(true, true, true, 1, None));
    }

    #[test]
    fn a_signed_in_launch_falls_back_to_a_settled_lua_home_page_load_after_home() {
        assert!(!should_dispatch_launch(
            true,
            true,
            false,
            0,
            Some(HOME_PAGE_LOADED_SETTLE)
        ));
        assert!(!should_dispatch_launch(
            true,
            true,
            false,
            1,
            Some(HOME_PAGE_LOADED_SETTLE - Duration::from_millis(1))
        ));
        assert!(should_dispatch_launch(
            true,
            true,
            false,
            1,
            Some(HOME_PAGE_LOADED_SETTLE)
        ));
        assert!(!should_dispatch_launch(
            true,
            false,
            false,
            1,
            Some(HOME_PAGE_LOADED_SETTLE)
        ));
    }

    #[test]
    fn a_new_home_ready_generation_restarts_the_home_page_settle_timer() {
        let start = Instant::now();
        let mut state = None;
        assert_eq!(
            home_page_loaded_elapsed(&mut state, 1, true, start),
            Some(Duration::ZERO)
        );
        let settled = start + HOME_PAGE_LOADED_SETTLE;
        assert_eq!(
            home_page_loaded_elapsed(&mut state, 1, true, settled),
            Some(HOME_PAGE_LOADED_SETTLE)
        );
        // Even when the loaded flag stayed true across the poll interval, a
        // new home_ready generation must not inherit the previous timestamp.
        assert_eq!(
            home_page_loaded_elapsed(&mut state, 2, true, settled),
            Some(Duration::ZERO)
        );
        assert!(!should_dispatch_launch(
            true,
            true,
            false,
            2,
            home_page_loaded_elapsed(&mut state, 2, true, settled)
        ));
        // An observed false still clears the timer, and the next true starts
        // a new window for the same generation.
        assert_eq!(
            home_page_loaded_elapsed(&mut state, 2, false, settled),
            None
        );
        assert!(state.is_none());
        assert_eq!(
            home_page_loaded_elapsed(&mut state, 2, true, settled),
            Some(Duration::ZERO)
        );
    }
}
