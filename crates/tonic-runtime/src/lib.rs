//! Tonic's runtime layer: symbol routing, headless Android/EGL/audio shims,
//! JNI/GameActivity bring-up, APK verification/extraction, and ELF import
//! parsing.
//!
//! Adapted from Cordial's `crates/cordial-runtime` (GPL-3.0-or-later) with
//! desktop-only GTK4/Wayland/X11/PipeWire/PulseAudio/ALSA/OSS/Deno plugins,
//! `org.freedesktop.secrets`, and VR/`dynarmic` removed.

// This crate is the ABI boundary for the ported bionic linker and native
// shims: the raw pointers cross here and nowhere else in the workspace.
#![allow(unsafe_code)]

pub mod android;
pub mod apk;
pub mod apk_signature;
pub mod audio;
pub mod audit;
pub mod bionic;
pub mod cli;
pub mod client_settings;
pub mod control;
pub mod cookies;
pub mod deeplink;
pub mod device_profile;
pub mod elf;
pub mod engine;
mod ffi_util;
pub mod flag_reapply;
pub mod flags;
pub mod game_launch;
pub mod game_log;
pub mod graphics;
pub mod identity;
pub mod linking;
pub mod perf;
pub mod permissions;
pub mod profile;
pub mod roblox_abi;
pub mod roblox_api;
pub mod screenshot;
mod secret_file;
mod session_store;
pub mod sha256;
pub mod storage;
pub mod stubs;
pub mod symtab;
pub mod unimplemented;
pub mod update;
pub mod version;
pub mod window;

use tonic_core::ipc::GraphicsMode;

/// Terminate without running Roblox's Android atexit handlers or destructors.
pub fn exit_process(code: i32) -> ! {
    // SAFETY: `_exit` is async-signal-safe and terminates without user handlers.
    unsafe { libc::_exit(code) }
}

/// Smoke-initializes the ported AOSP Bionic linker, `libjnivm`, Phase 1A
/// headless graphics/audio/window adapters, and Phase 1B symbol routing.
pub fn bootstrap_smoke() -> Result<(), &'static str> {
    tonic_linker_sys::init_linker();
    if !tonic_linker_sys::ensure_jni_vm_ready() {
        return Err("failed to initialize libjnivm JavaVM");
    }
    let _mode = GraphicsMode::Minimal;
    let _graphics = graphics::HeadlessGraphics::start(GraphicsMode::Minimal)
        .map_err(|_| "failed to initialize headless EGL/GLES3 context")?;
    let _window = window::VirtualWindow::start_default()
        .map_err(|_| "failed to start virtual GameActivity window")?;
    audio::run_smoke().map_err(|_| "failed to run null audio smoke test")?;
    bootstrap_phase1b_smoke()?;
    Ok(())
}

/// Verifies Phase 1B symbol routing and Android framework wiring invariants
/// without touching an APK or network.
pub fn bootstrap_phase1b_smoke() -> Result<(), &'static str> {
    let table = symtab::build(false, &Default::default());
    for needed in [
        "libEGL.so",
        "libaaudio.so",
        "libOpenSLES.so",
        "libandroid.so",
    ] {
        if !table.libraries.contains_key(needed) {
            return Err("phase1b symbol table missing required virtual library");
        }
    }
    for withheld in symtab::WITHHELD_LIBRARIES {
        if table.libraries.contains_key(*withheld) {
            return Err("phase1b symbol table unexpectedly registered libvulkan");
        }
    }
    if !android::asset::overrides()
        .iter()
        .any(|(name, _)| *name == "AAssetManager_open")
    {
        return Err("phase1b asset manager overrides missing");
    }
    if !android::looper::overrides()
        .iter()
        .any(|(name, _)| *name == "ALooper_pollOnce")
    {
        return Err("phase1b looper overrides missing");
    }
    let _ = android::input::keysym_to_android('w' as std::ffi::c_ulong);
    Ok(())
}

#[cfg(test)]
pub(crate) static NATIVE_GRAPHICS_TEST_LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn smoke_bootstrap_succeeds_headless() {
        let _lock = NATIVE_GRAPHICS_TEST_LOCK
            .lock()
            .unwrap_or_else(|e| e.into_inner());
        bootstrap_smoke().expect("headless runtime bootstrap must succeed");
    }
}
