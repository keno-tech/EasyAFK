//! Tonic's headless implementation of the Android NDK APIs in
//! `libandroid.so`.
//!
//! Adapted from Cordial's `crates/cordial-runtime/src/android/mod.rs`
//! (GPL-3.0-or-later), with the X11/Wayland/GTK desktop backends removed.
//! Tonic keeps the headless pieces the engine needs:
//!
//! * `AAsset*` over the extracted APK (`asset`)
//! * `ALooper_*` over epoll (`looper`)
//! * `AConfiguration_*` (`config`)
//! * NDK media reader/codec/hardware-buffer refusal surface (`image_reader`)
//! * input translation and text editing helpers (`input`)
//! * Android `/system` path redirection (`system`)
//!
//! `ANativeWindow_*` lives in `native/game_activity.cpp` and is routed into
//! `libandroid.so` by [`crate::symtab`].

pub mod asset;
pub mod config;
pub mod display;
pub mod image_reader;
pub mod input;
pub mod looper;
pub mod stay_awake;
pub mod system;

use std::ffi::c_int;
use std::sync::atomic::{AtomicBool, Ordering};

static TRACE: AtomicBool = AtomicBool::new(false);

/// Log every Android API call.
pub fn set_trace(on: bool) {
    TRACE.store(on, Ordering::Relaxed);
}

pub fn tracing() -> bool {
    TRACE.load(Ordering::Relaxed)
}

pub(crate) fn trace(args: std::fmt::Arguments<'_>) {
    if TRACE.load(Ordering::Relaxed) {
        eprintln!("[android] {args}");
    }
}

/// The headless canvas in pixels. Native window geometry is the single source
/// of truth for the virtual GameActivity surface.
pub fn canvas_size() -> (i32, i32) {
    let w = tonic_linker_sys::game_activity::width();
    let h = tonic_linker_sys::game_activity::height();
    if w > 0 && h > 0 {
        (w, h)
    } else {
        (1280, 720)
    }
}

/// No display-server connection exists in headless mode.
pub fn connection_fd() -> Option<c_int> {
    None
}

/// No host compositor reports physical output dimensions.
pub fn display_physical_mm() -> Option<(i32, i32)> {
    None
}

pub fn backend_instr_geometry() -> String {
    let (w, h) = canvas_size();
    format!("headless {w}x{h}")
}

pub fn backend_set_fullscreen(_on: bool) {}

pub fn backend_close_window() {}

pub fn window_closed() -> bool {
    false
}

/// The virtual GameActivity keeps focus while it is alive.
pub fn backend_focused() -> Option<bool> {
    Some(tonic_linker_sys::game_activity::has_focus())
}

pub fn backend_visible() -> Option<bool> {
    Some(true)
}

pub fn pump_input_events(handle: i64) -> usize {
    display::pump_input_events(handle)
}

pub fn pump_window_only() {}

/// Everything the Android layer implements in the headless runtime.
pub fn overrides() -> Vec<(&'static str, *mut std::ffi::c_void)> {
    let mut v = asset::overrides();
    v.extend(config::overrides());
    v.extend(looper::overrides());
    v.extend(image_reader::overrides());
    v
}
