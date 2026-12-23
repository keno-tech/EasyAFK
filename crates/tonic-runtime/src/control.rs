//! Per-instance Unix control socket.
//!
//! A background thread serves length-prefixed JSON [`ControlRequest`] frames
//! from `tonic_core::ipc` without sleeping or blocking the ALooper pump.
//! Commands set existing atomic hooks (`game_launch::request_join`,
//! `game_launch::request_leave`, `looper::request_quit`); the pump applies
//! them on its own thread. Phase 4 adds live `SetMode` policy switching on
//! offscreen displays (refusing OS-window transitions honestly) and
//! `Screenshot` capture serviced on the EGL/render thread and written as an
//! owner-only PNG under `<profile>/screenshots/`.
//!
//! The socket is owner-only (`0600`), replaces only a stale unconnectable
//! socket, and is unlinked when the server is dropped on clean engine exit.

use crate::graphics::{mode_label, GraphicsConfig};
use crate::screenshot::{ImageFormat, ScreenshotInfo};
use std::io::{self, Read};
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};
use tonic_core::ipc::{
    read_frame, validate_launch_field, validate_send_key, validate_send_mouse, validate_send_text,
    write_frame, ControlRequest, ControlResponse, GraphicsMode, MouseAction, TextBox,
};
use tonic_linker_sys::game_activity;

const MAX_CONTROL_CONNECTIONS: usize = 8;
const CONNECTION_DEADLINE: Duration = Duration::from_secs(1);
const SCREENSHOT_CONNECTION_DEADLINE: Duration = Duration::from_millis(2500);
const READ_SLICE_TIMEOUT: Duration = Duration::from_millis(200);
const WRITE_TIMEOUT: Duration = Duration::from_millis(500);
const SCREENSHOT_TIMEOUT: Duration = Duration::from_millis(1500);

/// Structured process state returned by [`ControlRequest::Status`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ControlStatus {
    pub pid: u32,
    pub mode: GraphicsMode,
    pub fps: u16,
    pub state: String,
    pub place_id: Option<u64>,
    pub uptime_ms: u64,
    pub rss_kib: Option<u64>,
    pub peak_rss_kib: Option<u64>,
}

impl ControlStatus {
    pub fn into_response(self) -> ControlResponse {
        ControlResponse::Status {
            pid: self.pid,
            mode: self.mode,
            fps: self.fps,
            state: self.state,
            place_id: self.place_id,
            uptime_ms: self.uptime_ms,
            rss_kib: self.rss_kib,
            peak_rss_kib: self.peak_rss_kib,
        }
    }
}

/// The actions the control server can take against one runtime process.
///
/// A trait so the socket can be tested without booting `libroblox.so` or
/// touching the real global hooks.
pub trait ControlBackend: Send + Sync + 'static {
    fn status(&self) -> ControlStatus;
    /// Cheap identity for non-Status replies; must not read `/proc`.
    fn mode(&self) -> GraphicsMode;
    fn pid(&self) -> u32;
    fn launch(
        &self,
        place_id: u64,
        job_id: Option<String>,
        access_code: Option<String>,
        link_code: Option<String>,
    ) -> Result<(), String>;
    fn leave(&self) -> Result<(), String>;
    fn set_mode(&self, mode: GraphicsMode) -> Result<(), String>;
    fn set_tuning(&self, _mode: GraphicsMode, _fps: u16) -> Result<(), String> {
        Err("live tuning unavailable".into())
    }
    fn screenshot(&self, format: ImageFormat) -> Result<ScreenshotInfo, String>;
    /// The text box being edited, which the engine does not draw itself.
    fn text_box(&self) -> Option<TextBox> {
        None
    }
    fn send_key(&self, evdev_code: i32, down: bool, modifiers: i32) -> Result<(), String>;
    #[allow(clippy::too_many_arguments)]
    fn send_mouse(
        &self,
        action: MouseAction,
        x: f32,
        y: f32,
        dx: f32,
        dy: f32,
        button: i32,
        wheel: f32,
    ) -> Result<(), String>;
    fn send_text(&self, text: String, submit: bool) -> Result<(), String>;
    fn shutdown(&self) -> Result<(), String>;
}

#[derive(Debug, Clone)]
struct Activity {
    state: String,
    place_id: Option<u64>,
}

static ACTIVITY: Mutex<Activity> = Mutex::new(Activity {
    state: String::new(),
    place_id: None,
});

/// Record both the coarse state (`starting`, `running`, `joining`,
/// `in_game`, `idle`, ...) and the active place, if any.
pub fn note_activity(state: &str, place_id: Option<u64>) {
    let mut activity = ACTIVITY.lock().unwrap_or_else(|e| e.into_inner());
    activity.state = state.to_string();
    activity.place_id = place_id;
}

/// Change the coarse state while preserving the active place.
pub fn note_state(state: &str) {
    let mut activity = ACTIVITY.lock().unwrap_or_else(|e| e.into_inner());
    activity.state = state.to_string();
}

/// Replace a state only when it still holds `expected`, so a control request
/// received during boot is not overwritten by the post-boot `running` note.
pub fn note_state_if_current(expected: &str, state: &str) {
    let mut activity = ACTIVITY.lock().unwrap_or_else(|e| e.into_inner());
    if activity.state == expected {
        activity.state = state.to_string();
    }
}

fn activity() -> (String, Option<u64>) {
    let activity = ACTIVITY.lock().unwrap_or_else(|e| e.into_inner());
    (activity.state.clone(), activity.place_id)
}

/// Resolve the explicit `--control-socket` override or the default
/// `<profile>/control.sock`.
pub fn resolve_socket_path(profile_dir: &Path, override_path: Option<&Path>) -> PathBuf {
    override_path
        .map(Path::to_path_buf)
        .unwrap_or_else(|| profile_dir.join("control.sock"))
}

/// The real runtime backend: reads process telemetry, applies live graphics
/// policy changes, schedules render-thread screenshots, and sets the existing
/// game-launch/looper atomic hooks.
pub struct RuntimeBackend {
    config: Mutex<GraphicsConfig>,
    profile_dir: PathBuf,
    started: Instant,
}

impl RuntimeBackend {
    pub fn new(config: &GraphicsConfig) -> Self {
        Self::with_profile_dir(config, crate::profile::active())
    }

    pub fn with_profile_dir(config: &GraphicsConfig, profile_dir: PathBuf) -> Self {
        Self {
            config: Mutex::new(*config),
            profile_dir,
            started: Instant::now(),
        }
    }

    fn current_config(&self) -> GraphicsConfig {
        *self.config.lock().unwrap_or_else(|e| e.into_inner())
    }
}

impl RuntimeBackend {
    fn apply_tuning(&self, mode: GraphicsMode, fps: Option<u16>) -> Result<(), String> {
        let mut guard = self.config.lock().unwrap_or_else(|e| e.into_inner());
        let current = *guard;
        let fps = fps.unwrap_or(current.fps);
        if !(crate::graphics::MIN_FPS..=crate::graphics::MAX_FPS).contains(&fps) {
            return Err("fps must be between 1 and 240".into());
        }
        if current.mode == mode && current.fps == fps {
            return Ok(());
        }
        let old_default = match current.mode {
            GraphicsMode::Minimal => (
                crate::graphics::MINIMAL_TARGET_SIZE,
                crate::graphics::MINIMAL_TARGET_SIZE,
            ),
            GraphicsMode::CpuRender => (current.viewport_width, current.viewport_height),
        };
        let new_default = match mode {
            GraphicsMode::Minimal => (
                crate::graphics::MINIMAL_TARGET_SIZE,
                crate::graphics::MINIMAL_TARGET_SIZE,
            ),
            GraphicsMode::CpuRender => (current.viewport_width, current.viewport_height),
        };
        let (target_width, target_height) =
            if (current.target_width, current.target_height) != old_default {
                (current.target_width, current.target_height)
            } else {
                new_default
            };
        let mut next = current;
        next.mode = mode;
        next.fps = fps;
        next.target_width = target_width;
        next.target_height = target_height;
        next.skip_swaps = mode == GraphicsMode::Minimal;
        if !next.draw_skip_explicit {
            next.draw_skip = crate::graphics::DrawSkip::default_for(mode);
        }
        // While a startup-deferred draw-skip is pending, apply_runtime_config
        // keeps the native draw-skip off and carries any changed target into
        // the active config; once engaged it applies the requested policy.
        crate::graphics::apply_runtime_config(&next)?;
        let (effective_width, effective_height) = crate::graphics::current_target_size();
        next.target_width = effective_width;
        next.target_height = effective_height;
        *guard = next;
        Ok(())
    }
}

impl ControlBackend for RuntimeBackend {
    fn status(&self) -> ControlStatus {
        let (mut state, mut place_id) = activity();
        if state.is_empty() {
            state = "running".into();
        }
        if place_id.is_none() {
            let last = game_activity::last_place();
            if last > 0 {
                place_id = Some(last as u64);
            }
        }
        let proc = crate::perf::self_status();
        let config = self.current_config();
        ControlStatus {
            pid: std::process::id(),
            mode: config.mode,
            fps: config.fps,
            state,
            place_id,
            uptime_ms: self.started.elapsed().as_millis().min(u64::MAX as u128) as u64,
            rss_kib: proc.rss_kib,
            peak_rss_kib: proc.hwm_kib,
        }
    }

    fn mode(&self) -> GraphicsMode {
        self.current_config().mode
    }

    fn pid(&self) -> u32 {
        std::process::id()
    }

    fn launch(
        &self,
        place_id: u64,
        job_id: Option<String>,
        access_code: Option<String>,
        link_code: Option<String>,
    ) -> Result<(), String> {
        let target = crate::game_launch::LaunchTarget {
            place_id,
            job_id,
            access_code,
            link_code,
        };
        target.validate()?;
        crate::game_launch::request_join(target)?;
        note_activity("launch_requested", Some(place_id));
        Ok(())
    }

    fn leave(&self) -> Result<(), String> {
        crate::game_launch::request_leave()?;
        note_state("leave_requested");
        Ok(())
    }

    fn set_mode(&self, mode: GraphicsMode) -> Result<(), String> {
        self.apply_tuning(mode, None)
    }
    fn set_tuning(&self, mode: GraphicsMode, fps: u16) -> Result<(), String> {
        self.apply_tuning(mode, Some(fps))
    }

    fn screenshot(&self, format: ImageFormat) -> Result<ScreenshotInfo, String> {
        let mode = self.mode();
        if mode != GraphicsMode::CpuRender {
            return Err(format!(
                "Screenshot requires cpu-render mode (current mode: {}); switch with SetMode cpu-render first or start with --graphics-mode cpu-render",
                mode_label(mode)
            ));
        }
        crate::screenshot::request_capture(&self.profile_dir, SCREENSHOT_TIMEOUT, format)
    }

    fn text_box(&self) -> Option<TextBox> {
        crate::android::input::visible_text_box()
    }

    fn send_key(&self, evdev_code: i32, down: bool, modifiers: i32) -> Result<(), String> {
        crate::android::display::enqueue_key(evdev_code, down, modifiers)
    }

    #[allow(clippy::too_many_arguments)]
    fn send_mouse(
        &self,
        action: MouseAction,
        x: f32,
        y: f32,
        dx: f32,
        dy: f32,
        button: i32,
        wheel: f32,
    ) -> Result<(), String> {
        crate::android::display::enqueue_mouse(action, x, y, dx, dy, button, wheel)
    }

    fn send_text(&self, text: String, submit: bool) -> Result<(), String> {
        crate::android::display::enqueue_text(text, submit)
    }

    fn shutdown(&self) -> Result<(), String> {
        note_state("shutting_down");
        crate::android::looper::request_quit();
        Ok(())
    }
}

fn validate_launch(
    place_id: u64,
    job_id: Option<&str>,
    access_code: Option<&str>,
    link_code: Option<&str>,
) -> Result<(), String> {
    if place_id == 0 {
        return Err("placeId 0".into());
    }
    for (field, value) in [
        ("job_id", job_id),
        ("access_code", access_code),
        ("link_code", link_code),
    ] {
        if let Some(value) = value {
            validate_launch_field(field, value)?;
        }
    }
    Ok(())
}

fn dispatch(backend: &dyn ControlBackend, request: ControlRequest) -> (ControlResponse, bool) {
    let mode = backend.mode();
    let pid = backend.pid();
    let ok = || ControlResponse::Ok { mode, pid };
    let error = |message: String| (ControlResponse::Error { message }, false);
    match request {
        ControlRequest::Status => (backend.status().into_response(), false),
        ControlRequest::Launch {
            place_id,
            job_id,
            access_code,
            link_code,
        } => {
            if let Err(message) = validate_launch(
                place_id,
                job_id.as_deref(),
                access_code.as_deref(),
                link_code.as_deref(),
            ) {
                return error(message);
            }
            match backend.launch(place_id, job_id, access_code, link_code) {
                Ok(()) => (ok(), false),
                Err(message) => error(message),
            }
        }
        ControlRequest::Leave => match backend.leave() {
            Ok(()) => (ok(), false),
            Err(message) => error(message),
        },
        ControlRequest::SetMode { mode: target } => match backend.set_mode(target) {
            Ok(()) => (
                ControlResponse::Ok {
                    mode: backend.mode(),
                    pid: backend.pid(),
                },
                false,
            ),
            Err(message) => error(message),
        },
        ControlRequest::SetTuning { mode, fps } => match backend.set_tuning(mode, fps) {
            Ok(()) => (
                ControlResponse::Ok {
                    mode: backend.mode(),
                    pid: backend.pid(),
                },
                false,
            ),
            Err(message) => error(message),
        },
        ControlRequest::Screenshot => match backend.screenshot(ImageFormat::Png) {
            Ok(info) => (
                ControlResponse::Screenshot {
                    path: info.path,
                    width: info.width,
                    height: info.height,
                    bytes: info.bytes,
                },
                false,
            ),
            Err(message) => error(message),
        },
        ControlRequest::Frame => match backend.screenshot(ImageFormat::Jpeg) {
            Ok(info) => (
                ControlResponse::Frame {
                    path: info.path,
                    bytes: info.bytes,
                    text_box: backend.text_box(),
                },
                false,
            ),
            Err(message) => error(message),
        },
        ControlRequest::SendKey {
            evdev_code,
            down,
            modifiers,
        } => {
            if let Err(message) = validate_send_key(evdev_code, modifiers) {
                return error(message);
            }
            match backend.send_key(evdev_code, down, modifiers) {
                Ok(()) => (ok(), false),
                Err(message) => error(message),
            }
        }
        ControlRequest::SendMouse {
            action,
            x,
            y,
            dx,
            dy,
            button,
            wheel,
        } => {
            if let Err(message) = validate_send_mouse(action, x, y, dx, dy, button, wheel) {
                return error(message);
            }
            match backend.send_mouse(action, x, y, dx, dy, button, wheel) {
                Ok(()) => (ok(), false),
                Err(message) => error(message),
            }
        }
        ControlRequest::SendText { text, submit } => {
            if let Err(message) = validate_send_text(&text) {
                return error(message);
            }
            match backend.send_text(text, submit) {
                Ok(()) => (ok(), false),
                Err(message) => error(message),
            }
        }
        ControlRequest::Shutdown => match backend.shutdown() {
            Ok(()) => (ok(), true),
            Err(message) => error(message),
        },
    }
}

/// Send `ControlRequest::Screenshot` to a running cpu-render worker over its
/// control socket, validate the PNG it wrote, and delete it before returning.
/// Only sanitized metadata (dimensions, byte count and pixel/colour counts) is
/// ever returned to the caller.
pub fn verify_screenshot_socket(socket: &Path) -> Result<tonic_core::png::PngStats, String> {
    let mut stream = tonic_core::socket::connect(socket)?;
    let timeout = Duration::from_secs(10);
    stream
        .set_read_timeout(Some(timeout))
        .map_err(|e| format!("could not set control read timeout: {e}"))?;
    stream
        .set_write_timeout(Some(timeout))
        .map_err(|e| format!("could not set control write timeout: {e}"))?;
    write_frame(&mut stream, &ControlRequest::Screenshot)
        .map_err(|e| format!("write ControlRequest::Screenshot: {e}"))?;
    let response = read_frame::<_, ControlResponse>(&mut stream)
        .map_err(|e| format!("read ControlResponse: {e}"))?
        .ok_or_else(|| "control socket closed without a response".to_string())?;
    let (path, width, height, bytes) = match response {
        ControlResponse::Screenshot {
            path,
            width,
            height,
            bytes,
        } => (path, width, height, bytes),
        ControlResponse::Error { message } => return Err(format!("worker error: {message}")),
        other => return Err(format!("unexpected control response: {other:?}")),
    };
    let name = Path::new(&path)
        .file_name()
        .map(|n| n.to_string_lossy().into_owned())
        .unwrap_or_else(|| "<screenshot>".to_string());
    let read = std::fs::read(&path);
    let removed = std::fs::remove_file(&path);
    match removed {
        Ok(()) => {}
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
        Err(e) => return Err(format!("could not delete screenshot {name}: {e}")),
    }
    let png = read.map_err(|e| format!("could not read screenshot {name}: {e}"))?;
    if bytes == 0 || png.is_empty() {
        return Err("screenshot is empty".into());
    }
    if png.len() as u64 != bytes {
        return Err(format!(
            "reported {bytes} byte(s) but file is {} byte(s)",
            png.len()
        ));
    }
    let stats = tonic_core::png::validate_rgba_png(&png)?;
    if stats.width != width || stats.height != height {
        return Err(format!(
            "reported {width}x{height} but PNG IHDR is {}x{}",
            stats.width, stats.height
        ));
    }
    Ok(stats)
}

/// A running per-instance control socket and its background thread.
pub struct ControlServer {
    path: PathBuf,
    stop: Arc<AtomicBool>,
    active: Arc<AtomicUsize>,
    thread: Option<JoinHandle<()>>,
}

impl ControlServer {
    /// Bind `path` (owner-only `0600`, stale socket replaced) and start the
    /// background accept loop. The caller keeps this value alive for the
    /// lifetime of the runtime; dropping it removes the socket.
    pub fn start(
        path: impl Into<PathBuf>,
        backend: Arc<dyn ControlBackend>,
    ) -> Result<Self, String> {
        let path = path.into();
        let listener = tonic_core::socket::bind_owner_only(&path)?;
        if let Err(e) = listener.set_nonblocking(true) {
            let _ = std::fs::remove_file(&path);
            return Err(format!(
                "could not make control socket {} non-blocking: {e}",
                path.display()
            ));
        }
        let stop = Arc::new(AtomicBool::new(false));
        let thread_stop = Arc::clone(&stop);
        let active = Arc::new(AtomicUsize::new(0));
        let serve_active = Arc::clone(&active);
        let thread = std::thread::Builder::new()
            .name("tonic-control".into())
            .spawn(move || serve(listener, backend, thread_stop, serve_active))
            .map_err(|e| {
                let _ = std::fs::remove_file(&path);
                format!("could not start control thread: {e}")
            })?;
        Ok(Self {
            path,
            stop,
            active,
            thread: Some(thread),
        })
    }

    pub fn path(&self) -> &Path {
        &self.path
    }

    fn stop_inner(&mut self) {
        self.stop.store(true, Ordering::Release);
        if let Some(thread) = self.thread.take() {
            let _ = thread.join();
        }
        let deadline = Instant::now() + CONNECTION_DEADLINE + Duration::from_millis(100);
        while self.active.load(Ordering::Acquire) > 0 && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(10));
        }
        let _ = std::fs::remove_file(&self.path);
    }

    /// Stop the thread and unlink the socket explicitly.
    pub fn shutdown(mut self) {
        self.stop_inner();
    }
}

impl Drop for ControlServer {
    fn drop(&mut self) {
        self.stop_inner();
    }
}

struct ActiveConnection(Arc<AtomicUsize>);

impl Drop for ActiveConnection {
    fn drop(&mut self) {
        self.0.fetch_sub(1, Ordering::AcqRel);
    }
}

struct DeadlineReader<'a> {
    stream: &'a mut UnixStream,
    deadline: Instant,
}

impl Read for DeadlineReader<'_> {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        let now = Instant::now();
        if now >= self.deadline {
            return Err(io::Error::new(
                io::ErrorKind::TimedOut,
                "control connection deadline elapsed",
            ));
        }
        let remaining = self.deadline.saturating_duration_since(now);
        self.stream
            .set_read_timeout(Some(remaining.min(READ_SLICE_TIMEOUT)))?;
        self.stream.read(buf)
    }
}

fn serve(
    listener: UnixListener,
    backend: Arc<dyn ControlBackend>,
    stop: Arc<AtomicBool>,
    active: Arc<AtomicUsize>,
) {
    while !stop.load(Ordering::Acquire) {
        match listener.accept() {
            Ok((stream, _)) => {
                if active.load(Ordering::Acquire) >= MAX_CONTROL_CONNECTIONS {
                    // Drop excess connections without blocking the accept loop.
                    continue;
                }
                active.fetch_add(1, Ordering::AcqRel);
                let backend = Arc::clone(&backend);
                let stop = Arc::clone(&stop);
                let active_thread = Arc::clone(&active);
                let spawn = std::thread::Builder::new()
                    .name("tonic-control-conn".into())
                    .spawn(move || {
                        let _active = ActiveConnection(active_thread);
                        let _ = stream.set_nonblocking(false);
                        let _ = stream.set_write_timeout(Some(WRITE_TIMEOUT));
                        let deadline = Instant::now() + CONNECTION_DEADLINE;
                        handle_connection(stream, backend.as_ref(), &stop, deadline);
                    });
                if spawn.is_err() {
                    active.fetch_sub(1, Ordering::AcqRel);
                }
            }
            Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                tonic_core::socket::wait_for_connection(&listener);
            }
            Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
            Err(_) => std::thread::sleep(Duration::from_millis(20)),
        }
    }
}

fn handle_connection(
    mut stream: UnixStream,
    backend: &dyn ControlBackend,
    stop: &AtomicBool,
    deadline: Instant,
) {
    let mut deadline = deadline;
    loop {
        if Instant::now() >= deadline {
            break;
        }
        let read = {
            let mut reader = DeadlineReader {
                stream: &mut stream,
                deadline,
            };
            read_frame::<_, ControlRequest>(&mut reader)
        };
        let request = match read {
            Ok(Some(request)) => request,
            Ok(None) => break,
            Err(e) => {
                if Instant::now() < deadline {
                    let remaining = deadline.saturating_duration_since(Instant::now());
                    let _ = stream.set_write_timeout(Some(remaining.min(WRITE_TIMEOUT)));
                    let response = ControlResponse::Error {
                        message: e.to_string(),
                    };
                    let _ = write_frame(&mut stream, &response);
                }
                break;
            }
        };
        if matches!(&request, ControlRequest::Screenshot | ControlRequest::Frame) {
            let screenshot_deadline = Instant::now() + SCREENSHOT_CONNECTION_DEADLINE;
            if screenshot_deadline > deadline {
                deadline = screenshot_deadline;
            }
        }
        let (response, stop_after) = dispatch(backend, request);
        if stop_after {
            stop.store(true, Ordering::Release);
        }
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            break;
        }
        let _ = stream.set_write_timeout(Some(remaining.min(WRITE_TIMEOUT)));
        let wrote = write_frame(&mut stream, &response).is_ok();
        if stop_after || !wrote {
            break;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;
    use std::os::unix::fs::PermissionsExt;
    use tonic_core::ipc::MAX_FRAME_LEN;

    struct FakeBackend {
        calls: Mutex<Vec<String>>,
        mode: Mutex<GraphicsMode>,
    }

    impl FakeBackend {
        fn new() -> Arc<Self> {
            Arc::new(Self {
                calls: Mutex::new(Vec::new()),
                mode: Mutex::new(GraphicsMode::CpuRender),
            })
        }
        fn calls(&self) -> Vec<String> {
            self.calls.lock().unwrap().clone()
        }
        fn current_mode(&self) -> GraphicsMode {
            *self.mode.lock().unwrap()
        }
    }

    impl ControlBackend for FakeBackend {
        fn status(&self) -> ControlStatus {
            ControlStatus {
                pid: 4242,
                mode: self.current_mode(),
                fps: 12,
                state: "in_game".into(),
                place_id: Some(1818),
                uptime_ms: 1500,
                rss_kib: Some(1024),
                peak_rss_kib: Some(2048),
            }
        }
        fn mode(&self) -> GraphicsMode {
            self.current_mode()
        }
        fn pid(&self) -> u32 {
            4242
        }
        fn launch(
            &self,
            place_id: u64,
            job_id: Option<String>,
            access_code: Option<String>,
            link_code: Option<String>,
        ) -> Result<(), String> {
            let mut carried = Vec::new();
            if job_id.is_some() {
                carried.push("gameId");
            }
            if access_code.is_some() {
                carried.push("accessCode");
            }
            if link_code.is_some() {
                carried.push("linkCode");
            }
            self.calls
                .lock()
                .unwrap()
                .push(format!("launch:{place_id}:{}", carried.join(",")));
            Ok(())
        }
        fn leave(&self) -> Result<(), String> {
            self.calls.lock().unwrap().push("leave".into());
            Ok(())
        }
        fn set_mode(&self, mode: GraphicsMode) -> Result<(), String> {
            self.calls
                .lock()
                .unwrap()
                .push(format!("set_mode:{}", mode_label(mode)));
            *self.mode.lock().unwrap() = mode;
            Ok(())
        }
        fn screenshot(&self, format: ImageFormat) -> Result<ScreenshotInfo, String> {
            let mode = self.current_mode();
            if mode != GraphicsMode::CpuRender {
                return Err("Screenshot requires cpu-render mode (current mode: minimal)".into());
            }
            self.calls
                .lock()
                .unwrap()
                .push(format!("screenshot:{format:?}"));
            Ok(ScreenshotInfo {
                path: "/tmp/tonic-fake-screenshot.png".into(),
                width: 64,
                height: 64,
                bytes: 1234,
            })
        }
        fn send_key(&self, evdev_code: i32, down: bool, modifiers: i32) -> Result<(), String> {
            self.calls
                .lock()
                .unwrap()
                .push(format!("send_key:{evdev_code}:{down}:{modifiers}"));
            Ok(())
        }
        #[allow(clippy::too_many_arguments)]
        fn send_mouse(
            &self,
            action: MouseAction,
            x: f32,
            y: f32,
            dx: f32,
            dy: f32,
            button: i32,
            wheel: f32,
        ) -> Result<(), String> {
            self.calls.lock().unwrap().push(format!(
                "send_mouse:{}:{x}:{y}:{dx}:{dy}:{button}:{wheel}",
                action.label()
            ));
            Ok(())
        }
        fn send_text(&self, text: String, submit: bool) -> Result<(), String> {
            self.calls
                .lock()
                .unwrap()
                .push(format!("send_text:{}:{submit}", text.chars().count()));
            Ok(())
        }
        fn shutdown(&self) -> Result<(), String> {
            self.calls.lock().unwrap().push("shutdown".into());
            Ok(())
        }
    }

    fn scratch(tag: &str) -> PathBuf {
        let base = if Path::new("/tmp").is_dir() {
            PathBuf::from("/tmp")
        } else {
            std::env::temp_dir()
        };
        let dir = base.join(format!("tc-ctl-{}-{tag}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    fn request(path: &Path, req: &ControlRequest) -> ControlResponse {
        let mut stream = tonic_core::socket::connect(path).expect("connect control socket");
        stream
            .set_read_timeout(Some(Duration::from_secs(2)))
            .unwrap();
        stream
            .set_write_timeout(Some(Duration::from_secs(2)))
            .unwrap();
        write_frame(&mut stream, req).expect("write request");
        read_frame::<_, ControlResponse>(&mut stream)
            .expect("read response")
            .expect("response frame")
    }

    #[test]
    fn serves_status_and_commands_then_unlinks_on_shutdown() {
        let dir = scratch("commands");
        let path = dir.join("control.sock");
        let backend = FakeBackend::new();
        let server = ControlServer::start(&path, backend.clone()).unwrap();
        let mode = std::fs::metadata(&path).unwrap().permissions().mode();
        assert_eq!(mode & 0o777, 0o600);

        assert_eq!(
            request(&path, &ControlRequest::Status),
            ControlResponse::Status {
                pid: 4242,
                mode: GraphicsMode::CpuRender,
                fps: 12,
                state: "in_game".into(),
                place_id: Some(1818),
                uptime_ms: 1500,
                rss_kib: Some(1024),
                peak_rss_kib: Some(2048),
            }
        );
        assert_eq!(
            request(
                &path,
                &ControlRequest::Launch {
                    place_id: 1818,
                    job_id: None,
                    access_code: None,
                    link_code: None,
                }
            ),
            ControlResponse::Ok {
                mode: GraphicsMode::CpuRender,
                pid: 4242,
            }
        );
        assert_eq!(
            request(
                &path,
                &ControlRequest::Launch {
                    place_id: 1818,
                    job_id: Some("srv".into()),
                    access_code: Some("access-secret".into()),
                    link_code: Some("link-secret".into()),
                }
            ),
            ControlResponse::Ok {
                mode: GraphicsMode::CpuRender,
                pid: 4242,
            }
        );
        assert!(matches!(
            request(
                &path,
                &ControlRequest::Launch {
                    place_id: 1818,
                    job_id: Some(String::new()),
                    access_code: None,
                    link_code: None,
                }
            ),
            ControlResponse::Error { message } if message.contains("job_id")
        ));
        for bad_key in [
            ControlRequest::SendKey {
                evdev_code: 0,
                down: true,
                modifiers: 0,
            },
            ControlRequest::SendKey {
                evdev_code: 30,
                down: true,
                modifiers: -1,
            },
        ] {
            assert!(matches!(
                request(&path, &bad_key),
                ControlResponse::Error { message } if message.contains("evdev_code")
                    || message.contains("modifiers")
            ));
        }
        assert_eq!(
            request(
                &path,
                &ControlRequest::SendKey {
                    evdev_code: 30,
                    down: true,
                    modifiers: 1,
                }
            ),
            ControlResponse::Ok {
                mode: GraphicsMode::CpuRender,
                pid: 4242,
            }
        );
        assert_eq!(
            request(
                &path,
                &ControlRequest::SendMouse {
                    action: MouseAction::Move,
                    x: 10.0,
                    y: 20.0,
                    dx: 1.5,
                    dy: -2.5,
                    button: 0,
                    wheel: 0.0,
                }
            ),
            ControlResponse::Ok {
                mode: GraphicsMode::CpuRender,
                pid: 4242,
            }
        );
        let fake = FakeBackend::new();
        let non_finite = dispatch(
            fake.as_ref(),
            ControlRequest::SendMouse {
                action: MouseAction::Move,
                x: f32::NAN,
                y: 20.0,
                dx: 0.0,
                dy: 0.0,
                button: 0,
                wheel: 0.0,
            },
        )
        .0;
        assert!(
            matches!(&non_finite, ControlResponse::Error { message } if message.contains("finite")),
            "{non_finite:?}"
        );
        assert!(matches!(
            request(
                &path,
                &ControlRequest::SendMouse {
                    action: MouseAction::ButtonDown,
                    x: 10.0,
                    y: 20.0,
                    dx: 0.0,
                    dy: 0.0,
                    button: 32,
                    wheel: 0.0,
                }
            ),
            ControlResponse::Error { message } if message.contains("button")
        ));
        assert!(matches!(
            request(
                &path,
                &ControlRequest::SendMouse {
                    action: MouseAction::ButtonDown,
                    x: 10.0,
                    y: 20.0,
                    dx: 0.0,
                    dy: 0.0,
                    button: 0,
                    wheel: 0.0,
                }
            ),
            ControlResponse::Error { message } if message.contains("button")
        ));
        assert_eq!(
            request(
                &path,
                &ControlRequest::SendText {
                    text: "héllo".into(),
                    submit: true,
                }
            ),
            ControlResponse::Ok {
                mode: GraphicsMode::CpuRender,
                pid: 4242,
            }
        );
        let text_err = request(
            &path,
            &ControlRequest::SendText {
                text: "bad\0text".into(),
                submit: false,
            },
        );
        assert!(matches!(
            &text_err,
            ControlResponse::Error { message } if message.contains("NUL")
        ));
        if let ControlResponse::Error { message } = &text_err {
            assert!(!message.contains("bad"), "{message}");
        }
        let too_long = request(
            &path,
            &ControlRequest::SendText {
                text: "x".repeat(tonic_core::ipc::MAX_SEND_TEXT_BYTES + 1),
                submit: false,
            },
        );
        assert!(matches!(
            &too_long,
            ControlResponse::Error { message }
                if message.contains("bytes") && !message.contains("xxxx")
        ));
        assert!(matches!(
            request(&path, &ControlRequest::Leave),
            ControlResponse::Ok { .. }
        ));
        assert_eq!(
            request(
                &path,
                &ControlRequest::SetMode {
                    mode: GraphicsMode::Minimal
                }
            ),
            ControlResponse::Ok {
                mode: GraphicsMode::Minimal,
                pid: 4242,
            }
        );
        assert!(matches!(
            request(&path, &ControlRequest::Screenshot),
            ControlResponse::Error { message } if message.contains("cpu-render")
        ));
        assert_eq!(
            request(
                &path,
                &ControlRequest::SetMode {
                    mode: GraphicsMode::CpuRender
                }
            ),
            ControlResponse::Ok {
                mode: GraphicsMode::CpuRender,
                pid: 4242,
            }
        );
        assert_eq!(
            request(&path, &ControlRequest::Screenshot),
            ControlResponse::Screenshot {
                path: "/tmp/tonic-fake-screenshot.png".into(),
                width: 64,
                height: 64,
                bytes: 1234,
            }
        );
        assert!(matches!(
            request(&path, &ControlRequest::Frame),
            ControlResponse::Frame { text_box: None, .. }
        ));
        assert_eq!(
            request(&path, &ControlRequest::Shutdown),
            ControlResponse::Ok {
                mode: GraphicsMode::CpuRender,
                pid: 4242,
            }
        );
        assert_eq!(
            backend.calls(),
            vec![
                "launch:1818:",
                "launch:1818:gameId,accessCode,linkCode",
                "send_key:30:true:1",
                "send_mouse:move:10:20:1.5:-2.5:0:0",
                "send_text:5:true",
                "leave",
                "set_mode:minimal",
                "set_mode:cpu-render",
                "screenshot:Png",
                "screenshot:Jpeg",
                "shutdown"
            ]
        );
        server.shutdown();
        assert!(!path.exists(), "clean shutdown must unlink the socket");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn stale_socket_is_replaced_but_active_and_regular_paths_are_refused() {
        let dir = scratch("stale");
        let path = dir.join("control.sock");
        {
            let stale = UnixListener::bind(&path).unwrap();
            let _ = stale;
        }
        assert!(path.exists());
        let server = ControlServer::start(&path, FakeBackend::new()).unwrap();
        let err = match ControlServer::start(&path, FakeBackend::new()) {
            Ok(_) => panic!("second server on active socket must fail"),
            Err(err) => err,
        };
        assert!(err.contains("already in use"), "{err}");
        assert!(matches!(
            request(&path, &ControlRequest::Status),
            ControlResponse::Status { .. }
        ));
        drop(server);
        assert!(!path.exists());

        let regular = dir.join("regular");
        std::fs::write(&regular, b"keep").unwrap();
        let err = match ControlServer::start(&regular, FakeBackend::new()) {
            Ok(_) => panic!("server on a regular file must fail"),
            Err(err) => err,
        };
        assert!(err.contains("not a Unix socket"), "{err}");
        assert_eq!(std::fs::read(&regular).unwrap(), b"keep");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn malformed_and_oversized_frames_are_rejected_without_stopping_the_server() {
        let dir = scratch("frames");
        let path = dir.join("control.sock");
        let server = ControlServer::start(&path, FakeBackend::new()).unwrap();

        let mut malformed = tonic_core::socket::connect(&path).unwrap();
        malformed
            .set_read_timeout(Some(Duration::from_secs(2)))
            .unwrap();
        malformed.write_all(&3u32.to_be_bytes()).unwrap();
        malformed.write_all(b"bad").unwrap();
        let response = read_frame::<_, ControlResponse>(&mut malformed)
            .unwrap()
            .expect("error response");
        assert!(
            matches!(&response, ControlResponse::Error { message } if message.contains("invalid JSON")),
            "{response:?}"
        );

        let mut oversized = tonic_core::socket::connect(&path).unwrap();
        oversized
            .set_read_timeout(Some(Duration::from_secs(2)))
            .unwrap();
        oversized
            .write_all(&((MAX_FRAME_LEN as u32) + 1).to_be_bytes())
            .unwrap();
        let response = read_frame::<_, ControlResponse>(&mut oversized)
            .unwrap()
            .expect("error response");
        assert!(
            matches!(&response, ControlResponse::Error { message } if message.contains("exceeds")),
            "{response:?}"
        );

        assert!(matches!(
            request(&path, &ControlRequest::Status),
            ControlResponse::Status { .. }
        ));
        drop(server);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn a_slow_client_does_not_starve_shutdown() {
        let dir = scratch("slow-client");
        let path = dir.join("control.sock");
        let server = ControlServer::start(&path, FakeBackend::new()).unwrap();
        let mut slow = tonic_core::socket::connect(&path).unwrap();
        slow.write_all(&64u32.to_be_bytes()).unwrap();
        slow.write_all(b"{\"op\":\"sta").unwrap();
        // Keep the slow connection open while a separate client sends Shutdown.
        let started = Instant::now();
        let response = request(&path, &ControlRequest::Shutdown);
        assert!(matches!(response, ControlResponse::Ok { .. }));
        assert!(
            started.elapsed() < Duration::from_millis(400),
            "Shutdown was starved by the slow client: {:?}",
            started.elapsed()
        );
        drop(slow);
        server.shutdown();
        assert!(!path.exists());
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn socket_path_defaults_under_the_profile_unless_overridden() {
        let profile = Path::new("/tmp/tonic-profile");
        assert_eq!(
            resolve_socket_path(profile, None),
            PathBuf::from("/tmp/tonic-profile/control.sock")
        );
        assert_eq!(
            resolve_socket_path(profile, Some(Path::new("/tmp/custom.sock"))),
            PathBuf::from("/tmp/custom.sock")
        );
    }

    #[test]
    fn runtime_backend_reports_resolved_configuration_and_unarmed_errors() {
        let config = GraphicsConfig::resolve(
            GraphicsMode::Minimal,
            7,
            (1280, 720),
            None,
            None,
            None,
            Some(crate::graphics::DrawSkip::Off),
            None,
            None,
        )
        .unwrap();
        let backend = RuntimeBackend::new(&config);
        let status = backend.status();
        assert_eq!(status.pid, std::process::id());
        assert_eq!(status.mode, GraphicsMode::Minimal);
        assert_eq!(status.fps, 7);
        assert!(!status.state.is_empty());
        // These hooks are process-global and only armed under real boot; the
        // control path must surface a clear error rather than crash.
        assert!(backend.launch(1818, None, None, None).is_err());
        let err = backend
            .launch(1818, Some(String::new()), None, None)
            .unwrap_err();
        assert!(err.contains("job_id"), "{err}");
        let err = backend
            .launch(1818, None, Some("bad\ncode".into()), None)
            .unwrap_err();
        assert!(err.contains("access_code"), "{err}");
        assert!(!err.contains("bad"), "{err}");
        // Input methods queue for the pump thread and never call JNI here.
        let _queue_lock = crate::android::display::QUEUE_TEST_LOCK
            .lock()
            .unwrap_or_else(|e| e.into_inner());
        let _ = crate::android::display::drain_ipc_input(0);
        assert!(backend.send_key(30, true, 0).is_ok());
        assert!(backend
            .send_mouse(MouseAction::Move, 1.0, 2.0, 3.0, 4.0, 0, 0.0)
            .is_ok());
        assert!(backend.send_text("hi".into(), false).is_ok());
        assert_eq!(crate::android::display::pending_input_len(), 3);
        assert_eq!(crate::android::display::drain_ipc_input(0), 3);
        assert_eq!(crate::android::display::pending_input_len(), 0);
        assert!(backend.leave().is_err());
        let err = backend.screenshot(ImageFormat::Png).unwrap_err();
        assert!(err.contains("cpu-render"), "{err}");
        assert_eq!(backend.mode(), GraphicsMode::Minimal);
    }

    #[test]
    fn set_mode_stores_native_clamped_target_dimensions() {
        let _lock = crate::NATIVE_GRAPHICS_TEST_LOCK
            .lock()
            .unwrap_or_else(|e| e.into_inner());
        let dir = scratch("clamped-target");
        let config = GraphicsConfig::for_mode(GraphicsMode::Minimal);
        // An explicitly small surface cannot grow to the size cpu-render asks for.
        let mut small = config;
        (small.target_width, small.target_height) = (48, 48);
        let graphics = crate::graphics::HeadlessGraphics::start_with_config(&small)
            .expect("minimal offscreen context must start");
        assert_eq!(crate::graphics::current_target_size(), (48, 48));
        let backend = RuntimeBackend::with_profile_dir(&config, dir.clone());
        backend.set_mode(GraphicsMode::CpuRender).unwrap();
        assert_eq!(backend.mode(), GraphicsMode::CpuRender);
        assert_eq!(crate::graphics::current_target_size(), (48, 48));
        let stored = backend.current_config();
        assert_eq!(
            (stored.target_width, stored.target_height),
            crate::graphics::current_target_size()
        );
        assert_eq!((stored.target_width, stored.target_height), (48, 48));
        assert_eq!(stored.draw_skip, crate::graphics::DrawSkip::Off);
        assert!(!stored.draw_skip_explicit);

        backend.set_mode(GraphicsMode::Minimal).unwrap();
        assert_eq!(backend.mode(), GraphicsMode::Minimal);
        let stored = backend.current_config();
        assert_eq!(stored.draw_skip, crate::graphics::DrawSkip::All);
        assert!(!stored.draw_skip_explicit);

        let mut explicit_config = GraphicsConfig::for_mode(GraphicsMode::Minimal);
        explicit_config.draw_skip = crate::graphics::DrawSkip::EveryN(3);
        explicit_config.draw_skip_explicit = true;
        let explicit = RuntimeBackend::with_profile_dir(&explicit_config, dir.clone());
        explicit.set_mode(GraphicsMode::CpuRender).unwrap();
        let stored = explicit.current_config();
        assert_eq!(stored.mode, GraphicsMode::CpuRender);
        assert_eq!(stored.draw_skip, crate::graphics::DrawSkip::EveryN(3));
        assert!(stored.draw_skip_explicit);
        explicit.set_mode(GraphicsMode::Minimal).unwrap();
        let stored = explicit.current_config();
        assert_eq!(stored.mode, GraphicsMode::Minimal);
        assert_eq!(stored.draw_skip, crate::graphics::DrawSkip::EveryN(3));
        assert!(stored.draw_skip_explicit);

        drop(graphics);
        let _ = std::fs::remove_dir_all(&dir);
    }
}
