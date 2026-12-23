//! Phase 1C headless engine boot and APK fetch orchestration.
//!
//! Adapted from Cordial's `bin/load.rs` bring-up (GPL-3.0-or-later), with the
//! desktop window/compositor, GTK, plugins, webview, recording and dev-control
//! surfaces removed. Tonic uses the headless EGL adapter, virtual GameActivity
//! window and silent-null audio shims wired in Phases 1A/1B.
//!
//! Startup follows Mocktail's supported V2 launch sequence: the client-settings
//! handshake (`nativeInitClientSettings` then
//! `nativePostClientSettingsLoadedInitialization3`) runs synchronously before
//! `nativeAppBridgeV2InitWithParams`, then `StartLuaAppDM` inline, the task
//! scheduler foregrounded, `StartAppWithParams`, and the app/game
//! `UpdateSurface` calls. AGDK lifecycle/surface callbacks, `bootstrapTheApp`
//! deferral, native flag initialisation, and startup retries are deliberately
//! not used.
//!
//! **INFERRED:** offline CI verifies compilation, synthetic-ELF boot, unit
//! contracts and the APK/parser surface, but cannot execute `libroblox.so` or
//! reach Roblox services. The live native call ordering in this module and the
//! live `users.roblox.com/v1/users/authenticated` response shape are
//! UNEXECUTED until the manual `workflow_dispatch` live-join job is run.

use crate::cli::{EngineOptions, FetchApkOptions};
use crate::graphics::{DrawSkip, HeadlessGraphics};
use crate::profile;
use crate::roblox_abi::HookId;
use crate::window::VirtualWindow;
use std::ffi::{c_char, c_int, c_void};
use std::path::{Path, PathBuf};
use std::sync::OnceLock;
use std::time::Duration;
use tonic_core::ipc::GraphicsMode;
use tonic_linker_sys::game_activity;
use tonic_linker_sys::Library;

const FORMAT_RGBA_8888: i32 = 1;
const SETTINGS_CLASS: &str = "com/roblox/engine/jni/NativeSettingsInterface";
const MAIN_ACTIVITY_CLASS: &str = "com/roblox/client/startup/MainGameActivity";

extern "C" {
    fn cordial_local_storage_set_platform_impl(
        f: *mut c_void,
        err: *mut c_char,
        err_len: usize,
    ) -> c_int;
    fn cordial_update_screen_orientation(
        f: *mut c_void,
        width: c_int,
        height: c_int,
        err: *mut c_char,
        err_len: usize,
    ) -> c_int;
}

fn cache_dir() -> PathBuf {
    std::env::var_os("XDG_CACHE_HOME")
        .map(PathBuf::from)
        .or_else(|| std::env::var_os("HOME").map(|h| PathBuf::from(h).join(".cache")))
        .unwrap_or_else(std::env::temp_dir)
        .join("tonic")
}

fn take_c_err(err: Vec<u8>) -> String {
    let end = err.iter().position(|&b| b == 0).unwrap_or(err.len());
    String::from_utf8_lossy(&err[..end]).into_owned()
}

fn short_name(name: &str) -> &str {
    name.rsplit('_').next().unwrap_or(name)
}

fn link_ca(source: &Path, dest: &Path) {
    if !source.exists() {
        return;
    }
    if let Some(parent) = dest.parent() {
        let _ = std::fs::create_dir_all(parent);
    }
    if std::fs::read_link(dest).ok().as_deref() == Some(source) {
        return;
    }
    let _ = std::fs::remove_file(dest);
    let _ = std::os::unix::fs::symlink(source, dest);
}

const RELATIVE_DIRS: &[&str] = &[
    "files",
    "cache",
    "shared_prefs",
    "rbx-storage",
    "appData",
    "appData/LocalStorage",
    "appData/rbx-storage",
    "appData/ClientSettings",
    "files/appData",
    "files/appData/LocalStorage",
    "files/appData/OTAPatchBackups",
    "files/appData/rbx-storage",
    "cache/ContentProvider_2",
    "cache/rbx-storage",
    "cache/sounds",
    "sdcard/Android/data/com.roblox.client",
    "sdcard/Android/data/com.roblox.client/files",
    "sdcard/Android/data/com.roblox.client/cache",
];

fn create_layout(root: &str) {
    for base in [root, "."] {
        for rel in RELATIVE_DIRS {
            let _ = std::fs::create_dir_all(format!("{base}/{rel}"));
        }
    }
}

fn resolve_asset_folder(apk: Option<&Path>) -> Result<(String, Option<PathBuf>), String> {
    let Some(apk) = apk else {
        return Ok((String::new(), None));
    };
    let apk = std::fs::canonicalize(apk).map_err(|e| format!("--apk {}: {e}", apk.display()))?;
    crate::android::asset::set_apk(&apk)?;
    let base = cache_dir().join("assets");
    match crate::android::asset::extract_to(&base) {
        Ok(dir) => {
            crate::android::asset::set_asset_root(&dir);
            let content = dir.join("content");
            Ok((content.display().to_string(), Some(dir)))
        }
        Err(e) => {
            println!("[engine] asset extraction failed ({e}); using APK path");
            Ok((apk.display().to_string(), None))
        }
    }
}

fn symbol_addr(lib: Library, hook: HookId) -> usize {
    crate::roblox_abi::resolve(&lib, hook).map_or(0, |p| p as usize)
}

fn call_static_strings_native(
    lib: Library,
    hook: HookId,
    class: &str,
    args: &[&str],
) -> Result<(), String> {
    let Some(f) = crate::roblox_abi::resolve(&lib, hook) else {
        return Err(format!("{} not exported", hook.primary()));
    };
    // SAFETY: `f` is the resolved JNI native named above and every string
    // argument outlives the call.
    unsafe { game_activity::call_static_strings(f, class, args) }
}

fn call_bare_native(lib: Library, hook: HookId) -> Result<(), String> {
    let Some(f) = crate::roblox_abi::resolve(&lib, hook) else {
        return Err(format!("{} not exported", hook.primary()));
    };
    // SAFETY: `f` is a zero-argument JNI native resolved from libroblox.so.
    unsafe { game_activity::call_bare(f) }
}

static PROCESS_START: OnceLock<std::time::Instant> = OnceLock::new();

fn elapsed_ms() -> u128 {
    PROCESS_START
        .get_or_init(std::time::Instant::now)
        .elapsed()
        .as_millis()
}

/// `fetch-apk`: obtain, verify against Roblox's pinned signing certificate and
/// extract an APK into the destination cache directory.
pub fn fetch_apk(opt: &FetchApkOptions) -> Result<(), String> {
    let dest = opt.dest.clone().unwrap_or_else(|| cache_dir().join("apk"));
    let staging = dest.join(format!(".fetch-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&staging);
    std::fs::create_dir_all(&staging)
        .map_err(|e| format!("could not create staging dir {}: {e}", staging.display()))?;
    let cancel = crate::update::provider::Cancel::new();
    let mut last_bytes = 0u64;
    let mut progress = |p: crate::update::provider::Progress| match p {
        crate::update::provider::Progress::Asking { provider } => {
            println!("[fetch-apk] asking {provider}")
        }
        crate::update::provider::Progress::Fetching { file, done, total } => {
            let step = 16 * 1024 * 1024;
            if done == 0 || total == Some(done) || done.saturating_sub(last_bytes) >= step {
                last_bytes = done;
                match total {
                    Some(t) if t > 0 => {
                        println!("[fetch-apk] fetching {file}: {done}/{t} bytes")
                    }
                    _ => println!("[fetch-apk] fetching {file}: {done} bytes"),
                }
            }
        }
        crate::update::provider::Progress::Verifying { file } => {
            println!("[fetch-apk] verifying Roblox signature: {file}")
        }
    };
    let obtained = if let Some(url) = opt.apk_url.as_deref() {
        crate::update::provider::obtain_url(url, opt.sha256, &cancel, &staging, &mut progress)
    } else {
        crate::update::provider::obtain(
            None,
            crate::update::provider::Want::Newest,
            &cancel,
            &staging,
            &mut progress,
        )
    }
    .map_err(|e| e.to_string())?;
    println!(
        "[fetch-apk] verified signer {}",
        obtained.certificate_sha256()
    );
    let installed =
        crate::update::install::install_obtained(&obtained, &dest).map_err(|e| e.to_string())?;
    let _ = std::fs::remove_dir_all(&staging);
    // Only the isolated dashboard installer opts into pre-extracting immutable assets.
    if let Some(dir) = std::env::var_os("TONIC_PREPARE_ASSETS") {
        crate::android::asset::set_apk(&installed.apk)?;
        crate::android::asset::extract_to(Path::new(&dir))?;
    }
    println!("[fetch-apk] version={}", installed.version);
    println!("[fetch-apk] apk={}", installed.apk.display());
    println!("[fetch-apk] lib_dir={}", installed.lib_dir.display());
    Ok(())
}

/// Boot the headless engine and pump until `--run` expires. Exits via `_exit`
/// so Roblox's Android atexit handlers do not run during teardown.
pub fn run(opt: EngineOptions) -> ! {
    let _ = PROCESS_START.get_or_init(std::time::Instant::now);
    // Apply Mesa/allocator knobs before `perf::start` or any other thread can
    // spawn, and before Mesa is dlopened.
    let process_tuning = opt.graphics.apply_process_tuning();
    let metrics = crate::perf::start(opt.metrics_interval, opt.perf_threads);
    match run_inner(opt, &process_tuning) {
        Ok(()) => {
            metrics.finish();
            crate::exit_process(0)
        }
        Err(e) => {
            eprintln!("[tonic] engine boot failed: {e}");
            metrics.finish();
            crate::exit_process(1);
        }
    }
}

fn run_inner(
    opt: EngineOptions,
    process_tuning: &crate::graphics::ProcessTuning,
) -> Result<(), String> {
    let _claim = profile::claim_profile(&opt.profile)?;
    println!("[engine] profile: {}", profile::active().display());
    let device_profile = crate::device_profile::resolve_and_activate(
        &profile::active(),
        opt.device_profile.as_deref(),
    )?;
    println!(
        "[engine] device profile: {}",
        crate::device_profile::describe(device_profile)
    );
    let graphics_config = opt.graphics;
    let viewport_width = graphics_config.viewport_width;
    let viewport_height = graphics_config.viewport_height;
    graphics_config.report(process_tuning, opt.metrics_interval);
    crate::graphics::install_render_services();

    let lib_dir = std::fs::canonicalize(&opt.lib_dir)
        .map_err(|e| format!("--lib-dir {}: {e}", opt.lib_dir.display()))?;
    if !lib_dir.is_dir() {
        return Err(format!(
            "--lib-dir {} is not a directory",
            lib_dir.display()
        ));
    }
    let library_path = lib_dir.join(crate::update::engine::LIBRARY);
    if !library_path.is_file() {
        return Err(format!(
            "{} not found in --lib-dir {}",
            crate::update::engine::LIBRARY,
            lib_dir.display()
        ));
    }
    let engine_ver = crate::update::engine::version_of(&library_path).unwrap_or_default();
    if engine_ver.is_empty() {
        println!("[engine] version not readable from libroblox.so");
    } else {
        println!("[engine] version {engine_ver}");
    }
    crate::device_profile::set_engine_version(&engine_ver)
        .map_err(|e| format!("engine version: {e}"))?;

    let control_path =
        crate::control::resolve_socket_path(&profile::active(), opt.control_socket.as_deref());
    crate::control::note_activity("starting", None);
    let _control = crate::control::ControlServer::start(
        &control_path,
        std::sync::Arc::new(crate::control::RuntimeBackend::new(&graphics_config)),
    )?;
    println!("[engine] control socket: {}", control_path.display());

    let _ = crate::android::system::install();
    let (asset_folder, asset_root) = resolve_asset_folder(opt.apk.as_deref())?;

    let mut cookie_value = match opt.cookie_env.as_deref() {
        None if opt.cookie_stdin => {
            use std::io::{IsTerminal, Read};
            let stdin = std::io::stdin();
            if stdin.is_terminal() {
                return Err("use a private pipe for session input".into());
            }
            let mut input = String::new();
            stdin
                .lock()
                .take(8194)
                .read_to_string(&mut input)
                .map_err(|_| "session input unavailable")?;
            if input.ends_with('\n') {
                input.pop();
            }
            crate::cookies::validate_cookie_value(&input)?;
            Some(input)
        }
        Some(var) => {
            let raw = std::env::var(var)
                .map_err(|_| format!("--cookie-env {var}: environment variable is not set"))?;
            let value = raw.trim().to_string();
            crate::cookies::validate_cookie_value(&value)
                .map_err(|e| format!("--cookie-env {var}: {e}"))?;
            Some(value)
        }
        None => None,
    };
    crate::identity::listen();
    if !crate::identity::restore() {
        if let Some(cookie) = cookie_value.as_deref() {
            let (_, rotated) = crate::identity::adopt_from_cookie_with_rotation(cookie);
            if let Some(updated) = rotated {
                println!("[identity] rotated .ROBLOSECURITY from response (value not logged)");
                cookie_value = Some(updated);
            }
        }
    }
    if let Some(cookie) = cookie_value.as_deref() {
        crate::cookies::set_injected_cookie(cookie).map_err(|e| format!("session: {e}"))?;
        println!("[cookies] session supplied (value not logged)");
    }

    {
        // The startup probe is always offscreen/surfaceless: on a desktop
        // display the real cpu-render window is created later by the engine's
        // own eglCreateWindowSurface, avoiding a transient window flash (and a
        // pbuffer probe on a window-only EGL config).
        let probe_config = crate::graphics::GraphicsConfig::for_mode(GraphicsMode::Minimal);
        let probe = HeadlessGraphics::start_with_config(&probe_config)?;
        if let Ok(renderer) = probe.renderer() {
            println!("[graphics] renderer: {renderer}");
        }
    }
    let boot_graphics = if graphics_config.draw_skip == DrawSkip::Off {
        graphics_config
    } else {
        let mut boot = graphics_config;
        boot.draw_skip = DrawSkip::Off;
        boot
    };
    crate::graphics::configure_config(&boot_graphics)?;
    if graphics_config.draw_skip != DrawSkip::Off {
        crate::graphics::set_deferred_draw_skip(graphics_config.draw_skip);
        println!(
            "[graphics] draw-skip deferred until startup completes: {}",
            graphics_config.draw_skip.label()
        );
    }
    let _window = VirtualWindow::start(viewport_width, viewport_height, FORMAT_RGBA_8888)?;
    println!(
        "[window] virtual GameActivity {viewport_width}x{viewport_height} focus={}",
        game_activity::has_focus()
    );
    crate::android::config::set_screen(viewport_width, viewport_height);
    game_activity::set_display_size(viewport_width, viewport_height);
    game_activity::set_display_physical_mm(0, 0);
    game_activity::set_ui_mode_night(0);
    game_activity::set_touchscreen_present(false);
    crate::bionic::announce_audio_backend();
    crate::audio::run_smoke().map_err(|e| format!("null audio smoke failed: {e}"))?;

    let root = profile::engine_data().display().to_string();
    let files = format!("{root}/files");
    let cache = format!("{root}/cache");
    let external = format!("{root}/external");
    let run_root = profile::engine_root().join("run");
    std::fs::create_dir_all(run_root.join("exe"))
        .map_err(|e| format!("could not create {}: {e}", run_root.display()))?;
    for d in [&files, &cache, &external] {
        std::fs::create_dir_all(d).map_err(|e| format!("could not create {d}: {e}"))?;
    }
    if let Some(asset_root) = &asset_root {
        let ca = asset_root.join("ssl/cacert.pem");
        link_ca(&ca, &run_root.join("exe/cacert.pem"));
        link_ca(&ca, &Path::new(&files).join("exe/cacert.pem"));
    }
    std::env::set_current_dir(&run_root)
        .map_err(|e| format!("could not enter {}: {e}", run_root.display()))?;
    create_layout(&root);

    crate::android::system::set_files_dir(Path::new(&files));

    let (imports, unreadable) = crate::elf::undefined_symbols_in_dir(&lib_dir);
    for (path, why) in &unreadable {
        println!("[engine] warning: could not read imports from {path}: {why}");
    }
    let mut table = crate::symtab::build(opt.host_libc, &imports);
    let siblings = crate::elf::defined_symbols_in_dir(&lib_dir);
    table.unprovidable.retain(|u| !siblings.contains(&u.symbol));
    let totals = table.totals();
    println!(
        "[engine] symbol table: {} tonic, {} host, {} stub across {} libraries",
        totals.tonic,
        totals.host,
        totals.stub,
        table.libraries.len()
    );
    if !table.unprovidable.is_empty() {
        let strong = table
            .unprovidable
            .iter()
            .filter(|u| u.binding == crate::elf::Binding::Strong)
            .count();
        let weak = table.unprovidable.len() - strong;
        println!(
            "[engine] {} import(s) unresolved by Tonic/host/stubs ({strong} strong, {weak} weak)",
            table.unprovidable.len()
        );
        for unresolved in &table.unprovidable {
            let binding = match unresolved.binding {
                crate::elf::Binding::Strong => "strong",
                crate::elf::Binding::Weak => "weak",
            };
            println!(
                "[engine] unresolved ({binding}): {} -- {}",
                unresolved.symbol, unresolved.why
            );
        }
    }

    tonic_linker_sys::init_linker();
    for (name, entries) in &table.libraries {
        let symbols: Vec<(String, *mut c_void)> = entries
            .iter()
            .map(|e| (e.symbol.to_string(), e.address))
            .collect();
        tonic_linker_sys::register(name, &symbols).map_err(|e| format!("register {name}: {e}"))?;
    }
    tonic_linker_sys::set_library_path(lib_dir.to_string_lossy().as_ref())?;
    let lib = tonic_linker_sys::dlopen(
        library_path.to_string_lossy().as_ref(),
        tonic_linker_sys::RTLD_NOW,
    )
    .map_err(|e| format!("dlopen {} failed: {e}", library_path.display()))?;
    let (code_base, code_size) = lib.code_region();
    println!(
        "[engine] loaded base={:#x} code={:#x}+{} bytes",
        lib.base(),
        code_base,
        code_size
    );
    let exports = crate::elf::defined_symbols(&library_path)
        .map_err(|e| format!("could not read engine exports: {e}"))?;
    let abi_preflight = crate::roblox_abi::preflight_exports(&exports);
    abi_preflight.report();
    if !abi_preflight.ok() {
        return Err(format!(
            "ABI preflight failed: {} required hook(s) missing",
            abi_preflight.missing_required.len()
        ));
    }

    let input_missing = crate::android::input::arm(lib);
    if input_missing.is_empty() {
        println!("[engine] input natives resolved");
    } else {
        println!(
            "[engine] input natives not exported: {}",
            input_missing.join(", ")
        );
    }

    if !tonic_linker_sys::ensure_jni_vm_ready() {
        return Err("failed to initialize libjnivm JavaVM".into());
    }
    if let Some(onload) = lib.symbol("JNI_OnLoad") {
        // SAFETY: `onload` is the resolved JNI_OnLoad export from libroblox.so.
        match unsafe { tonic_linker_sys::jni_call_onload(onload) } {
            Ok(rc) => println!("[engine] JNI_OnLoad returned {rc:#x}"),
            Err(e) => eprintln!("[engine] JNI_OnLoad failed: {e}"),
        }
    }
    if !crate::android::looper::prepare_for_current_thread() {
        return Err("could not prepare ALooper for the current thread".into());
    }

    let (settings_body, _) = crate::client_settings::load_reporting(None);
    let settings = settings_body.unwrap_or_default();

    let cacert_ready = Path::new(&format!("{files}/exe/cacert.pem")).exists();
    for (hook, args) in [
        (HookId::NativeSetFilesDirectory, vec![files.as_str()]),
        (HookId::NativeSetCacheDirectory, vec![cache.as_str()]),
    ] {
        if hook == HookId::NativeSetFilesDirectory && !cacert_ready {
            println!("[engine] early files directory skipped: no cacert.pem link");
            continue;
        }
        match call_static_strings_native(lib, hook, SETTINGS_CLASS, &args) {
            Ok(()) => println!("[engine] {} ok (early)", short_name(hook.primary())),
            Err(e) => println!(
                "[engine] {} failed (early): {e}",
                short_name(hook.primary())
            ),
        }
    }

    // Mocktail sets base/api URLs early so the engine's service URLs are
    // absolute instead of resolving `https://apis/`-style bare origins. The
    // second argument is api.roblox.com rather than a second copy of the web
    // origin (Cordial's wrong-second-argument run broke sign-in).
    let base_url_args = ["https://www.roblox.com/", "https://api.roblox.com/"];
    match call_static_strings_native(
        lib,
        HookId::NativeSetBaseUrl,
        SETTINGS_CLASS,
        &base_url_args,
    ) {
        Ok(()) => println!("[engine] nativeSetBaseUrl ok (early)"),
        Err(e) => println!("[engine] nativeSetBaseUrl failed (early): {e}"),
    }

    let Some(init_native) = crate::roblox_abi::resolve(&lib, HookId::InitializeNativeCode) else {
        return Err("GameActivity.initializeNativeCode is not exported by this build".into());
    };
    println!("[engine] calling GameActivity.initializeNativeCode");
    // SAFETY: `init_native` is the resolved initializeNativeCode export from
    // libroblox.so and the path strings outlive the call.
    let initialized = unsafe { game_activity::initialize(init_native, &files, &files, &files) };
    let handle = initialized.map_err(|e| format!("initializeNativeCode failed: {e}"))?;
    println!("[engine] native handle {handle:#x}");

    crate::android::config::set_screen(viewport_width, viewport_height);
    game_activity::set_display_size(viewport_width, viewport_height);
    game_activity::set_display_physical_mm(0, 0);
    crate::android::system::set_files_dir(Path::new(&files));
    create_layout(&root);

    if let Some(f) = crate::roblox_abi::resolve(&lib, HookId::NativeSetDeviceInfo) {
        // SAFETY: resolved setDeviceInfo export from libroblox.so.
        match unsafe { game_activity::set_device_info(f, viewport_width, viewport_height) } {
            Ok(()) => println!("[engine] device info set"),
            Err(e) => println!("[engine] nativeSetDeviceInfo failed: {e}"),
        }
    }
    if let Some(f) = crate::roblox_abi::resolve(&lib, HookId::NativePassCurrentDisplayRefreshRate) {
        // SAFETY: resolved refresh-rate export from libroblox.so.
        let _ = unsafe { game_activity::pass_current_refresh_rate(f, 60.0) };
    }
    if let Some(f) = crate::roblox_abi::resolve(&lib, HookId::NativePassSupportedRefreshRates) {
        // SAFETY: resolved refresh-rate export from libroblox.so.
        let _ = unsafe { game_activity::pass_supported_refresh_rates(f, &[60.0]) };
    }
    if let Some(f) = crate::roblox_abi::resolve(&lib, HookId::InitStorageManagerNativeV3) {
        // SAFETY: resolved storage-manager export; both paths outlive the call.
        match unsafe { game_activity::init_storage_manager(f, &files, &cache) } {
            Ok(()) => println!("[engine] storage manager initialised"),
            Err(e) => println!("[engine] initStorageManagerNativeV3 failed: {e}"),
        }
    }
    let prefs = format!("{files}/appData/GlobalBasicSettings_13.xml");
    let policy = ["content/guac/defaultConfigs/GuacDefaultPolicy-GlobalDist.json"];
    let prefs_args = [prefs.as_str()];
    let asset_args = [asset_folder.as_str()];
    let version_args = [engine_ver.as_str()];
    let platform_args = ["GoogleAndroidApp"];
    let channel_args = ["production"];
    let dirs2: [(HookId, &str, &[&str]); 6] = [
        (
            HookId::NativeSetDefaultAppPolicyFile,
            SETTINGS_CLASS,
            &policy,
        ),
        (
            HookId::NativeSetPreferencesFile,
            SETTINGS_CLASS,
            &prefs_args,
        ),
        (HookId::NativeSetAssetPath, MAIN_ACTIVITY_CLASS, &asset_args),
        (
            HookId::NativeSetRobloxVersion,
            SETTINGS_CLASS,
            &version_args,
        ),
        (
            HookId::NativeOverrideChannelPlatformName,
            SETTINGS_CLASS,
            &platform_args,
        ),
        (
            HookId::NativeSetRobloxChannel,
            SETTINGS_CLASS,
            &channel_args,
        ),
    ];
    for (hook, class, args) in dirs2 {
        match call_static_strings_native(lib, hook, class, args) {
            Ok(()) => println!("[engine] {} ok", short_name(hook.primary())),
            Err(e) => println!("[engine] {} failed: {e}", short_name(hook.primary())),
        }
    }

    if let Some(f) = crate::roblox_abi::resolve(&lib, HookId::JniAssetManagerSetupInitNative) {
        // SAFETY: resolved asset-manager init export from libroblox.so.
        match unsafe { game_activity::asset_manager_init(f) } {
            Ok(()) => println!("[engine] initNative asset manager ok"),
            Err(e) => println!("[engine] initNative asset manager failed: {e}"),
        }
    }
    if let Some(f) = crate::roblox_abi::resolve(&lib, HookId::LocalStorageSetPlatformImpl) {
        let mut err = vec![0u8; 512];
        // SAFETY: `f` is the resolved setPlatformImpl export and `err` is a
        // live writable buffer.
        let rc = unsafe {
            cordial_local_storage_set_platform_impl(f, err.as_mut_ptr() as *mut c_char, err.len())
        };
        if rc == 0 {
            println!("[engine] setPlatformImpl ok");
        } else {
            println!("[engine] setPlatformImpl failed: {}", take_c_err(err));
        }
    }
    if let Some(f) = crate::roblox_abi::resolve(&lib, HookId::NativeAppBridgeSetInitParams) {
        // SAFETY: resolved setInitParams export; asset folder outlives call.
        match unsafe {
            game_activity::set_init_params(f, &asset_folder, viewport_width, viewport_height)
        } {
            Ok(()) => println!("[engine] init params set"),
            Err(e) => println!("[engine] init params failed: {e}"),
        }
    }
    if let Some(f) = crate::roblox_abi::resolve(&lib, HookId::NativeUpdateScreenOrientation) {
        let mut err = vec![0u8; 512];
        // SAFETY: `f` is the resolved orientation export and `err` is live.
        let rc = unsafe {
            cordial_update_screen_orientation(
                f,
                viewport_width,
                viewport_height,
                err.as_mut_ptr() as *mut c_char,
                err.len(),
            )
        };
        if rc == 0 {
            println!("[engine] screen orientation set");
        } else {
            println!(
                "[engine] nativeUpdateScreenOrientation failed: {}",
                take_c_err(err)
            );
        }
    }

    let files_args = [files.as_str()];
    let cache_args = [cache.as_str()];
    let external_args = [external.as_str()];
    let base_data_args = [files.as_str(), cache.as_str()];
    let dirs: [(HookId, &[&str]); 4] = [
        (HookId::NativeSetFilesDirectory, &files_args),
        (HookId::NativeSetCacheDirectory, &cache_args),
        (HookId::NativeSetExternalDirectory, &external_args),
        (HookId::NativeSetBaseDataDirectories, &base_data_args),
    ];
    for (hook, args) in dirs {
        match call_static_strings_native(lib, hook, SETTINGS_CLASS, args) {
            Ok(()) => println!("[engine] {} ok", short_name(hook.primary())),
            Err(e) => println!("[engine] {} failed: {e}", short_name(hook.primary())),
        }
    }

    let push = crate::roblox_abi::resolve(&lib, HookId::NativeSetMultipleCookies);
    let pull = crate::roblox_abi::resolve(&lib, HookId::NativeGetCookiesForDomain);
    match push {
        Some(f) => {
            // SAFETY: `f` is the resolved nativeSetMultipleCookies export.
            unsafe { crate::cookies::set_push(f) };
        }
        None => println!("[cookies] nativeSetMultipleCookies not exported"),
    }
    match pull {
        Some(f) => {
            // SAFETY: `f` is the resolved nativeGetCookiesForDomain export.
            unsafe { crate::cookies::set_pull(f) };
        }
        None => println!("[cookies] nativeGetCookiesForDomain not exported"),
    }
    if let Some(f) = crate::roblox_abi::resolve(&lib, HookId::UpdateOnSetCookieHandler) {
        // SAFETY: `f` is the resolved cookie-handler export and sink is static.
        match unsafe { game_activity::cookies_register_handler(f, crate::cookies::observe_host) } {
            Ok(()) => println!("[cookies] OnSetCookieHandler registered"),
            Err(e) => println!("[cookies] updateOnSetCookieHandler failed: {e}"),
        }
    }

    for hook in [
        HookId::NativeGameGlobalInit,
        HookId::NativeUpdateAdapterInit,
    ] {
        match call_bare_native(lib, hook) {
            Ok(()) => println!("[engine] {} ok", short_name(hook.primary())),
            Err(e) => println!("[engine] {} failed: {e}", short_name(hook.primary())),
        }
    }

    // Mocktail V2 startup delivers the client-settings document synchronously
    // before the app bridge starts: nativeInitClientSettings(String, String,
    // String)I takes the settings JSON and two auxiliary strings, and
    // nativePostClientSettingsLoadedInitialization3(List)V takes the empty
    // previous-exit-reason list. This replaces Cordial's deferred two-boot
    // handshake and late post-settings retry.
    let settings_native = symbol_addr(lib, HookId::NativeInitClientSettings);
    if settings_native == 0 {
        println!(
            "[boot] +{}ms nativeInitClientSettings not exported by this build",
            elapsed_ms()
        );
    } else {
        println!(
            "[boot] +{}ms nativeInitClientSettings start ({} bytes)",
            elapsed_ms(),
            settings.len()
        );
        // SAFETY: `settings_native` was resolved from libroblox.so and the
        // settings string and literals outlive the call.
        match unsafe {
            game_activity::init_client_settings(settings_native as *mut c_void, &settings, "", "")
        } {
            Ok(code) => println!(
                "[boot] +{}ms nativeInitClientSettings -> {code}",
                elapsed_ms()
            ),
            Err(e) => println!(
                "[boot] +{}ms nativeInitClientSettings failed: {e}",
                elapsed_ms()
            ),
        }
        let native = settings_native;
        crate::flag_reapply::start(crate::flag_reapply::Hooks {
            call: Box::new(move |settings| {
                // SAFETY: `native` was resolved from the loaded, never-unloaded
                // libroblox.so and is a static JNI native.
                unsafe {
                    game_activity::init_client_settings(native as *mut c_void, settings, "", "")
                }
            }),
            document: Box::new(crate::client_settings::reapply_document),
        });
    }
    let post_native = symbol_addr(lib, HookId::NativePostClientSettingsLoadedInitialization3);
    if post_native == 0 {
        println!(
            "[boot] +{}ms nativePostClientSettingsLoadedInitialization3 not exported by this build",
            elapsed_ms()
        );
    } else {
        // SAFETY: `post_native` was resolved from libroblox.so and is a static
        // JNI native taking a List; the C shim supplies an empty ArrayList.
        match unsafe { game_activity::post_client_settings_loaded(post_native as *mut c_void) } {
            Ok(()) => println!(
                "[boot] +{}ms nativePostClientSettingsLoadedInitialization3 ok",
                elapsed_ms()
            ),
            Err(e) => println!(
                "[boot] +{}ms nativePostClientSettingsLoadedInitialization3 failed: {e}",
                elapsed_ms()
            ),
        }
    }

    let Some(ab_init) = crate::roblox_abi::resolve(&lib, HookId::NativeAppBridgeV2InitWithParams)
    else {
        return Err("nativeAppBridgeV2InitWithParams is not exported by this build".into());
    };
    // SAFETY: resolved app-bridge init export; asset folder outlives call.
    unsafe {
        game_activity::appbridge_init(ab_init, &asset_folder, viewport_width, viewport_height)
    }
    .map_err(|e| format!("app bridge init failed: {e}"))?;
    println!("[engine] app bridge initialised");

    if let Some(f) = push {
        // SAFETY: `f` is the resolved cookie setter; restore submits stored
        // strings and the injected cookie to the loaded engine.
        let restored = unsafe { crate::cookies::restore(f) };
        println!("[cookies] restored {restored} domain(s)");
    }
    if let Some(f) = crate::roblox_abi::resolve(&lib, HookId::NativeSetUserId) {
        // SAFETY: `f` is the resolved nativeSetUserId export; the helper does
        // not log the user id.
        if unsafe { crate::identity::push_user_id(f) } {
            println!("[identity] engine told the signed-in user");
        }
    }
    if let Some(url) = &opt.join_url {
        let outcome = crate::deeplink::deliver(lib, url);
        println!("[deeplink] outcome: {outcome:?}");
    }
    crate::linking::arm(lib);
    crate::permissions::arm(lib);
    // Tonic boots the app shell through the app bridge, not Roblox's Java
    // `ActivityNativeMain`, so nothing else subscribes to `Game.launch`. The
    // 2.749 live run showed that without this subscriber the app shell
    // published the launch and nothing ever called
    // `nativeAppBridgeV2StartGameWithParam` (last_place stayed 0). Arm on by
    // default; `TONIC_ARM_GAME_LAUNCH=0` and `TONIC_NO_GAME_LAUNCH` remain the
    // controls.
    let arm_launch = std::env::var("TONIC_ARM_GAME_LAUNCH")
        .map(|v| !matches!(v.as_str(), "0" | "off" | "false" | "no"))
        .unwrap_or(true);
    if arm_launch {
        crate::game_launch::arm(lib, &asset_folder, viewport_width, viewport_height);
        crate::game_launch::arm_live(lib);
    }

    if let Some(f) = crate::roblox_abi::resolve(&lib, HookId::NativeAppBridgeStartLuaAppDM) {
        // SAFETY: resolved StartLuaAppDM export from libroblox.so.
        match unsafe { game_activity::appbridge_call_bare(f) } {
            Ok(()) => println!("[engine] Lua app DataModel started"),
            Err(e) => println!("[engine] StartLuaAppDM failed: {e}"),
        }
    }
    if let Some(f) = crate::roblox_abi::resolve(&lib, HookId::SetTaskSchedulerBackgroundMode) {
        // SAFETY: resolved scheduler-mode export; literals outlive the call.
        match unsafe {
            game_activity::call_static_bool_string(
                f,
                "com/roblox/engine/jni/NativeGLInterface",
                false,
                "ASMA.start",
            )
        } {
            Ok(()) => println!("[engine] task scheduler foregrounded"),
            Err(e) => println!("[engine] setTaskSchedulerBackgroundMode failed: {e}"),
        }
    }
    let Some(start_app) =
        crate::roblox_abi::resolve(&lib, HookId::NativeAppBridgeV2StartAppWithParams)
    else {
        return Err("nativeAppBridgeV2StartAppWithParams is not exported by this build".into());
    };
    // SAFETY: resolved StartApp export; asset folder outlives the call.
    unsafe {
        game_activity::appbridge_start_app(
            start_app,
            &asset_folder,
            viewport_width,
            viewport_height,
        )
    }
    .map_err(|e| format!("StartApp failed: {e}"))?;
    println!("[engine] app started with surface");

    for (hook, game) in [
        (
            HookId::NativeAppBridgeV2UpdateSurfaceAppWithPlatformParams,
            false,
        ),
        (
            HookId::NativeAppBridgeV2UpdateSurfaceGameWithPlatformParams,
            true,
        ),
    ] {
        match crate::roblox_abi::resolve(&lib, hook) {
            Some(f) => {
                // SAFETY: resolved UpdateSurface export; strings outlive call.
                match unsafe {
                    game_activity::appbridge_update_surface(
                        f,
                        &asset_folder,
                        viewport_width,
                        viewport_height,
                        game,
                    )
                } {
                    Ok(()) => println!(
                        "[engine] UpdateSurface {} ok",
                        if game { "game" } else { "app" }
                    ),
                    Err(e) => println!("[engine] UpdateSurface failed: {e}"),
                }
            }
            None => {
                println!(
                    "[engine] UpdateSurface {} not exported",
                    if game { "game" } else { "app" }
                );
                crate::unimplemented::placeholder(
                    if game {
                        "nativeAppBridgeV2UpdateSurfaceGameWithPlatformParams"
                    } else {
                        "nativeAppBridgeV2UpdateSurfaceAppWithPlatformParams"
                    },
                    "not exported by this build; not called",
                );
            }
        }
    }

    match game_activity::set_input_connection(handle) {
        Ok(Some(())) => println!("[engine] InputConnection registered"),
        Ok(None) => println!("[engine] setInputConnectionNative not registered yet"),
        Err(e) => println!("[engine] setInputConnectionNative failed: {e}"),
    }

    crate::control::note_state_if_current("starting", "running");
    let secs = opt.run_seconds;
    println!("[engine] pumping ALooper for {secs}s");
    crate::android::looper::pump(Duration::from_secs(secs), None);
    crate::control::note_state("stopping");
    crate::cookies::flush("shutdown");
    crate::storage::report(Path::new(&files));
    crate::audio::report_diagnostics();
    if opt.join_url.is_some() {
        crate::deeplink::report_progress();
    }
    if opt.report_unimplemented {
        crate::stubs::report();
        crate::unimplemented::report();
    }
    println!(
        "[engine] run complete: home_ready={} games_loaded={} flags_failed={} last_place={}",
        game_activity::home_ready(),
        game_activity::games_loaded(),
        game_activity::flags_failed(),
        game_activity::last_place()
    );
    Ok(())
}
