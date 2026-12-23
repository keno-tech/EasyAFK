//! Engine-side delivery of validated `roblox://` / `roblox-player://` links.
//!
//! Pure validation and translation live in `tonic_core::deeplink`; this module
//! adapts Cordial's runtime `deeplink.rs` delivery path (GPL-3.0-or-later) to
//! Tonic's `tonic-linker-sys` bindings.

use std::ffi::c_void;
use tonic_core::deeplink::{translate, Translated};

use crate::roblox_abi::{resolve, HookId};
pub use tonic_core::deeplink::{validate, JoinUrl};

/// `com.roblox.universalapp.linking.JNIBaseUrlProtocol`.
const BASE_URL: &str = "com/roblox/universalapp/linking/JNIBaseUrlProtocol";
/// `com.roblox.universalapp.linking.JNIWebLoginProtocol`.
const WEB_LOGIN: &str = "com/roblox/universalapp/linking/JNIWebLoginProtocol";
/// `com.roblox.universalapp.messagebus.MessageBus`.
const BUS: &str = "com/roblox/universalapp/messagebus/MessageBus";
const DETECT_URL: &str = "Linking.detectURL";
const GAME_LAUNCH: &str = "Game.launch";

#[derive(Debug, PartialEq, Eq)]
pub enum Outcome {
    Claimed(&'static str),
    Published,
    /// Waiting for the app shell to sign in, and published by [`tick`] when it
    /// has. Whether it joined is in the engine's own log, not in a report here.
    Held,
    NoSurface,
}

pub fn deliver(lib: tonic_linker_sys::Library, url: &JoinUrl) -> Outcome {
    println!("[deeplink] delivering {}", url.describe());

    let translated = translate(url);
    let url = match &translated {
        Translated::AsIs => url,
        Translated::To {
            url: rewritten,
            dropped,
        } => {
            println!(
                "[deeplink] translated desktop link to {}",
                rewritten.describe()
            );
            if !dropped.is_empty() {
                println!(
                    "[deeplink] launcher URL parameters not carried: {}",
                    dropped.join(", ")
                );
            }
            rewritten
        }
        Translated::Refused(why) => {
            println!("[deeplink] not translating this link: {why}");
            url
        }
    };

    if url.scheme() == "roblox-player" {
        println!(
            "[deeplink] warning: engine link pattern expects roblox:// or robloxmobile://, \
             so a roblox-player:// link is not expected to join"
        );
    }

    if std::env::var_os("TONIC_DEEPLINK_PROBE").is_some() {
        probe(lib);
    }

    let mut any_surface = false;
    for (class, tag, init_hook, handle_hook) in [
        (
            BASE_URL,
            "JNIBaseUrlProtocol",
            HookId::JniBaseUrlProtocolInit,
            HookId::JniBaseUrlProtocolMaybeHandleColdStartProtocolLaunch,
        ),
        (
            WEB_LOGIN,
            "JNIWebLoginProtocol",
            HookId::JniWebLoginProtocolInit,
            HookId::JniWebLoginProtocolMaybeHandleColdStartProtocolLaunch,
        ),
    ] {
        if let Some(f) = resolve(&lib, init_hook) {
            // SAFETY: `f` is the resolved protocol init export from libroblox.so.
            match unsafe { tonic_linker_sys::game_activity::protocol_init(f, class) } {
                Ok(()) => println!("[deeplink] {tag}.init ok"),
                Err(e) => println!("[deeplink] {tag}.init failed: {e}"),
            }
        }
        let Some(f) = resolve(&lib, handle_hook) else {
            println!("[deeplink] {tag}.maybeHandleColdStartProtocolLaunch is not exported");
            continue;
        };
        any_surface = true;
        // SAFETY: `f` is the resolved cold-start protocol export from libroblox.so.
        match unsafe {
            tonic_linker_sys::game_activity::cold_start_protocol_launch(f, class, url.expose())
        } {
            Ok(true) => {
                println!("[deeplink] {tag} took the link");
                return Outcome::Claimed(tag);
            }
            Ok(false) => println!("[deeplink] {tag} did not claim this link"),
            Err(e) => println!("[deeplink] {tag} failed: {e}"),
        }
    }

    // Neither claimed it, so it goes on the message bus, which is where the
    // engine's own deep-link handling lives. The engine parses the URL itself
    // against `FStringGameLaunchLinkURL`, so Tonic does not have to understand
    // it.
    //
    // **Unless the publish is held until the app shell has signed in, which is
    // now the default.** Published here, the link is evaluated at
    // `APP_READY PlatformAccountRouter`, and on a profile whose sign-in is
    // restored that is 350-450 ms *before* the restored session's `DID_LOG_IN`:
    // the shell finds nobody signed in and drops the link (issue #151). So the
    // link waits for `DID_LOG_IN` and is published then, once, by [`tick`],
    // directly as `Game.launch`. `TONIC_DEEPLINK_COLD_PUBLISH=1` restores the
    // cold-start publish as the control. A link carrying a sign-in `ticket` is
    // not held: the ticket exists to sign in, so waiting for the sign-in first
    // would make it useless.
    let hold = hold_cold_start(
        url,
        std::env::var_os("TONIC_DEEPLINK_COLD_PUBLISH").is_some(),
    );
    if hold {
        if resolve(&lib, HookId::MessageBusPublishRaw).is_some() {
            any_surface = true;
        } else {
            println!("[deeplink] MessageBus.publishRaw is not exported by this build");
        }
    } else if publish_url(lib, url, "cold start") {
        any_surface = true;
    }
    if !any_surface {
        return Outcome::NoSurface;
    }
    if hold {
        arm(lib, url, Stage::AwaitingSignIn);
        println!("[deeplink] held until the app shell has signed in; it is published then (#151)");
        return Outcome::Held;
    }
    // Reading the result back is deferred, not the publish. The bus takes the
    // message at cold start and the app shell acts on it when it comes up, so
    // the answer does not exist yet at this point in the sequence; [`tick`]
    // reports it once `APP_READY` arrives.
    arm(lib, url, Stage::Published);
    println!("[deeplink] handed to the engine; the app shell will act on it when it starts");
    Outcome::Published
}

/// Whether a cold-start link is held for `DID_LOG_IN`. A link carrying a
/// sign-in `ticket` is never held, and `TONIC_DEEPLINK_COLD_PUBLISH=1` restores
/// the old cold-start publish for a control run.
fn hold_cold_start(url: &JoinUrl, cold_publish: bool) -> bool {
    !cold_publish && !url.parameter_names().contains(&"ticket")
}

/// The link, waiting for something to confirm the engine acted on it, or for
/// sign-in to publish it.
///
/// A `Mutex` rather than a channel because there is exactly one of these per
/// process and it is consumed once: the looper takes it, reports, and leaves
/// `None` behind, so the second and third `APP_READY` of an ordinary launch
/// cannot report the same link three times.
static ARMED: std::sync::Mutex<Option<(tonic_linker_sys::Library, JoinUrl, Stage)>> =
    std::sync::Mutex::new(None);

/// Where the armed link is. A held link is published by [`tick`] as
/// `Game.launch`, and not reported afterwards: reading back the payload Tonic
/// itself just published would prove nothing, and the engine's own log says
/// whether it joined. A held link that falls back to `Linking.detectURL` is
/// reported a pass later, so the `Game.launch` it may produce has landed first.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Stage {
    AwaitingSignIn,
    Published,
}

/// Set by the engine's `DID_LOG_IN`, read by the looper thread. A restored
/// session reports one too, a few hundred milliseconds after the shell is up,
/// and that late arrival is the whole of #151.
static SIGNED_IN: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);

/// Called from [`crate::identity::observe_login`] on the engine's own thread,
/// so like [`on_app_ready`] it only raises a flag.
pub fn note_sign_in() {
    SIGNED_IN.store(true, std::sync::atomic::Ordering::Release);
}

/// Said once, so a profile that is not signed in at all says why it is still
/// on the landing page rather than saying nothing.
static SAID_WAITING: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);

/// Set by the engine's own `APP_READY`, read by the looper thread.
static APP_READY: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);

extern "C" fn on_app_ready(_state: *const std::ffi::c_char) {
    APP_READY.store(true, std::sync::atomic::Ordering::Release);
}

/// Only report lifecycle flags, never the armed link or its parameters.
pub(crate) fn report_progress() {
    use std::sync::atomic::Ordering::Acquire;
    println!(
        "[progress] ready={} signed_in={} launch_received={}",
        APP_READY.load(Acquire),
        SIGNED_IN.load(Acquire),
        crate::game_launch::arrived()
    );
}

fn arm(lib: tonic_linker_sys::Library, url: &JoinUrl, stage: Stage) {
    *ARMED.lock().unwrap_or_else(|e| e.into_inner()) = Some((lib, url.clone(), stage));
    tonic_linker_sys::game_activity::app_ready_set_sink(Some(on_app_ready));
}

/// What a held link should do once the shell is up.
#[derive(Debug, PartialEq, Eq)]
enum HeldAction {
    Wait,
    PublishGameLaunch(String),
    PublishLink(Option<String>),
}

/// Decide the next step for a held link without touching the engine. A
/// non-`experiences/start` link (or one with a key `Game.launch` cannot carry)
/// falls back to `Linking.detectURL`; `TONIC_DEEPLINK_NO_PUBLISH` suppresses
/// the direct `Game.launch` as well as the fallback.
fn held_action(url: &JoinUrl, signed_in: bool, no_publish: bool) -> HeldAction {
    if !signed_in {
        return HeldAction::Wait;
    }
    if no_publish {
        return HeldAction::PublishLink(None);
    }
    match game_launch_payload(url.expose()) {
        Ok(payload) => HeldAction::PublishGameLaunch(payload),
        Err(why) => HeldAction::PublishLink(Some(why)),
    }
}

/// Called from the looper each pass. Does nothing at all until the engine has
/// reported `APP_READY` and a link is waiting.
///
/// A link [`deliver`] held for the sign-in is published here, once; any other
/// link is only reported, never re-delivered. Publishing a second time produces
/// a second `Game.launch` with a second `joinAttemptId` — measured — and two
/// join attempts for one click is a worse failure than a slow one.
pub fn tick() {
    // A latch rather than an exchange: a held link has to keep waiting after
    // the first `APP_READY` until `DID_LOG_IN` arrives. Once `ARMED` is taken
    // and consumed, every later call returns at the `None` below.
    if !APP_READY.load(std::sync::atomic::Ordering::Acquire) {
        return;
    }
    let taken = ARMED.lock().unwrap_or_else(|e| e.into_inner()).take();
    let Some((lib, url, stage)) = taken else {
        return;
    };

    if stage == Stage::AwaitingSignIn {
        let action = held_action(
            &url,
            SIGNED_IN.load(std::sync::atomic::Ordering::Acquire),
            std::env::var_os("TONIC_DEEPLINK_NO_PUBLISH").is_some(),
        );
        match action {
            HeldAction::Wait => {
                if !SAID_WAITING.swap(true, std::sync::atomic::Ordering::Relaxed) {
                    println!(
                        "[deeplink] the app shell is up and not yet signed in; the link waits for \
                         the sign-in"
                    );
                }
                *ARMED.lock().unwrap_or_else(|e| e.into_inner()) = Some((lib, url, stage));
                return;
            }
            HeldAction::PublishGameLaunch(payload) => {
                if publish_game_launch(lib, &payload) {
                    println!("[deeplink] signed in; published {GAME_LAUNCH} for the place (#151)");
                    return;
                }
            }
            HeldAction::PublishLink(why) => {
                if let Some(why) = why {
                    println!(
                        "[deeplink] not publishing {GAME_LAUNCH} directly: {why}; publishing the link \
                         instead"
                    );
                }
            }
        }
        publish_url(lib, &url, "after sign-in");
        *ARMED.lock().unwrap_or_else(|e| e.into_inner()) = Some((lib, url, Stage::Published));
        return;
    }

    let launched =
        resolve(&lib, HookId::MessageBusGetLastRaw).and_then(|f| read_last(f, GAME_LAUNCH));
    if launched.is_none() && crate::game_launch::arrived() {
        println!(
            "[deeplink] the app shell asked to launch an experience; Game.launch reached the app-bridge subscriber"
        );
        return;
    }
    match launched {
        Some(_) => println!(
            "[deeplink] the app shell asked to launch an experience; the link reached the engine"
        ),
        None => println!(
            "[deeplink] app shell is up; no Game.launch observed (may require sign-in or more time)"
        ),
    }
}

fn publish_url(lib: tonic_linker_sys::Library, url: &JoinUrl, phase: &str) -> bool {
    let Some(publish) = resolve(&lib, HookId::MessageBusPublishRaw) else {
        println!("[deeplink] MessageBus.publishRaw is not exported by this build");
        return false;
    };
    let payload = format!("{{\"url\":\"{}\"}}", escape_json(url.expose()));
    if std::env::var_os("TONIC_DEEPLINK_NO_PUBLISH").is_some() {
        println!("[deeplink] ({phase}) not publishing (TONIC_DEEPLINK_NO_PUBLISH)");
        return true;
    }
    // SAFETY: `publish` is the resolved MessageBus.publishRaw export and both
    // strings outlive the call.
    match unsafe {
        tonic_linker_sys::game_activity::call_static_strings(publish, BUS, &[DETECT_URL, &payload])
    } {
        Ok(()) => println!("[deeplink] ({phase}) published {DETECT_URL}"),
        Err(e) => {
            println!("[deeplink] ({phase}) publishing {DETECT_URL} failed: {e}");
            return false;
        }
    }
    true
}

/// The `Game.launch` payload a `roblox://experiences/start` link stands for,
/// in the shape the app shell itself publishes for a deep link
/// (`{"placeId":…,"referralPage":"DeepLink","joinAttemptId":…}`), with the
/// server-selecting keys the link can carry under `StartGameParams`' names. A
/// key with no such field refuses the payload rather than being dropped: a
/// join into a different server from the one asked for is worse than none.
///
/// Only an `experiences/start` link: another path with a `placeId` in it asks
/// for something other than a join, and refusing publishes it as
/// `Linking.detectURL` instead.
fn game_launch_payload(url: &str) -> Result<String, String> {
    let rest = url
        .split_once(':')
        .map_or("", |(_, r)| r.trim_start_matches('/'));
    let (path, query) = rest.split_once('?').ok_or("the link has no query")?;
    if !path
        .trim_end_matches('/')
        .eq_ignore_ascii_case("experiences/start")
    {
        return Err("the link is not an experiences/start link".into());
    }
    let mut place: Option<u64> = None;
    let mut fields: Vec<(&'static str, String)> = Vec::new();
    for pair in query.split('&').filter(|p| !p.is_empty()) {
        let (key, raw) = pair.split_once('=').ok_or("a query key has no value")?;
        let value = percent_decode(raw)?;
        let name = match key.to_ascii_lowercase().as_str() {
            "placeid" => {
                place = Some(
                    value
                        .parse()
                        .map_err(|_| "placeId is not a number".to_string())?,
                );
                continue;
            }
            "accesscode" => "accessCode",
            "linkcode" => "linkCode",
            "reservedserveraccesscode" => "reservedServerAccessCode",
            "joinattemptid" => "joinAttemptId",
            "joinattemptorigin" => "joinAttemptOrigin",
            "launchdata" => "launchData",
            "gameinstanceid" => "gameId",
            _ => {
                return Err(format!(
                    "the link carries {key}, which Game.launch has no field for"
                ))
            }
        };
        fields.push((name, value));
    }
    let place = place.filter(|&p| p > 0).ok_or("the link names no place")?;
    let borrowed: Vec<(&str, &str)> = fields.iter().map(|(k, v)| (*k, v.as_str())).collect();
    build_game_launch_payload(place, &borrowed)
}

/// Build the `Game.launch` JSON payload shared by deep links and the control
/// plane: `placeId`, `referralPage`, the supplied server-selecting fields and a
/// fresh `joinAttemptId` when the caller did not carry one.
pub(crate) fn build_game_launch_payload(
    place: u64,
    fields: &[(&str, &str)],
) -> Result<String, String> {
    if place == 0 {
        return Err("the link names no place".into());
    }
    let mut json = format!("{{\"placeId\":{place},\"referralPage\":\"DeepLink\"");
    for (k, v) in fields {
        json.push_str(&format!(",\"{k}\":\"{}\"", escape_json(v)));
    }
    if !fields.iter().any(|(k, _)| *k == "joinAttemptId") {
        json.push_str(&format!(",\"joinAttemptId\":\"{}\"", join_attempt_id()?));
    }
    json.push('}');
    Ok(json)
}

/// A random version-4 UUID, the shape the engine mints for a deep link's
/// `joinAttemptId` when it publishes `Game.launch` itself.
fn join_attempt_id() -> Result<String, String> {
    use std::io::Read;
    let mut b = [0u8; 16];
    std::fs::File::open("/dev/urandom")
        .and_then(|mut f| f.read_exact(&mut b))
        .map_err(|e| format!("no randomness for a join attempt id: {e}"))?;
    b[6] = (b[6] & 0x0f) | 0x40;
    b[8] = (b[8] & 0x3f) | 0x80;
    let h: String = b.iter().map(|x| format!("{x:02x}")).collect();
    Ok(format!(
        "{}-{}-{}-{}-{}",
        &h[0..8],
        &h[8..12],
        &h[12..16],
        &h[16..20],
        &h[20..32]
    ))
}

/// Publish a `Game.launch` payload on the engine's bus. Returns whether the
/// bus took it, not whether anything joined; the engine's own log says that.
fn publish_game_launch(lib: tonic_linker_sys::Library, payload: &str) -> bool {
    match crate::game_launch::publish_game_launch(lib, payload) {
        Ok(()) => true,
        Err(e) => {
            println!("[deeplink] publishing {GAME_LAUNCH} failed: {e}");
            false
        }
    }
}

fn percent_decode(s: &str) -> Result<String, String> {
    let bytes = s.as_bytes();
    let mut out = String::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] != b'%' {
            out.push(bytes[i] as char);
            i += 1;
            continue;
        }
        let hex = bytes
            .get(i + 1..i + 3)
            .and_then(|h| std::str::from_utf8(h).ok())
            .ok_or_else(|| "ends in a percent escape that is cut short".to_string())?;
        let byte = u8::from_str_radix(hex, 16)
            .map_err(|_| "has a percent escape that is not two hexadecimal digits".to_string())?;
        if !(0x20..=0x7e).contains(&byte) {
            return Err("has a percent escape for a character that is not printable".into());
        }
        out.push(byte as char);
        i += 3;
    }
    Ok(out)
}

fn read_last(f: *mut c_void, id: &str) -> Option<String> {
    // SAFETY: `f` is the resolved getLastRaw export from libroblox.so.
    match unsafe { tonic_linker_sys::game_activity::call_static_string_ret_string(f, BUS, id) } {
        Ok(v) if v.is_empty() => None,
        Ok(v) => Some(v),
        Err(e) => {
            println!("[deeplink] getLastRaw({id}) failed: {e}");
            None
        }
    }
}

fn escape_json(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for c in s.chars() {
        if c == '"' || c == '\\' {
            out.push('\\');
        }
        out.push(c);
    }
    out
}

fn cold_start_flag(lib: tonic_linker_sys::Library) -> Option<bool> {
    let f = resolve(&lib, HookId::IsColdStartDeeplinkToGame)?;
    // SAFETY: `f` is the resolved boolean getter export from libroblox.so.
    unsafe {
        tonic_linker_sys::game_activity::call_static_bare_bool(
            f,
            "com/roblox/engine/jni/NativeGLInterface",
        )
    }
    .ok()
}

fn probe(lib: tonic_linker_sys::Library) {
    const GETTERS: [HookId; 18] = [
        HookId::JniLinkingGetProtocolName,
        HookId::JniLinkingGetOpenUrlId,
        HookId::JniLinkingGetOpenUrlRequestId,
        HookId::JniLinkingGetOpenUrlResponseId,
        HookId::JniLinkingGetDetectUrlId,
        HookId::JniLinkingGetPendingUrlId,
        HookId::JniLinkingGetRegisterUrlId,
        HookId::JniLinkingGetIsUrlRegisteredId,
        HookId::JniLinkingGetIsUrlRegisteredRequestId,
        HookId::JniLinkingGetIsUrlRegisteredResponseId,
        HookId::JniLinkingGetHandleEngineUrlId,
        HookId::JniLinkingGetHandleLuaUrlId,
        HookId::JniLinkingGetHandlePlatformUrlId,
        HookId::JniLinkingGetUrlKey,
        HookId::JniLinkingGetMatchedUrlKey,
        HookId::JniLinkingGetAttributionUrlKey,
        HookId::JniLinkingGetIsRegisteredKey,
        HookId::JniLinkingGetSuccessKey,
    ];
    const LINKING: &str = "com/roblox/universalapp/linking/JNILinkingProtocol";
    for hook in GETTERS {
        let name = hook.spec().short_name();
        match resolve(&lib, hook) {
            None => println!("[deeplink probe] {name}: not exported"),
            Some(f) => {
                // SAFETY: resolved zero-argument string getter export.
                match unsafe { tonic_linker_sys::game_activity::call_static_ret_string(f, LINKING) }
                {
                    Ok(v) => println!("[deeplink probe] {name} -> {v:?}"),
                    Err(e) => println!("[deeplink probe] {name} failed: {e}"),
                }
            }
        }
    }
    let _ = cold_start_flag(lib);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn validation_is_shared_with_the_control_plane() {
        let u = validate("roblox-player://placeId=1818&accessCode=SECRETVALUE").unwrap();
        let d = u.describe();
        assert!(!d.contains("SECRETVALUE"));
        assert!(validate("http://roblox.com").is_err());
        assert!(matches!(
            translate(&validate("roblox-player:1+launchmode:play+placelauncherurl:https%3A%2F%2Fx%3FplaceId%3D1818").unwrap()),
            Translated::To { .. }
        ));
    }

    #[test]
    fn quotes_are_escaped_in_bus_payloads() {
        assert_eq!(escape_json(r#"a"b\c"#), r#"a\"b\\c"#);
    }

    #[test]
    fn cold_start_hold_is_default_but_cold_publish_and_tickets_are_immediate() {
        let link = validate("roblox://experiences/start?placeId=1818").unwrap();
        assert!(
            hold_cold_start(&link, false),
            "held until DID_LOG_IN by default"
        );
        assert!(
            !hold_cold_start(&link, true),
            "TONIC_DEEPLINK_COLD_PUBLISH restores immediate publish"
        );
        let ticket = validate("roblox://experiences/start?placeId=1818&ticket=SYNTHETIC").unwrap();
        assert!(
            !hold_cold_start(&ticket, false),
            "a link carrying a sign-in ticket is never held"
        );
    }

    #[test]
    fn a_held_link_waits_for_sign_in_and_publishes_game_launch_unless_suppressed() {
        let link = validate("roblox://experiences/start?placeId=1818").unwrap();
        assert_eq!(
            held_action(&link, false, false),
            HeldAction::Wait,
            "a held link waits until the shell reports DID_LOG_IN"
        );
        let HeldAction::PublishGameLaunch(payload) = held_action(&link, true, false) else {
            panic!("a signed-in place link must publish Game.launch directly");
        };
        let v: serde_json::Value = serde_json::from_str(&payload).unwrap();
        assert_eq!(v["placeId"], 1818);
        assert_eq!(v["referralPage"], "DeepLink");
        let id = v["joinAttemptId"].as_str().unwrap();
        assert_eq!(id.len(), 36);
        assert_eq!(&id[14..15], "4", "a version-4 uuid: {id}");
        let (f, carried, dropped) = crate::game_launch::parse(&payload).unwrap();
        assert_eq!(f.place_id, 1818);
        assert_eq!(f.referral_page, "DeepLink");
        assert!(dropped.is_empty(), "all keys carried: {carried:?}");
        assert_eq!(
            held_action(&link, true, true),
            HeldAction::PublishLink(None),
            "TONIC_DEEPLINK_NO_PUBLISH suppresses the held Game.launch too"
        );
        let other = validate("roblox://navigation/game_details?placeId=1818").unwrap();
        assert!(
            matches!(
                held_action(&other, true, false),
                HeldAction::PublishLink(Some(_))
            ),
            "non-experiences/start falls back to Linking.detectURL"
        );
    }

    #[test]
    fn a_place_link_becomes_the_payload_the_shell_publishes_for_a_deep_link() {
        let p = game_launch_payload("roblox://experiences/start?placeId=132239307080610").unwrap();
        let v: serde_json::Value = serde_json::from_str(&p).unwrap();
        assert_eq!(v["placeId"], 132239307080610u64);
        assert_eq!(v["referralPage"], "DeepLink");
        let id = v["joinAttemptId"].as_str().unwrap();
        assert_eq!(id.len(), 36);
        assert_eq!(&id[14..15], "4", "a version-4 uuid: {id}");
    }

    #[test]
    fn a_server_selecting_link_keeps_its_server() {
        let p = game_launch_payload(
            "roblox://experiences/start?placeId=1818&gameInstanceId=abc-123&accessCode=xyz&joinAttemptId=j1",
        )
        .unwrap();
        let v: serde_json::Value = serde_json::from_str(&p).unwrap();
        assert_eq!(v["gameId"], "abc-123");
        assert_eq!(v["accessCode"], "xyz");
        assert_eq!(
            v["joinAttemptId"], "j1",
            "a carried attempt id is not replaced"
        );
        let p =
            game_launch_payload("roblox://experiences/start?placeId=1818&launchData=hello%20world")
                .unwrap();
        let v: serde_json::Value = serde_json::from_str(&p).unwrap();
        assert_eq!(v["launchData"], "hello world");
    }

    #[test]
    fn a_key_game_launch_cannot_carry_refuses_the_payload() {
        assert!(game_launch_payload("roblox://experiences/start?placeId=1818&mystery=1").is_err());
        assert!(game_launch_payload("roblox://experiences/start?accessCode=x").is_err());
        assert!(game_launch_payload("roblox://experiences/start?placeId=0").is_err());
        assert!(game_launch_payload("roblox://navigation/game_details?placeId=1818").is_err());
    }
}
