//! Process-local cookies records. No legacy session files are read or written.
//! Adapted from Cordial (GPL-3.0-or-later).

use crate::session_store;
use std::collections::BTreeSet;
use std::fmt::Write as _;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
use std::sync::Mutex;

pub use tonic_linker_sys::game_activity::Jar;

const FILE: &str = "cookies";
const HEADER: &str = "# tonic cookie store v1 -- a live Roblox session. Treat it as a password.";
const SEED_HOSTS: [&str; 4] = [
    "roblox.com",
    ".roblox.com",
    "apis.roblox.com",
    "auth.roblox.com",
];
const SETTINGS: &str = "com/roblox/engine/jni/NativeSettingsInterface";
const INJECTED_HOST: &str = ".roblox.com";

static PULL: AtomicUsize = AtomicUsize::new(0);
static PUSH: AtomicUsize = AtomicUsize::new(0);
static OBSERVED: Mutex<BTreeSet<String>> = Mutex::new(BTreeSet::new());
static DIRTY: AtomicBool = AtomicBool::new(false);
static INJECTED: Mutex<Option<(String, Jar)>> = Mutex::new(None);
/// Set by an explicit sign-out so a later flush or restore cannot resurrect
/// cookies from the signed-out session. Cleared when a new login is observed.
static SIGNED_OUT: AtomicBool = AtomicBool::new(false);
/// Serialises cookie-file persistence with sign-out, and lets an in-flight
/// flush detect that a sign-out happened while it was querying the engine.
static PERSIST_LOCK: Mutex<()> = Mutex::new(());
static SIGN_OUT_EPOCH: AtomicU64 = AtomicU64::new(0);

fn path_for(dir: &Path) -> PathBuf {
    dir.join(FILE)
}

pub fn enabled() -> bool {
    std::env::var_os("TONIC_SKIP_COOKIES").is_none()
}

pub fn path() -> PathBuf {
    path_for(&crate::profile::active())
}

pub fn where_kept() -> String {
    "process memory".into()
}

/// Reject cookie values that could smuggle a header separator or log line.
///
/// The error names only the reason, never the value.
pub fn validate_cookie_value(value: &str) -> Result<(), String> {
    if value.is_empty() {
        return Err("cookie value is empty".into());
    }
    if value.len() > 8192 {
        return Err("cookie value is longer than 8192 bytes".into());
    }
    if value
        .bytes()
        .any(|b| !(0x21..=0x7e).contains(&b) || b == b';' || b == b',')
    {
        return Err("cookie value contains a character that is not safe in a Cookie header".into());
    }
    Ok(())
}

/// Read `<VAR>` and register its `.ROBLOSECURITY` value for engine injection.
pub fn inject_from_env(var: &str) -> Result<(), String> {
    let raw = std::env::var(var).map_err(|_| format!("--cookie-env {var}: variable is not set"))?;
    set_injected_cookie(raw.trim())
}

/// Register a `.ROBLOSECURITY` value for the engine cookie jar.
///
/// INFERRED: the engine keys the auth cookie under `.roblox.com`; this is the
/// domain Android's CookieManager stores for `roblox.com` cookies.
pub fn set_injected_cookie(value: &str) -> Result<(), String> {
    validate_cookie_value(value)?;
    let jar = Jar::from_stored(format!(".ROBLOSECURITY={value}"));
    *INJECTED.lock().unwrap_or_else(|e| e.into_inner()) = Some((INJECTED_HOST.to_string(), jar));
    if let Ok(mut set) = OBSERVED.lock() {
        set.insert(INJECTED_HOST.to_string());
    }
    note_login();
    Ok(())
}

/// Find the last non-empty, shape-valid `.ROBLOSECURITY` value in `Set-Cookie`
/// response headers. Roblox rotates the cookie this way; values are never
/// logged.
pub fn rotated_cookie_from_set_cookies(set_cookies: &[String]) -> Option<String> {
    let mut rotated = None;
    for header in set_cookies {
        let Some(first) = header.split(';').next() else {
            continue;
        };
        let Some((name, raw_value)) = first.split_once('=') else {
            continue;
        };
        if name.trim() != ".ROBLOSECURITY" {
            continue;
        }
        let value = raw_value.trim();
        if value.is_empty() || validate_cookie_value(value).is_err() {
            continue;
        }
        rotated = Some(value.to_string());
    }
    rotated
}

/// # Safety
/// `host`, if non-null, must be a NUL-terminated C string valid for this call.
pub unsafe extern "C" fn observe_host(host: *const std::ffi::c_char) {
    if host.is_null() {
        return;
    }
    // SAFETY: the C side passes a NUL-terminated buffer valid for the call.
    let host = unsafe { std::ffi::CStr::from_ptr(host) };
    let Ok(host) = host.to_str() else { return };
    if host.is_empty() {
        return;
    }
    if let Ok(mut set) = OBSERVED.lock() {
        set.insert(host.to_string());
    }
    DIRTY.store(true, Ordering::Release);
}

/// # Safety
/// `native` must be the exported `nativeGetCookiesForDomain` static native.
pub unsafe fn set_pull(native: *mut std::ffi::c_void) {
    PULL.store(native as usize, Ordering::Release);
}

/// # Safety
/// `native` must be the exported `nativeSetMultipleCookies` static native.
pub unsafe fn set_push(native: *mut std::ffi::c_void) {
    PUSH.store(native as usize, Ordering::Release);
}

fn to_settable(jar: &Jar) -> String {
    let core = tonic_core::cookies::Jar::from_stored(jar.expose().to_string());
    tonic_core::cookies::to_settable(&core)
}

fn escape(v: &str) -> String {
    let mut out = String::with_capacity(v.len() + 8);
    for c in v.chars() {
        match c {
            '\\' => out.push_str("\\\\"),
            '\t' => out.push_str("\\t"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            _ => out.push(c),
        }
    }
    out
}

fn unescape(v: &str) -> String {
    let mut out = String::with_capacity(v.len());
    let mut chars = v.chars();
    while let Some(c) = chars.next() {
        if c != '\\' {
            out.push(c);
            continue;
        }
        match chars.next() {
            Some('\\') => out.push('\\'),
            Some('t') => out.push('\t'),
            Some('n') => out.push('\n'),
            Some('r') => out.push('\r'),
            Some(other) => {
                out.push('\\');
                out.push(other);
            }
            None => out.push('\\'),
        }
    }
    out
}

pub fn load(dir: &Path) -> Vec<(String, Jar)> {
    let Some(text) = session_store::load(dir, FILE) else {
        return Vec::new();
    };
    let mut out = Vec::new();
    let mut stale = 0;
    for line in text.lines() {
        if line.starts_with('#') || line.trim().is_empty() {
            continue;
        }
        let Some((host, jar)) = line.split_once('\t') else {
            continue;
        };
        let jar = unescape(jar);
        if jar.contains('\t') || !jar.contains('=') {
            stale += 1;
            continue;
        }
        out.push((host.to_string(), Jar::from_stored(jar)));
    }
    if stale > 0 {
        println!("  [cookies] discarded {stale} record(s) in an obsolete format");
    }
    out
}

pub fn save(dir: &Path, records: &[(String, Jar)]) -> std::io::Result<()> {
    let mut body = String::new();
    writeln!(body, "{HEADER}").expect("writing to a String cannot fail");
    for (host, jar) in records {
        if host.contains(['\t', '\n']) {
            continue;
        }
        writeln!(body, "{host}\t{}", escape(jar.expose()))
            .expect("writing to a String cannot fail");
    }
    session_store::save(dir, FILE, &body)
}

/// Remove the saved session and discard every in-memory cookie record so a
/// later periodic/shutdown flush cannot write a signed-out session back out.
pub fn erase(dir: &Path) -> std::io::Result<()> {
    let _guard = PERSIST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    SIGNED_OUT.store(true, Ordering::Release);
    SIGN_OUT_EPOCH.fetch_add(1, Ordering::AcqRel);
    DIRTY.store(false, Ordering::Release);
    if let Ok(mut injected) = INJECTED.lock() {
        *injected = None;
    }
    if let Ok(mut observed) = OBSERVED.lock() {
        observed.clear();
    }
    session_store::erase(dir, FILE)
}

/// A fresh login re-enables cookie persistence after an earlier sign-out.
pub fn note_login() {
    let _guard = PERSIST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    SIGNED_OUT.store(false, Ordering::Release);
}

/// Whether a flush that started at `epoch` has been overtaken by a sign-out.
/// Checked under [`PERSIST_LOCK`] immediately before saving so a flush already
/// querying the engine cannot write the signed-out session back to the session store.
fn flush_superseded(epoch: u64) -> bool {
    SIGNED_OUT.load(Ordering::Acquire) || SIGN_OUT_EPOCH.load(Ordering::Acquire) != epoch
}

const FLUSH_INTERVAL: std::time::Duration = std::time::Duration::from_secs(30);

pub fn flush_if_dirty() {
    if !enabled() || SIGNED_OUT.load(Ordering::Acquire) {
        return;
    }
    if DIRTY.swap(false, Ordering::AcqRel) {
        flush("changed");
        return;
    }
    static LAST: Mutex<Option<std::time::Instant>> = Mutex::new(None);
    let due = {
        let Ok(mut last) = LAST.lock() else { return };
        let now = std::time::Instant::now();
        match *last {
            Some(t) if now.duration_since(t) < FLUSH_INTERVAL => false,
            _ => {
                *last = Some(now);
                true
            }
        }
    };
    if due {
        flush("periodic");
    }
}

pub fn flush(reason: &str) {
    let epoch = SIGN_OUT_EPOCH.load(Ordering::Acquire);
    if !enabled() || flush_superseded(epoch) {
        return;
    }
    let native = PULL.load(Ordering::Acquire);
    if native == 0 {
        return;
    }

    let mut hosts: BTreeSet<String> = SEED_HOSTS.iter().map(|h| h.to_string()).collect();
    let observed = match OBSERVED.lock() {
        Ok(set) => {
            hosts.extend(set.iter().cloned());
            set.len()
        }
        Err(_) => 0,
    };
    if let Some((host, _)) = INJECTED.lock().ok().and_then(|g| g.clone()) {
        hosts.insert(host);
    }

    let mut records: Vec<(String, Jar)> = Vec::new();
    for host in hosts {
        // SAFETY: `native` was stored by `set_pull` from a symbol lookup against
        // the loaded, never-unloaded libroblox.so.
        match unsafe {
            tonic_linker_sys::game_activity::cookies_for_domain(
                native as *mut std::ffi::c_void,
                SETTINGS,
                &host,
            )
        } {
            Ok(jar) if !jar.is_empty() => {
                let settable = to_settable(&jar);
                if !settable.is_empty() {
                    records.push((host, Jar::from_stored(settable)));
                }
            }
            Ok(_) => {}
            Err(e) => eprintln!("[cookies] {host}: {e}"),
        }
    }
    if records.is_empty() {
        if reason != "periodic" {
            println!(
                "  [cookies] {reason}: engine jar empty for {} host(s) ({observed} observed); nothing saved",
                SEED_HOSTS.len() + observed
            );
        }
        return;
    }
    let dir = crate::profile::active();
    let _guard = PERSIST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    if flush_superseded(epoch) {
        println!("[cookies] {reason}: sign-out happened while flushing; not saved");
        return;
    }
    match save(&dir, &records) {
        Ok(()) => {
            let bytes: usize = records.iter().map(|(_, j)| j.len()).sum();
            println!(
                "  [cookies] {reason}: saved {} domain(s), {bytes} bytes to {}",
                records.len(),
                where_kept()
            );
        }
        Err(e) => eprintln!("[cookies] session was not saved: {e}"),
    }
}

/// Hand stored cookies (and any `--cookie-env` injection) to the engine.
///
/// # Safety
/// `set_native` must be the exported `nativeSetMultipleCookies` static native.
pub unsafe fn restore(set_native: *mut std::ffi::c_void) -> usize {
    let signed_out = SIGNED_OUT.load(Ordering::Acquire);
    let mut records = if enabled() && !signed_out {
        load(&crate::profile::active())
    } else {
        Vec::new()
    };
    let injected = if signed_out {
        None
    } else {
        INJECTED.lock().ok().and_then(|g| g.clone())
    };
    if let Some((host, jar)) = injected {
        records.retain(|(h, _)| h != &host);
        records.push((host, jar));
    }
    if records.is_empty() {
        return 0;
    }
    if let Ok(mut set) = OBSERVED.lock() {
        for (host, _) in &records {
            set.insert(host.clone());
        }
    }

    let mut restored = 0usize;
    for (host, jar) in &records {
        // SAFETY: `set_native` is the verified exported cookie setter and both
        // strings outlive the call.
        match unsafe {
            tonic_linker_sys::game_activity::call_static_strings(
                set_native,
                SETTINGS,
                &[host.as_str(), jar.expose()],
            )
        } {
            Ok(()) => restored += 1,
            Err(e) => eprintln!("[cookies] {host}: nativeSetMultipleCookies failed: {e}"),
        }
    }

    let pull = PULL.load(Ordering::Acquire);
    if enabled() && restored > 0 && pull != 0 {
        for (host, jar) in &records {
            let wanted = jar.expose().split("; ").filter(|p| !p.is_empty()).count();
            // SAFETY: `pull` was stored from a symbol lookup against libroblox.so.
            match unsafe {
                tonic_linker_sys::game_activity::cookies_for_domain(
                    pull as *mut std::ffi::c_void,
                    SETTINGS,
                    host,
                )
            } {
                Ok(back) => {
                    let got = to_settable(&back)
                        .split("; ")
                        .filter(|p| !p.is_empty())
                        .count();
                    if got >= wanted {
                        println!("  [cookies] {host}: engine holds {got} cookie(s) after restore");
                    } else {
                        println!(
                            "  [cookies] {host}: wrote {wanted} cookie(s) but engine holds {got}"
                        );
                    }
                }
                Err(e) => println!("  [cookies] {host}: could not read back: {e}"),
            }
        }
    }
    restored
}

#[cfg(test)]
pub(crate) static TEST_LOCK: Mutex<()> = Mutex::new(());

/// Push an extra cookie set lazily used only by tests and diagnostics.
#[allow(dead_code)]
fn push_known() -> usize {
    PUSH.load(Ordering::Acquire)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn scratch(tag: &str) -> PathBuf {
        let dir =
            std::env::temp_dir().join(format!("tonic-cookie-test-{}-{tag}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn a_session_survives_the_round_trip() {
        let dir = scratch("roundtrip");
        let written = vec![
            (
                "roblox.com".to_string(),
                Jar::from_stored(".ROBLOSECURITY=xxx; path=/".into()),
            ),
            (
                ".roblox.com".to_string(),
                Jar::from_stored("GuestData=UserID=-1".into()),
            ),
        ];
        save(&dir, &written).unwrap();
        let read = load(&dir);
        assert_eq!(read.len(), 2);
        assert_eq!(read[0].0, "roblox.com");
        assert_eq!(read[0].1.expose(), ".ROBLOSECURITY=xxx; path=/");
        assert_eq!(read[1].1.expose(), "GuestData=UserID=-1");
        assert!(!dir.join(FILE).exists());
        session_store::erase(&dir, FILE).unwrap();
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn escaping_round_trips_separators() {
        for original in ["a\tb", "a\nb", "a\\b", "a\\tb", "trailing\\"] {
            assert_eq!(unescape(&escape(original)), original, "{original:?}");
        }
    }

    #[test]
    fn a_stale_netscape_store_is_discarded_rather_than_replayed() {
        let dir = scratch("stale-format");
        let netscape = "#HttpOnly_.roblox.com\tTRUE\t/\tFALSE\t0\t.ROBLOSECURITY\tvalue";
        save(
            &dir,
            &[
                ("roblox.com".into(), Jar::from_stored(netscape.into())),
                (
                    "apis.roblox.com".into(),
                    Jar::from_stored("a=1; b=2".into()),
                ),
            ],
        )
        .unwrap();
        let read = load(&dir);
        assert_eq!(read.len(), 1);
        assert_eq!(read[0].0, "apis.roblox.com");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn a_host_split_by_a_separator_is_refused() {
        let dir = scratch("bad-host");
        save(
            &dir,
            &[
                ("roblox.com".into(), Jar::from_stored("good=1".into())),
                ("evil\tcom".into(), Jar::from_stored("a=1".into())),
            ],
        )
        .unwrap();
        let read = load(&dir);
        assert_eq!(read.len(), 1);
        assert_eq!(read[0].0, "roblox.com");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn a_jar_does_not_print_its_contents() {
        let jar = Jar::from_stored(".ROBLOSECURITY=super-secret-value".into());
        let shown = format!("{jar:?}");
        assert!(!shown.contains("secret"));
        assert!(shown.contains("33 bytes"));
    }

    #[test]
    fn cookie_values_are_shape_checked_without_echoing_them() {
        assert!(validate_cookie_value("AbC123-_=").is_ok());
        for bad in ["", "a b", "a;b", "a\nb", "a,b"] {
            let err = validate_cookie_value(bad).unwrap_err();
            if !bad.is_empty() {
                assert!(!err.contains(bad), "{err}");
            }
        }
        assert!(validate_cookie_value(&"a".repeat(8193)).is_err());
    }

    #[test]
    fn netscape_jar_conversion_reaches_settable_pairs() {
        let jar = Jar::from_stored(
            ".roblox.com\tTRUE\t/\tTRUE\t2147483647\t.ROBLOSECURITY\tDUMMY".into(),
        );
        assert_eq!(to_settable(&jar), ".ROBLOSECURITY=DUMMY");
    }

    #[test]
    fn erasing_a_session_clears_in_memory_state_and_blocks_restore() {
        let _guard = TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        let dir = scratch("logout-state");
        save(
            &dir,
            &[(
                "roblox.com".into(),
                Jar::from_stored(".ROBLOSECURITY=DUMMY".into()),
            )],
        )
        .unwrap();
        set_injected_cookie("DUMMY").unwrap();
        let host = std::ffi::CString::new("apis.roblox.com").unwrap();
        // SAFETY: `host` is a live NUL-terminated string for this call.
        unsafe { observe_host(host.as_ptr()) };
        DIRTY.store(true, Ordering::Release);

        erase(&dir).unwrap();
        assert!(!dir.join(FILE).exists());
        assert!(load(&dir).is_empty());
        assert!(INJECTED.lock().unwrap().is_none());
        assert!(OBSERVED.lock().unwrap().is_empty());
        assert!(!DIRTY.load(Ordering::Acquire));
        assert!(SIGNED_OUT.load(Ordering::Acquire));
        // SAFETY: a null setter is never dereferenced because restore has no
        // records left to hand the engine.
        assert_eq!(unsafe { restore(std::ptr::null_mut()) }, 0);

        // A flush that started before the sign-out must stay rejected even
        // after a fresh login clears the signed-out flag.
        let stale_epoch = SIGN_OUT_EPOCH.load(Ordering::Acquire).wrapping_sub(1);
        note_login();
        assert!(!SIGNED_OUT.load(Ordering::Acquire));
        assert!(flush_superseded(stale_epoch));
        assert!(!flush_superseded(SIGN_OUT_EPOCH.load(Ordering::Acquire)));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn extracts_rotated_cookie_from_set_cookie_headers() {
        let headers = vec![
            "RBXEventTrackerV2=CreateDate=1; Path=/; Domain=.roblox.com".to_string(),
            ".ROBLOSECURITY=_|WARNING:-TEST|_NEW_TOKEN; Path=/; Domain=.roblox.com; HttpOnly; Secure"
                .to_string(),
        ];
        assert_eq!(
            rotated_cookie_from_set_cookies(&headers).as_deref(),
            Some("_|WARNING:-TEST|_NEW_TOKEN")
        );

        let deletion = vec![
            ".ROBLOSECURITY=FIRST; Path=/".to_string(),
            ".ROBLOSECURITY=; Max-Age=0; Path=/".to_string(),
        ];
        assert_eq!(
            rotated_cookie_from_set_cookies(&deletion).as_deref(),
            Some("FIRST")
        );

        let invalid = vec![".ROBLOSECURITY=bad value; Path=/".to_string()];
        assert_eq!(rotated_cookie_from_set_cookies(&invalid), None);
        assert_eq!(rotated_cookie_from_set_cookies(&[]), None);
    }
}
