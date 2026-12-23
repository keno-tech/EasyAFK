//! Offline test worker for the supervisor's integration tests.
//!
//! It is not part of the Tonic runtime: it claims the same `<profile>/.lock`
//! with `flock`, serves the same `tonic_core::ipc` control protocol on
//! `control.sock`, and records the proxy environment it received without
//! writing raw credentials into its report. This lets the offline Linux CI
//! exercise concurrent isolation, lock collisions, IPC commands, restart
//! policies, and log redaction without an APK or `libroblox.so`.

use nix::fcntl::{Flock, FlockArg};
use serde::Serialize;
use std::collections::BTreeMap;
use std::fs::OpenOptions;
use std::io::{self, Read, Write};
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt, PermissionsExt};
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU16, AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::JoinHandle;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use tonic_core::ipc::{
    read_frame, validate_launch_field, validate_send_key, validate_send_mouse, validate_send_text,
    write_frame, ControlRequest, ControlResponse, GraphicsMode,
};
use tonic_core::{jpeg, png};

const PROXY_ENV_VARS: [&str; 7] = [
    "TONIC_PROXY",
    "ALL_PROXY",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "all_proxy",
    "http_proxy",
    "https_proxy",
];

const MAX_STUB_CONNECTIONS: usize = 8;
const CONNECTION_DEADLINE: Duration = Duration::from_secs(1);
const READ_SLICE_TIMEOUT: Duration = Duration::from_millis(200);
const WRITE_TIMEOUT: Duration = Duration::from_millis(500);

#[derive(Debug)]
struct Args {
    profile: String,
    device_profile: Option<String>,
    control_socket: Option<PathBuf>,
    report: Option<PathBuf>,
    exit_after_ms: Option<u64>,
    exit_code: i32,
    stop_delay_ms: u64,
    mode: GraphicsMode,
    fps: u16,
    no_control: bool,
}

impl Default for Args {
    fn default() -> Self {
        Self {
            profile: "default".into(),
            device_profile: None,
            control_socket: None,
            report: None,
            exit_after_ms: None,
            exit_code: 0,
            stop_delay_ms: 0,
            mode: GraphicsMode::Minimal,
            fps: 5,
            no_control: false,
        }
    }
}

fn parse_args(args: &[String]) -> Result<Args, String> {
    let mut parsed = Args::default();
    let mut i = 0;
    while i < args.len() {
        let take = |i: &mut usize, flag: &str| -> Result<String, String> {
            *i += 1;
            args.get(*i)
                .cloned()
                .ok_or_else(|| format!("{flag} needs a value"))
        };
        match args[i].as_str() {
            "--profile" => {
                parsed.profile = take(&mut i, "--profile")?;
                i += 1;
            }
            "--device-profile" => {
                let id = take(&mut i, "--device-profile")?;
                if tonic_core::device_profile::get(&id).is_none() {
                    return Err(format!(
                        "unknown --device-profile {id:?}; known: {}",
                        tonic_core::device_profile::id_list()
                    ));
                }
                parsed.device_profile = Some(id);
                i += 1;
            }
            "--control-socket" => {
                parsed.control_socket = Some(PathBuf::from(take(&mut i, "--control-socket")?));
                i += 1;
            }
            "--report" => {
                parsed.report = Some(PathBuf::from(take(&mut i, "--report")?));
                i += 1;
            }
            "--exit-after-ms" => {
                let raw = take(&mut i, "--exit-after-ms")?;
                parsed.exit_after_ms = Some(
                    raw.parse()
                        .map_err(|_| "--exit-after-ms wants a whole number".to_string())?,
                );
                i += 1;
            }
            "--exit-code" => {
                let raw = take(&mut i, "--exit-code")?;
                parsed.exit_code = raw
                    .parse()
                    .map_err(|_| "--exit-code wants a whole number".to_string())?;
                i += 1;
            }
            "--stop-delay-ms" => {
                let raw = take(&mut i, "--stop-delay-ms")?;
                parsed.stop_delay_ms = raw
                    .parse()
                    .map_err(|_| "--stop-delay-ms wants a whole number".to_string())?;
                i += 1;
            }
            "--mode" => {
                let raw = take(&mut i, "--mode")?;
                parsed.mode = match raw.as_str() {
                    "minimal" => GraphicsMode::Minimal,
                    "cpu-render" => GraphicsMode::CpuRender,
                    _ => return Err(format!("unknown --mode {raw:?}")),
                };
                i += 1;
            }
            "--fps" => {
                let raw = take(&mut i, "--fps")?;
                parsed.fps = raw
                    .parse()
                    .map_err(|_| "--fps wants a whole number".to_string())?;
                i += 1;
            }
            "--cookie-env" => {
                let var = take(&mut i, "--cookie-env")?;
                if var.is_empty() {
                    return Err("--cookie-env needs a non-empty variable name".into());
                }
                i += 1;
            }
            arg if arg.starts_with("--cookie-env=") => {
                if arg == "--cookie-env=" {
                    return Err("--cookie-env needs a non-empty variable name".into());
                }
                i += 1;
            }
            "--no-control" => {
                parsed.no_control = true;
                i += 1;
            }
            other => return Err(format!("unknown stub worker argument: {other}")),
        }
    }
    Ok(parsed)
}

struct Shared {
    stop: AtomicBool,
    started: Instant,
    mode: Mutex<GraphicsMode>,
    fps: AtomicU16,
    profile_dir: PathBuf,
    place_id: Mutex<Option<u64>>,
    state: Mutex<String>,
}

impl Shared {
    fn mode(&self) -> GraphicsMode {
        *self.mode.lock().unwrap_or_else(|e| e.into_inner())
    }

    fn status(&self) -> ControlStatusFields {
        ControlStatusFields {
            pid: std::process::id(),
            mode: self.mode(),
            fps: self.fps.load(Ordering::Relaxed),
            state: self.state.lock().unwrap_or_else(|e| e.into_inner()).clone(),
            place_id: *self.place_id.lock().unwrap_or_else(|e| e.into_inner()),
            uptime_ms: self.started.elapsed().as_millis().min(u64::MAX as u128) as u64,
            rss_kib: current_rss_kib(),
            peak_rss_kib: current_hwm_kib(),
        }
    }
}

struct ControlStatusFields {
    pid: u32,
    mode: GraphicsMode,
    fps: u16,
    state: String,
    place_id: Option<u64>,
    uptime_ms: u64,
    rss_kib: Option<u64>,
    peak_rss_kib: Option<u64>,
}

impl ControlStatusFields {
    fn into_response(self) -> ControlResponse {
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

struct ServerGuard {
    path: PathBuf,
    shared: Arc<Shared>,
    active: Arc<AtomicUsize>,
    thread: Option<JoinHandle<()>>,
}

impl ServerGuard {
    fn start(path: PathBuf, shared: Arc<Shared>) -> Result<Self, String> {
        let listener = tonic_core::socket::bind_owner_only(&path)?;
        listener
            .set_nonblocking(true)
            .map_err(|e| format!("set nonblocking: {e}"))?;
        let thread_shared = Arc::clone(&shared);
        let active = Arc::new(AtomicUsize::new(0));
        let serve_active = Arc::clone(&active);
        let thread = std::thread::Builder::new()
            .name("stub-control".into())
            .spawn(move || serve(listener, thread_shared, serve_active))
            .map_err(|e| format!("start control thread: {e}"))?;
        Ok(Self {
            path,
            shared,
            active,
            thread: Some(thread),
        })
    }
}

impl Drop for ServerGuard {
    fn drop(&mut self) {
        self.shared.stop.store(true, Ordering::Release);
        if let Some(thread) = self.thread.take() {
            let _ = thread.join();
        }
        let deadline = Instant::now() + CONNECTION_DEADLINE + Duration::from_millis(100);
        while self.active.load(Ordering::Acquire) > 0 && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(10));
        }
        let _ = std::fs::remove_file(&self.path);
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

fn serve(listener: UnixListener, shared: Arc<Shared>, active: Arc<AtomicUsize>) {
    while !shared.stop.load(Ordering::Acquire) {
        match listener.accept() {
            Ok((stream, _)) => {
                if active.load(Ordering::Acquire) >= MAX_STUB_CONNECTIONS {
                    continue;
                }
                active.fetch_add(1, Ordering::AcqRel);
                let shared_thread = Arc::clone(&shared);
                let active_thread = Arc::clone(&active);
                let spawn = std::thread::Builder::new()
                    .name("stub-control-conn".into())
                    .spawn(move || {
                        let _active = ActiveConnection(active_thread);
                        let _ = stream.set_nonblocking(false);
                        let _ = stream.set_write_timeout(Some(WRITE_TIMEOUT));
                        let deadline = Instant::now() + CONNECTION_DEADLINE;
                        handle_connection(stream, &shared_thread, deadline);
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

fn handle_connection(mut stream: UnixStream, shared: &Shared, deadline: Instant) {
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
                    let _ = write_frame(
                        &mut stream,
                        &ControlResponse::Error {
                            message: e.to_string(),
                        },
                    );
                }
                break;
            }
        };
        let pid = std::process::id();
        let mode = shared.mode();
        let (response, stop_after) = match request {
            ControlRequest::Status => (shared.status().into_response(), false),
            ControlRequest::Launch {
                place_id,
                job_id,
                access_code,
                link_code,
            } => {
                let validation = validate_stub_launch(
                    place_id,
                    job_id.as_deref(),
                    access_code.as_deref(),
                    link_code.as_deref(),
                );
                if let Err(message) = validation {
                    (ControlResponse::Error { message }, false)
                } else {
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
                    let report = LaunchReport {
                        place_id,
                        job_id: job_id.as_deref().map(field_report),
                        access_code: access_code.as_deref().map(field_report),
                        link_code: link_code.as_deref().map(field_report),
                    };
                    if let Err(e) = write_launch_report(&shared.profile_dir, &report) {
                        println!("[stub] launch report failed: {e}");
                    }
                    println!(
                        "[stub] launch place={place_id} carried=[{}]",
                        carried.join(",")
                    );
                    let _ = std::io::stdout().flush();
                    *shared.place_id.lock().unwrap_or_else(|e| e.into_inner()) = Some(place_id);
                    *shared.state.lock().unwrap_or_else(|e| e.into_inner()) = "in_game".into();
                    (ControlResponse::Ok { mode, pid }, false)
                }
            }
            ControlRequest::Leave => {
                *shared.place_id.lock().unwrap_or_else(|e| e.into_inner()) = None;
                *shared.state.lock().unwrap_or_else(|e| e.into_inner()) = "idle".into();
                (ControlResponse::Ok { mode, pid }, false)
            }
            ControlRequest::SetMode { mode: target } => {
                *shared.mode.lock().unwrap_or_else(|e| e.into_inner()) = target;
                (ControlResponse::Ok { mode: target, pid }, false)
            }
            ControlRequest::SetTuning { mode: target, fps } => {
                if !(1..=240).contains(&fps) {
                    (
                        ControlResponse::Error {
                            message: "invalid fps".into(),
                        },
                        false,
                    )
                } else {
                    *shared.mode.lock().unwrap_or_else(|e| e.into_inner()) = target;
                    shared.fps.store(fps, Ordering::Relaxed);
                    (ControlResponse::Ok { mode: target, pid }, false)
                }
            }
            ControlRequest::Screenshot | ControlRequest::Frame => {
                if shared.mode() != GraphicsMode::CpuRender {
                    (
                        ControlResponse::Error {
                            message: "Screenshot requires cpu-render mode (current mode: minimal); switch with SetMode cpu-render first".into(),
                        },
                        false,
                    )
                } else {
                    match save_stub_screenshot(
                        &shared.profile_dir,
                        matches!(request, ControlRequest::Frame),
                    ) {
                        Ok((path, _, _, bytes)) if matches!(request, ControlRequest::Frame) => (
                            ControlResponse::Frame {
                                path,
                                bytes,
                                text_box: None,
                            },
                            false,
                        ),
                        Ok((path, width, height, bytes)) => (
                            ControlResponse::Screenshot {
                                path,
                                width,
                                height,
                                bytes,
                            },
                            false,
                        ),
                        Err(message) => (ControlResponse::Error { message }, false),
                    }
                }
            }
            ControlRequest::SendKey {
                evdev_code,
                down,
                modifiers,
            } => match validate_send_key(evdev_code, modifiers) {
                Ok(()) => {
                    println!(
                        "[stub] input key evdev={evdev_code} down={down} modifiers={modifiers}"
                    );
                    let _ = std::io::stdout().flush();
                    (ControlResponse::Ok { mode, pid }, false)
                }
                Err(message) => (ControlResponse::Error { message }, false),
            },
            ControlRequest::SendMouse {
                action,
                x,
                y,
                dx,
                dy,
                button,
                wheel,
            } => match validate_send_mouse(action, x, y, dx, dy, button, wheel) {
                Ok(()) => {
                    println!(
                        "[stub] input mouse action={} x={x} y={y} dx={dx} dy={dy} button={button} wheel={wheel}",
                        action.label()
                    );
                    let _ = std::io::stdout().flush();
                    (ControlResponse::Ok { mode, pid }, false)
                }
                Err(message) => (ControlResponse::Error { message }, false),
            },
            ControlRequest::SendText { text, submit } => match validate_send_text(&text) {
                Ok(()) => {
                    // Never print the text: only its size and commit flag.
                    println!(
                        "[stub] input text bytes={} chars={} submit={submit}",
                        text.len(),
                        text.chars().count()
                    );
                    let _ = std::io::stdout().flush();
                    (ControlResponse::Ok { mode, pid }, false)
                }
                Err(message) => (ControlResponse::Error { message }, false),
            },
            ControlRequest::Shutdown => {
                *shared.state.lock().unwrap_or_else(|e| e.into_inner()) = "stopped".into();
                (ControlResponse::Ok { mode, pid }, true)
            }
        };
        if stop_after {
            shared.stop.store(true, Ordering::Release);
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

fn validate_stub_launch(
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

#[derive(Serialize)]
struct FieldReport {
    bytes: usize,
    fnv1a: u64,
}

#[derive(Serialize)]
struct LaunchReport {
    place_id: u64,
    job_id: Option<FieldReport>,
    access_code: Option<FieldReport>,
    link_code: Option<FieldReport>,
}

fn field_report(text: &str) -> FieldReport {
    let mut hash: u64 = 0xcbf2_9ce4_8422_2325;
    for byte in text.as_bytes() {
        hash ^= u64::from(*byte);
        hash = hash.wrapping_mul(0x0000_0100_0000_01b3);
    }
    FieldReport {
        bytes: text.len(),
        fnv1a: hash,
    }
}

fn write_launch_report(profile_dir: &Path, report: &LaunchReport) -> Result<(), String> {
    let path = profile_dir.join("stub-launch-report.json");
    let text = serde_json::to_string_pretty(report).map_err(|e| e.to_string())?;
    let mut file = OpenOptions::new()
        .create(true)
        .truncate(true)
        .write(true)
        .mode(0o600)
        .open(&path)
        .map_err(|e| format!("write {}: {e}", path.display()))?;
    file.write_all(format!("{text}\n").as_bytes())
        .map_err(|e| format!("write {}: {e}", path.display()))?;
    let _ = std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600));
    Ok(())
}

#[derive(Serialize)]
struct ProxyVarReport {
    set: bool,
    host: Option<String>,
    has_credentials: bool,
}

#[derive(Serialize)]
struct EnvReport {
    has_cookie: bool,
    has_unrelated_secret: bool,
    profile: String,
    device_profile: Option<String>,
    profile_root: Option<String>,
    profile_dir: String,
    files_dir: Option<String>,
    flags_path: Option<String>,
    control_socket: Option<String>,
    proxy_vars: BTreeMap<String, ProxyVarReport>,
}

fn proxy_host(proxy: &str) -> String {
    let rest = proxy
        .split_once("://")
        .map(|(_, rest)| rest)
        .unwrap_or(proxy);
    let authority = rest.split(['/', '?', '#']).next().unwrap_or(rest);
    let host = authority
        .rsplit_once('@')
        .map(|(_, h)| h)
        .unwrap_or(authority);
    host.split(':').next().unwrap_or(host).to_string()
}

fn proxy_report(proxy: &str) -> ProxyVarReport {
    let rest = proxy
        .split_once("://")
        .map(|(_, rest)| rest)
        .unwrap_or(proxy);
    let authority = rest.split(['/', '?', '#']).next().unwrap_or(rest);
    ProxyVarReport {
        set: true,
        host: Some(proxy_host(proxy)),
        has_credentials: authority.contains('@'),
    }
}

static STUB_SCREENSHOT_SEQ: AtomicU64 = AtomicU64::new(0);

fn save_stub_screenshot(profile_dir: &Path, live: bool) -> Result<(String, u32, u32, u64), String> {
    let dir = profile_dir.join("screenshots");
    match std::fs::symlink_metadata(&dir) {
        Ok(meta) => {
            if meta.file_type().is_symlink() || !meta.file_type().is_dir() {
                return Err(format!(
                    "screenshot path {} exists and is not a directory",
                    dir.display()
                ));
            }
        }
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
            let mut builder = std::fs::DirBuilder::new();
            builder.recursive(true).mode(0o700);
            builder
                .create(&dir)
                .map_err(|e| format!("create {}: {e}", dir.display()))?;
        }
        Err(e) => return Err(format!("inspect {}: {e}", dir.display())),
    }
    std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(0o700))
        .map_err(|e| format!("restrict {}: {e}", dir.display()))?;

    const WIDTH: usize = 8;
    const HEIGHT: usize = 6;
    let mut rgba = Vec::with_capacity(WIDTH * HEIGHT * 4);
    for y in 0..HEIGHT {
        for x in 0..WIDTH {
            rgba.extend_from_slice(&[(x * 32) as u8, (y * 40) as u8, 0x80, 0xff]);
        }
    }
    let (encoded, extension) = if live {
        let image = jpeg::encode_bottom_up_rgba_jpeg(WIDTH, HEIGHT, &rgba, jpeg::LIVE_QUALITY)?;
        (image, "jpg")
    } else {
        (png::encode_rgba_png(WIDTH, HEIGHT, &rgba)?, "png")
    };
    let millis = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0);
    for _ in 0..100 {
        let seq = STUB_SCREENSHOT_SEQ.fetch_add(1, Ordering::Relaxed);
        let path = dir.join(format!("screenshot-{millis}-{seq:04}.{extension}"));
        match OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&path)
        {
            Ok(mut file) => {
                file.write_all(&encoded)
                    .map_err(|e| format!("write {}: {e}", path.display()))?;
                file.sync_all()
                    .map_err(|e| format!("sync {}: {e}", path.display()))?;
                std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600))
                    .map_err(|e| format!("restrict {}: {e}", path.display()))?;
                return Ok((
                    path.display().to_string(),
                    WIDTH as u32,
                    HEIGHT as u32,
                    encoded.len() as u64,
                ));
            }
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(e) => return Err(format!("create {}: {e}", path.display())),
        }
    }
    Err("could not allocate a unique screenshot filename".into())
}

fn write_report(path: &Path, report: &EnvReport) -> Result<(), String> {
    if let Some(parent) = path.parent() {
        if !parent.as_os_str().is_empty() {
            std::fs::create_dir_all(parent).map_err(|e| format!("create report parent: {e}"))?;
        }
    }
    let text = serde_json::to_string_pretty(report).map_err(|e| e.to_string())?;
    let mut file = OpenOptions::new()
        .create(true)
        .truncate(true)
        .write(true)
        .mode(0o600)
        .open(path)
        .map_err(|e| format!("write report {}: {e}", path.display()))?;
    file.write_all(format!("{text}\n").as_bytes())
        .map_err(|e| format!("write report {}: {e}", path.display()))?;
    let _ = std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o600));
    Ok(())
}

fn field_u64(text: &str, key: &str) -> Option<u64> {
    for line in text.lines() {
        let mut parts = line.split_whitespace();
        if parts.next() == Some(key) {
            return parts.next()?.parse().ok();
        }
    }
    None
}

fn proc_status() -> Option<String> {
    std::fs::read_to_string("/proc/self/status").ok()
}

fn current_rss_kib() -> Option<u64> {
    proc_status().and_then(|text| field_u64(&text, "VmRSS:"))
}

fn current_hwm_kib() -> Option<u64> {
    proc_status().and_then(|text| field_u64(&text, "VmHWM:"))
}

fn ensure_owner_dir(dir: &Path) -> Result<(), String> {
    std::fs::create_dir_all(dir).map_err(|e| format!("create {}: {e}", dir.display()))?;
    std::fs::set_permissions(dir, std::fs::Permissions::from_mode(0o700))
        .map_err(|e| format!("restrict {}: {e}", dir.display()))
}

fn run() -> Result<i32, String> {
    let args = parse_args(&std::env::args().skip(1).collect::<Vec<_>>())?;
    if !tonic_core::profile::is_valid_name(&args.profile) {
        return Err(format!("invalid profile name {:?}", args.profile));
    }
    let profile_root = std::env::var_os("TONIC_PROFILE_ROOT")
        .map(PathBuf::from)
        .unwrap_or_else(|| std::env::current_dir().unwrap_or_else(|_| PathBuf::from(".")));
    let profile_dir = profile_root.join(&args.profile);
    ensure_owner_dir(&profile_dir)?;
    let lock_path = profile_dir.join(".lock");
    let lock_file = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .mode(0o600)
        .open(&lock_path)
        .map_err(|e| format!("open {}: {e}", lock_path.display()))?;
    let _ = std::fs::set_permissions(&lock_path, std::fs::Permissions::from_mode(0o600));
    let _lock = match Flock::lock(lock_file, FlockArg::LockExclusiveNonblock) {
        Ok(lock) => lock,
        Err((_, errno)) => {
            eprintln!(
                "[stub] profile {} is already in use ({errno})",
                profile_dir.display()
            );
            return Ok(1);
        }
    };

    let control_socket = args
        .control_socket
        .clone()
        .unwrap_or_else(|| profile_dir.join("control.sock"));
    let files_dir = std::env::var_os("TONIC_FILES_DIR").map(PathBuf::from);
    if let Some(dir) = &files_dir {
        ensure_owner_dir(dir)?;
    }
    let report_path = args
        .report
        .clone()
        .or_else(|| files_dir.as_ref().map(|dir| dir.join("stub-env.json")));
    if let Some(path) = &report_path {
        let mut proxy_vars = BTreeMap::new();
        for key in PROXY_ENV_VARS {
            let entry = match std::env::var(key) {
                Ok(value) if !value.is_empty() => proxy_report(&value),
                _ => ProxyVarReport {
                    set: false,
                    host: None,
                    has_credentials: false,
                },
            };
            proxy_vars.insert(key.to_string(), entry);
        }
        let report = EnvReport {
            has_cookie: std::env::var_os("ROBLOX_COOKIE").is_some(),
            has_unrelated_secret: std::env::var_os("WG_CONF").is_some()
                || std::env::var_os("TEST_PARENT_SECRET").is_some(),
            profile: args.profile.clone(),
            device_profile: args.device_profile.clone(),
            profile_root: std::env::var("TONIC_PROFILE_ROOT").ok(),
            profile_dir: profile_dir.display().to_string(),
            files_dir: std::env::var("TONIC_FILES_DIR").ok(),
            flags_path: std::env::var("TONIC_FLAGS").ok(),
            control_socket: Some(control_socket.display().to_string()),
            proxy_vars,
        };
        write_report(path, &report)?;
    }

    if let Ok(proxy) = std::env::var("TONIC_PROXY") {
        if !proxy.is_empty() {
            // Deliberately include the full URL in child output: the
            // supervisor must redact credentials when capturing it.
            println!(
                "[stub] profile={} proxy_host={} proxy_url={proxy}",
                args.profile,
                proxy_host(&proxy)
            );
        }
    }
    let _ = std::io::stdout().flush();

    let shared = Arc::new(Shared {
        stop: AtomicBool::new(false),
        started: Instant::now(),
        mode: Mutex::new(args.mode),
        fps: AtomicU16::new(args.fps),
        profile_dir: profile_dir.clone(),
        place_id: Mutex::new(None),
        state: Mutex::new("idle".into()),
    });
    let handler_shared = Arc::clone(&shared);
    ctrlc::set_handler(move || {
        handler_shared.stop.store(true, Ordering::Release);
    })
    .map_err(|e| format!("install signal handler: {e}"))?;

    let server = if args.no_control {
        None
    } else {
        Some(ServerGuard::start(control_socket, Arc::clone(&shared))?)
    };

    let started = Instant::now();
    loop {
        if shared.stop.load(Ordering::Acquire) {
            if args.stop_delay_ms > 0 {
                std::thread::sleep(Duration::from_millis(args.stop_delay_ms));
            }
            break;
        }
        if let Some(ms) = args.exit_after_ms {
            if started.elapsed() >= Duration::from_millis(ms) {
                drop(server);
                return Ok(args.exit_code);
            }
        }
        std::thread::sleep(Duration::from_millis(5));
    }
    drop(server);
    Ok(0)
}

fn main() {
    match run() {
        Ok(code) => {
            if code != 0 {
                std::process::exit(code);
            }
        }
        Err(e) => {
            eprintln!("[stub] {e}");
            std::process::exit(2);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn cookie_env_rejects_empty_values() {
        let empty_separate = ["--cookie-env".to_string(), String::new()];
        let err = parse_args(&empty_separate).unwrap_err();
        assert!(err.contains("non-empty variable name"), "{err}");
        let empty_equals = ["--cookie-env=".to_string()];
        let err = parse_args(&empty_equals).unwrap_err();
        assert!(err.contains("non-empty variable name"), "{err}");
        let good_separate = ["--cookie-env".to_string(), "ROBLOX_COOKIE".to_string()];
        assert!(parse_args(&good_separate).is_ok());
        let good_equals = ["--cookie-env=ROBLOX_COOKIE".to_string()];
        assert!(parse_args(&good_equals).is_ok());
    }
}
