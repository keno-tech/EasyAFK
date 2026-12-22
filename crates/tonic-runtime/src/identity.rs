//! Process-local identity records. No legacy session files are read or written.
//! Adapted from Cordial (GPL-3.0-or-later).

use crate::session_store;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;

const FILE: &str = "identity";
const SCHEMA: u64 = 1;
const AUTH_URL: &str = "https://users.roblox.com/v1/users/authenticated";

static CURRENT: Mutex<Option<Identity>> = Mutex::new(None);
static ENGINE_DID_LOG_IN: AtomicBool = AtomicBool::new(false);

#[derive(Clone, PartialEq)]
pub struct Identity {
    user_id: i64,
    username: String,
    display_name: String,
    membership_type: i64,
    is_under13: bool,
    has_subscription: bool,
    country_code: String,
}

impl std::fmt::Debug for Identity {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(
            f,
            "Identity(id present, username {} bytes, display name {} bytes, membership {}, \
             under13 {}, subscription {})",
            self.username.len(),
            self.display_name.len(),
            self.membership_type,
            self.is_under13,
            self.has_subscription
        )
    }
}

impl Identity {
    pub fn user_id(&self) -> i64 {
        self.user_id
    }
    pub fn username(&self) -> &str {
        &self.username
    }
    pub fn display_name(&self) -> &str {
        &self.display_name
    }
    pub fn membership_type(&self) -> i64 {
        self.membership_type
    }
    pub fn is_under13(&self) -> bool {
        self.is_under13
    }
    pub fn has_subscription(&self) -> bool {
        self.has_subscription
    }
    pub fn country_code(&self) -> &str {
        &self.country_code
    }
}

pub fn enabled() -> bool {
    std::env::var_os("TONIC_SKIP_IDENTITY").is_none()
}

pub fn path() -> PathBuf {
    crate::profile::active().join(FILE)
}

pub fn where_kept() -> String {
    "process memory".into()
}

fn from_fields(v: &serde_json::Value) -> Option<Identity> {
    let user_id = v.get("userId")?.as_i64()?;
    let username = v.get("username")?.as_str()?.to_string();
    if user_id == 0 || username.is_empty() {
        return None;
    }
    Some(Identity {
        user_id,
        username,
        display_name: v
            .get("displayName")
            .and_then(|d| d.as_str())
            .unwrap_or_default()
            .to_string(),
        membership_type: v
            .get("membershipType")
            .and_then(|m| m.as_i64())
            .unwrap_or(0),
        is_under13: v
            .get("isUnder13")
            .and_then(|u| u.as_bool())
            .unwrap_or(false),
        has_subscription: v
            .get("hasRobloxSubscription")
            .and_then(|s| s.as_bool())
            .unwrap_or(false),
        country_code: v
            .get("countryCode")
            .and_then(|c| c.as_str())
            .unwrap_or_default()
            .to_string(),
    })
}

pub fn parse(data: &str) -> Option<Identity> {
    let v: serde_json::Value = serde_json::from_str(data).ok()?;
    from_fields(&v)
}

/// Parse the `users.roblox.com/v1/users/authenticated` response shape.
pub fn parse_authenticated_response(body: &str) -> Option<Identity> {
    let v: serde_json::Value = serde_json::from_str(body).ok()?;
    let id = match v.get("id")? {
        serde_json::Value::Number(n) => n.as_i64()?,
        serde_json::Value::String(s) => s.parse::<i64>().ok()?,
        _ => return None,
    };
    let username = v
        .get("name")
        .or_else(|| v.get("username"))?
        .as_str()?
        .to_string();
    if id == 0 || username.is_empty() {
        return None;
    }
    Some(Identity {
        user_id: id,
        display_name: v
            .get("displayName")
            .and_then(|d| d.as_str())
            .unwrap_or("")
            .to_string(),
        username,
        membership_type: 0,
        is_under13: false,
        has_subscription: false,
        country_code: String::new(),
    })
}

/// Query the authenticated-user endpoint, with an injectable HTTP closure for
/// unit tests. `get(url, cookie_header)` must return the response body.
pub fn fetch_authenticated_with<F>(cookie: &str, get: F) -> Result<Identity, String>
where
    F: FnOnce(&str, &str) -> Result<String, String>,
{
    let header = format!(".ROBLOSECURITY={cookie}");
    let body = get(AUTH_URL, &header)?;
    parse_authenticated_response(&body)
        .ok_or_else(|| "authenticated user response did not contain a usable identity".into())
}

/// Like [`fetch_authenticated_with`], also returning a rotated
/// `.ROBLOSECURITY` value when Roblox included one in a `Set-Cookie` response
/// header.
pub fn fetch_authenticated_with_rotation(
    cookie: &str,
) -> Result<(Identity, Option<String>), String> {
    let header = format!(".ROBLOSECURITY={cookie}");
    let (body, set_cookies) = crate::update::http::get_text_with_headers_capture(
        AUTH_URL,
        &[("Cookie", header.as_str()), ("Accept", "application/json")],
    )
    .map_err(|e| e.to_string())?;
    let identity = parse_authenticated_response(&body).ok_or_else(|| {
        "authenticated user response did not contain a usable identity".to_string()
    })?;
    let rotated = crate::cookies::rotated_cookie_from_set_cookies(&set_cookies);
    Ok((identity, rotated))
}

pub fn load(dir: &Path) -> Option<Identity> {
    let text = session_store::load(dir, FILE)?;
    let v: serde_json::Value = serde_json::from_str(&text).ok()?;
    if v.get("schema").and_then(|s| s.as_u64()) != Some(SCHEMA) {
        return None;
    }
    from_fields(&v)
}

pub fn save(dir: &Path, id: &Identity) -> std::io::Result<()> {
    let body = serde_json::json!({
        "schema": SCHEMA,
        "warning": "a live Roblox identity; treat it as personal data and keep it out of bug reports",
        "userId": id.user_id,
        "username": id.username,
        "displayName": id.display_name,
        "membershipType": id.membership_type,
        "isUnder13": id.is_under13,
        "hasRobloxSubscription": id.has_subscription,
        "countryCode": id.country_code,
    });
    session_store::save(dir, FILE, &format!("{body}\n"))
}

pub fn erase(dir: &Path) -> std::io::Result<()> {
    session_store::erase(dir, FILE)
}

fn publish(id: &Identity) {
    tonic_linker_sys::game_activity::identity_publish(
        id.user_id,
        &id.username,
        &id.display_name,
        id.membership_type,
        id.is_under13,
        id.has_subscription,
    );
}

/// # Safety
/// `data`, if non-null, must be a NUL-terminated C string valid for this call.
pub unsafe extern "C" fn observe_login(data: *const std::ffi::c_char) {
    if data.is_null() {
        return;
    }
    // Before the identity gate: cookie persistence and a link held for sign-in
    // (#151) both need to know the shell signed in, whether or not this module
    // is keeping the identity.
    crate::cookies::note_login();
    crate::deeplink::note_sign_in();
    if !enabled() {
        return;
    }
    // SAFETY: the C side passes a NUL-terminated buffer valid for the call.
    let data = unsafe { std::ffi::CStr::from_ptr(data) };
    let Ok(data) = data.to_str() else { return };
    let Some(id) = parse(data) else {
        println!(
            "  [identity] a login notification of {} bytes did not carry a usable identity",
            data.len()
        );
        return;
    };
    if let Ok(mut current) = CURRENT.lock() {
        *current = Some(id.clone());
    }
    ENGINE_DID_LOG_IN.store(true, Ordering::Release);
    publish(&id);
    let dir = crate::profile::active();
    match save(&dir, &id) {
        Ok(()) => println!(
            "  [identity] signed in; saved to {} (username {} bytes)",
            where_kept(),
            id.username().len()
        ),
        Err(e) => eprintln!("[identity] the identity was not saved: {e}"),
    }
}

/// Everything an explicit sign-out removes from process memory.
fn logout_in(dir: &Path) {
    // Erase the stored .ROBLOSECURITY/session cookies even when identity
    // persistence itself is disabled; sign-out must never leave a replayable
    // session behind.
    if let Err(e) = crate::cookies::erase(dir) {
        eprintln!("[cookies] could not remove saved session on sign-out: {e}");
    }
    if !enabled() {
        return;
    }
    let had = CURRENT
        .lock()
        .map(|mut c| c.take().is_some())
        .unwrap_or(false);
    tonic_linker_sys::game_activity::identity_clear();
    match erase(dir) {
        Ok(()) if had => println!("  [identity] signed out; saved identity removed"),
        Ok(()) => {}
        Err(e) => eprintln!("[identity] could not remove saved identity: {e}"),
    }
}

pub extern "C" fn observe_logout() {
    ENGINE_DID_LOG_IN.store(false, Ordering::Release);
    logout_in(&crate::profile::active());
}

/// Clear the engine's `DID_LOG_IN` confirmation for a new app-shell boot.
///
/// `APP_READY PlatformAccountRouter` fires again when the late settings/retry
/// handshake restarts the Lua app shell. Startup #2 must not inherit Startup
/// #1's stale login confirmation; `observe_login` sets it again when the new
/// boot's `DID_LOG_IN` arrives.
pub fn reset_engine_login() {
    ENGINE_DID_LOG_IN.store(false, Ordering::Release);
}

/// C entry point for `native/android_classes.cpp`.
#[no_mangle]
pub extern "C" fn cordial_identity_reset_engine_login() {
    reset_engine_login();
}

/// Keep the C entry point in the final link so native shims can call it.
#[used]
#[allow(dead_code)]
static C_ENTRY_ANCHOR: extern "C" fn() = cordial_identity_reset_engine_login;

pub fn restore() -> bool {
    if !enabled() {
        println!("  [identity] off (TONIC_SKIP_IDENTITY)");
        return false;
    }
    let dir = crate::profile::active();
    let Some(id) = load(&dir) else {
        return false;
    };
    publish(&id);
    println!(
        "  [identity] restored a signed-in user from {} (username {} bytes)",
        where_kept(),
        id.username().len()
    );
    if let Ok(mut current) = CURRENT.lock() {
        *current = Some(id);
    }
    true
}

/// Whether a cached or adopted identity is available to sign the engine in
/// with. A restored/adopted identity is known before the engine starts, but
/// the engine only confirms it is signed in when `DID_LOG_IN` arrives.
pub fn known() -> bool {
    CURRENT
        .lock()
        .map(|current| current.is_some())
        .unwrap_or(false)
}

/// Whether the engine itself has reported `DID_LOG_IN` in this run.
pub fn engine_signed_in() -> bool {
    ENGINE_DID_LOG_IN.load(Ordering::Acquire)
}

/// Fetch identity from the authenticated endpoint for a `.ROBLOSECURITY`
/// cookie when no cached identity exists, then publish it to the mirrors and
/// store it in the profile. Returns whether an identity was adopted and any
/// rotated cookie value received in a `Set-Cookie` response header.
pub fn adopt_from_cookie_with_rotation(cookie: &str) -> (bool, Option<String>) {
    if !enabled() {
        return (false, None);
    }
    if let Ok(current) = CURRENT.lock() {
        if current.is_some() {
            return (true, None);
        }
    }
    match fetch_authenticated_with_rotation(cookie) {
        Ok((id, rotated)) => {
            println!(
                "  [identity] authenticated lookup: set_cookie={}",
                if rotated.is_some() { "yes" } else { "no" }
            );
            if let Ok(mut current) = CURRENT.lock() {
                *current = Some(id.clone());
            }
            publish(&id);
            let dir = crate::profile::active();
            match save(&dir, &id) {
                Ok(()) => println!(
                    "  [identity] authenticated user resolved and saved (username {} bytes)",
                    id.username().len()
                ),
                Err(e) => eprintln!("[identity] authenticated user not saved: {e}"),
            }
            (true, rotated)
        }
        Err(e) => {
            eprintln!("[identity] authenticated lookup failed: {e}");
            (false, None)
        }
    }
}

/// # Safety
/// `set_native` must be the exported `NativeSettingsInterface.nativeSetUserId`.
pub unsafe fn push_user_id(set_native: *mut std::ffi::c_void) -> bool {
    let Some(id) = CURRENT.lock().ok().and_then(|c| c.clone()) else {
        return false;
    };
    // SAFETY: `set_native` is a native resolved against the loaded engine.
    match unsafe {
        tonic_linker_sys::game_activity::call_static_strings(
            set_native,
            "com/roblox/engine/jni/NativeSettingsInterface",
            &[&id.user_id.to_string()],
        )
    } {
        Ok(()) => true,
        Err(e) => {
            eprintln!("[identity] nativeSetUserId failed: {e}");
            false
        }
    }
}

pub fn listen() {
    tonic_linker_sys::game_activity::identity_set_sinks(observe_login, observe_logout);
}

#[cfg(test)]
mod tests {
    use super::*;

    const SAMPLE: &str = r#"{"username":"testuser","membershipType":2,"isUnder13":false,
        "hasRobloxSubscription":true,"countryCode":"AU","userId":12345,"displayName":"Test User"}"#;

    fn scratch(tag: &str) -> PathBuf {
        let p =
            std::env::temp_dir().join(format!("tonic-identity-test-{}-{tag}", std::process::id()));
        let _ = std::fs::remove_dir_all(&p);
        std::fs::create_dir_all(&p).unwrap();
        p
    }

    #[test]
    fn the_notification_the_engine_sends_yields_an_identity() {
        let id = parse(SAMPLE).expect("a DID_LOG_IN payload must parse");
        assert_eq!(id.user_id(), 12345);
        assert_eq!(id.username(), "testuser");
        assert_eq!(id.display_name(), "Test User");
        assert_eq!(id.membership_type(), 2);
        assert!(!id.is_under13());
        assert!(id.has_subscription());
        assert_eq!(id.country_code(), "AU");
    }

    #[test]
    fn nobody_signed_in_is_not_an_identity() {
        assert!(parse(r#"{"userId":0,"username":""}"#).is_none());
        assert!(parse(r#"{"userId":0,"username":"someone"}"#).is_none());
        assert!(parse(r#"{"userId":12345,"username":""}"#).is_none());
        assert!(parse("not json at all").is_none());
        assert!(parse("{}").is_none());
    }

    #[test]
    fn an_authenticated_endpoint_response_parses() {
        let id = parse_authenticated_response(
            r#"{"id":12345,"name":"testuser","displayName":"Test User"}"#,
        )
        .expect("authenticated response parses");
        assert_eq!(id.user_id(), 12345);
        assert_eq!(id.username(), "testuser");
        assert_eq!(id.display_name(), "Test User");
        assert!(parse_authenticated_response(r#"{"id":0,"name":"x"}"#).is_none());
        assert!(parse_authenticated_response(r#"{"id":1,"name":""}"#).is_none());
        assert!(parse_authenticated_response("not json").is_none());
    }

    #[test]
    fn mocked_authenticated_lookup_sends_the_cookie_header_and_parses() {
        let id = fetch_authenticated_with("DUMMY_COOKIE", |url, header| {
            assert_eq!(url, AUTH_URL);
            assert_eq!(header, ".ROBLOSECURITY=DUMMY_COOKIE");
            Ok(r#"{"id":42,"name":"mock","displayName":"Mock User"}"#.to_string())
        })
        .expect("mock response parses");
        assert_eq!(id.user_id(), 42);
        assert_eq!(id.username(), "mock");
        assert_eq!(id.display_name(), "Mock User");
    }

    #[test]
    fn an_identity_survives_the_round_trip() {
        let dir = scratch("roundtrip");
        let id = parse(SAMPLE).unwrap();
        save(&dir, &id).unwrap();
        let read = load(&dir).expect("a saved identity must come back");
        assert_eq!(read, id);
        assert!(!dir.join(FILE).exists());
        erase(&dir).unwrap();
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn no_identity_saved_reads_as_signed_out_rather_than_as_a_failure() {
        let dir = scratch("absent");
        assert!(load(&dir).is_none());
        std::fs::write(dir.join(FILE), "not a store at all").unwrap();
        assert!(load(&dir).is_none());
        std::fs::write(dir.join(FILE), r#"{"schema":99,"userId":1,"username":"x"}"#).unwrap();
        assert!(load(&dir).is_none());
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn a_logout_leaves_nothing_behind() {
        let dir = scratch("erase");
        save(&dir, &parse(SAMPLE).unwrap()).unwrap();
        erase(&dir).unwrap();
        assert!(load(&dir).is_none());
        assert!(!dir.join(FILE).exists());
        assert!(erase(&dir).is_ok());
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn a_logout_clears_saved_identity_and_session_cookies() {
        let _guard = crate::cookies::TEST_LOCK
            .lock()
            .unwrap_or_else(|e| e.into_inner());
        let dir = scratch("logout-cookies");
        let id = parse(SAMPLE).unwrap();
        save(&dir, &id).unwrap();
        crate::cookies::save(
            &dir,
            &[(
                "roblox.com".into(),
                crate::cookies::Jar::from_stored(".ROBLOSECURITY=DUMMY".into()),
            )],
        )
        .unwrap();
        if let Ok(mut current) = CURRENT.lock() {
            *current = Some(id);
        }
        logout_in(&dir);
        assert!(load(&dir).is_none());
        assert!(!dir.join(FILE).exists());
        assert!(crate::cookies::load(&dir).is_empty());
        assert!(!dir.join("cookies").exists());
        assert!(CURRENT.lock().map(|c| c.is_none()).unwrap_or(true));
        crate::cookies::note_login();
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn an_identity_does_not_print_its_owner() {
        let id = parse(SAMPLE).unwrap();
        let shown = format!("{id:?}");
        assert!(!shown.contains("testuser"), "{shown}");
        assert!(!shown.contains("Test User"), "{shown}");
        assert!(!shown.contains("12345"), "{shown}");
        assert!(shown.contains("8 bytes"), "{shown}");
    }

    #[test]
    fn a_new_app_shell_boot_clears_the_engine_login_confirmation() {
        reset_engine_login();
        ENGINE_DID_LOG_IN.store(true, Ordering::Release);
        assert!(engine_signed_in());
        reset_engine_login();
        assert!(!engine_signed_in());
    }
}
