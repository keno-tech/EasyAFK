//! Multi-instance process supervisor.
//!
//! Owns the worker lifecycle: per-instance isolated directories, environment
//! isolation (profile root, files dir, flags path, proxy variables), process
//! groups, redacted per-instance logs, restart policy/backoff timers, and the
//! admin Unix socket used by the CLI.
//!
//! **Egress honesty:** setting `TONIC_PROXY` (and the `ALL_PROXY`/`HTTP_PROXY`/
//! `HTTPS_PROXY` variants) only proxies rustls/`ureq` HTTP fetches performed
//! by the Rust runtime (APK fetch, client settings, identity lookup). It does
//! not proxy `libroblox.so`'s C++ TCP or RakNet UDP game traffic; that requires
//! OS routing such as `--netns <name>` (`ip netns exec`), a WireGuard tunnel,
//! or an external transparent proxy. Neither environment variables nor
//! `ip netns exec` are fake credentials or a guarantee of isolation by
//! themselves; the operator owns the network namespace/VPN.

use crate::config::{
    admin_socket_path, ensure_owner_dir, write_private_file, InstanceConfig, InstancePaths,
    Manifest, WorkerSpec,
};
use crate::protocol::{send_control_timeout, AdminRequest, AdminResponse, InstanceSummary};
use crate::redact::Redactor;
use crate::restart::{decide, Decision, ExitKind, StopReason};
use nix::sys::signal::{kill, killpg, Signal};
use nix::unistd::Pid;
use std::collections::BTreeSet;
use std::fs::{File, OpenOptions};
use std::io::{BufRead, BufReader, Read, Write};
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
use std::os::unix::net::{UnixListener, UnixStream};
use std::os::unix::process::{CommandExt, ExitStatusExt};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};
use tonic_core::ipc::{read_frame, write_frame, ControlRequest, ControlResponse};

/// Proxy environment variables passed identically to each worker when
/// configured, and removed from each worker when no proxy is configured so a
/// parent environment or another instance cannot leak through.
pub const PROXY_ENV_VARS: [&str; 7] = [
    "TONIC_PROXY",
    "ALL_PROXY",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "all_proxy",
    "http_proxy",
    "https_proxy",
];

const STATUS_IPC_TIMEOUT: Duration = Duration::from_millis(750);
const ADMIN_IPC_TIMEOUT: Duration = Duration::from_secs(2);
const SHUTDOWN_IPC_TIMEOUT: Duration = Duration::from_millis(500);

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum InstanceState {
    Running,
    Backoff,
    Stopped,
    Failed,
}

impl InstanceState {
    pub fn label(self) -> &'static str {
        match self {
            Self::Running => "running",
            Self::Backoff => "backoff",
            Self::Stopped => "stopped",
            Self::Failed => "failed",
        }
    }
}

struct RunningChild {
    child: Child,
    pid: Arc<Mutex<Option<u32>>>,
}

#[derive(Clone)]
struct StopTarget {
    name: String,
    socket: PathBuf,
    pid: Arc<Mutex<Option<u32>>>,
    log: Arc<Mutex<File>>,
    redactor: Redactor,
}

enum PendingAction {
    Restart(Option<UnixStream>),
    Remove(UnixStream),
}

struct Instance {
    config: InstanceConfig,
    paths: InstancePaths,
    log: Arc<Mutex<File>>,
    desired_running: bool,
    state: InstanceState,
    child: Option<RunningChild>,
    pending_action: Option<PendingAction>,
    restarts: u32,
    next_start: Option<Instant>,
    last_exit_code: Option<i32>,
    last_exit_signal: Option<i32>,
    shutdown_deadline: Option<Instant>,
    kill_sent: bool,
}

#[derive(Debug, Clone)]
pub struct SupervisorOptions {
    /// CLI `--netns <name>` override; applies to every instance.
    pub netns_override: Option<String>,
    /// Grace period between clean stop request and SIGKILL.
    pub stop_timeout: Duration,
}

impl Default for SupervisorOptions {
    fn default() -> Self {
        Self {
            netns_override: None,
            stop_timeout: Duration::from_secs(5),
        }
    }
}

pub struct Supervisor {
    root: PathBuf,
    admin_socket: PathBuf,
    worker: WorkerSpec,
    redactor: Redactor,
    instances: Vec<Instance>,
    log_threads: Vec<JoinHandle<()>>,
    helper_threads: Vec<JoinHandle<()>>,
    options: SupervisorOptions,
    stopping: bool,
    shutdown_initiated: bool,
}

impl Supervisor {
    /// Prepare isolated directories and `flags.json` for every instance.
    /// Validation happens before any directory is created.
    pub fn new(
        manifest: &Manifest,
        root: &Path,
        options: SupervisorOptions,
    ) -> Result<Self, String> {
        crate::config::validate_manifest(manifest)?;
        if let Some(netns) = &options.netns_override {
            crate::config::validate_netns(netns)?;
        }
        if !root.exists() {
            ensure_owner_dir(root)?;
        } else if !root.is_dir() {
            return Err(format!("root {} is not a directory", root.display()));
        }
        let redactor = Redactor::from_environment(manifest);
        let mut instances = Vec::with_capacity(manifest.instances.len());
        for config in &manifest.instances {
            let paths = InstancePaths::resolve(root, &config.name)?;
            paths.prepare(&config.flags)?;
            let log = open_log(&paths.log_path)?;
            instances.push(Instance {
                config: config.clone(),
                paths,
                log,
                desired_running: true,
                state: InstanceState::Stopped,
                child: None,
                pending_action: None,
                restarts: 0,
                next_start: None,
                last_exit_code: None,
                last_exit_signal: None,
                shutdown_deadline: None,
                kill_sent: false,
            });
        }
        Ok(Self {
            root: root.to_path_buf(),
            admin_socket: admin_socket_path(root),
            worker: manifest.worker.clone(),
            redactor,
            instances,
            log_threads: Vec::new(),
            helper_threads: Vec::new(),
            options,
            stopping: false,
            shutdown_initiated: false,
        })
    }

    pub fn admin_socket(&self) -> &Path {
        &self.admin_socket
    }

    /// Run until `stop_signal` is set or an admin `stop_all` arrives, then
    /// shut every worker down cleanly and reap it before returning.
    pub fn run(mut self, stop_signal: Arc<AtomicBool>) -> Result<(), String> {
        let listener = tonic_core::socket::bind_owner_only(&self.admin_socket)?;
        let guard = AdminSocketGuard {
            path: self.admin_socket.clone(),
        };
        if let Err(e) = listener.set_nonblocking(true) {
            return Err(format!(
                "could not make supervisor socket non-blocking: {e}"
            ));
        }
        println!(
            "[supervisor] root={} instances={} admin-socket={}",
            self.root.display(),
            self.instances.len(),
            self.admin_socket.display()
        );
        for idx in 0..self.instances.len() {
            self.spawn_instance(idx);
        }
        loop {
            self.accept_admin(&listener);
            if stop_signal.load(Ordering::SeqCst) && !self.stopping {
                self.begin_stopping();
            }
            self.poll_children();
            self.process_pending_actions();
            self.prune_finished_threads();
            if self.stopping && !self.shutdown_initiated {
                self.shutdown_initiated = true;
                self.initiate_all_stops();
            }
            if !self.stopping {
                self.start_due();
            }
            self.enforce_stop_deadlines();
            if self.stopping
                && self
                    .instances
                    .iter()
                    .all(|inst| inst.child.is_none() && inst.pending_action.is_none())
            {
                break;
            }
            std::thread::sleep(Duration::from_millis(10));
        }
        drop(listener);
        drop(guard);
        for handle in self.log_threads.drain(..) {
            let _ = handle.join();
        }
        for handle in self.helper_threads.drain(..) {
            let _ = handle.join();
        }
        println!("[supervisor] all workers stopped");
        Ok(())
    }

    fn prune_finished_threads(&mut self) {
        prune_finished(&mut self.log_threads);
        prune_finished(&mut self.helper_threads);
    }

    fn begin_stopping(&mut self) {
        if self.stopping {
            return;
        }
        self.stopping = true;
        self.shutdown_initiated = false;
    }

    fn accept_admin(&mut self, listener: &UnixListener) {
        loop {
            match listener.accept() {
                Ok((stream, _)) => {
                    let _ = stream.set_nonblocking(false);
                    let _ = stream.set_read_timeout(Some(Duration::from_secs(2)));
                    let _ = stream.set_write_timeout(Some(Duration::from_secs(2)));
                    self.handle_admin_connection(stream);
                }
                Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => break,
                Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
                Err(_) => break,
            }
        }
    }

    fn handle_admin_connection(&mut self, mut stream: UnixStream) {
        let request = match read_frame::<_, AdminRequest>(&mut stream) {
            Ok(Some(request)) => request,
            Ok(None) => return,
            Err(e) => {
                let response = AdminResponse::Error {
                    message: e.to_string(),
                };
                let _ = write_frame(&mut stream, &response);
                return;
            }
        };
        match request {
            AdminRequest::List => {
                let response = AdminResponse::List {
                    instances: (0..self.instances.len())
                        .map(|idx| self.summary(idx))
                        .collect(),
                };
                let _ = write_frame(&mut stream, &response);
            }
            AdminRequest::Status { name } => {
                let Some(idx) = self.find_instance(&name) else {
                    let _ = write_frame(&mut stream, &unknown_instance(&name));
                    return;
                };
                let instance = self.summary(idx);
                if self.instances[idx].child.is_none() {
                    let response = AdminResponse::Status {
                        instance,
                        worker: None,
                    };
                    let _ = write_frame(&mut stream, &response);
                    return;
                }
                let socket = self.instances[idx].paths.control_socket.clone();
                self.spawn_ipc_reply(stream, move || {
                    let worker =
                        send_control_timeout(&socket, &ControlRequest::Status, STATUS_IPC_TIMEOUT)
                            .ok();
                    AdminResponse::Status { instance, worker }
                });
            }
            AdminRequest::Launch {
                name,
                place_id,
                job_id,
                access_code,
                link_code,
            } => {
                let request = ControlRequest::Launch {
                    place_id,
                    job_id,
                    access_code,
                    link_code,
                };
                self.forward_to_worker(stream, name, request);
            }
            AdminRequest::Leave { name } => {
                self.forward_to_worker(stream, name, ControlRequest::Leave);
            }
            AdminRequest::SetMode { name, mode } => {
                self.forward_to_worker(stream, name, ControlRequest::SetMode { mode });
            }
            AdminRequest::Screenshot { name } => {
                self.forward_to_worker(stream, name, ControlRequest::Screenshot);
            }
            AdminRequest::SendKey {
                name,
                evdev_code,
                down,
                modifiers,
            } => {
                self.forward_to_worker(
                    stream,
                    name,
                    ControlRequest::SendKey {
                        evdev_code,
                        down,
                        modifiers,
                    },
                );
            }
            AdminRequest::SendMouse {
                name,
                action,
                x,
                y,
                dx,
                dy,
                button,
                wheel,
            } => {
                self.forward_to_worker(
                    stream,
                    name,
                    ControlRequest::SendMouse {
                        action,
                        x,
                        y,
                        dx,
                        dy,
                        button,
                        wheel,
                    },
                );
            }
            AdminRequest::SendText { name, text, submit } => {
                self.forward_to_worker(stream, name, ControlRequest::SendText { text, submit });
            }
            AdminRequest::Start { name } => {
                let response = if self.stopping {
                    stopping_response()
                } else {
                    self.handle_start(&name)
                };
                let _ = write_frame(&mut stream, &response);
            }
            AdminRequest::Restart { name } => {
                if self.stopping {
                    let _ = write_frame(&mut stream, &stopping_response());
                } else {
                    self.handle_restart(&name, stream);
                }
            }
            AdminRequest::Add { config } => {
                let response = if self.stopping {
                    stopping_response()
                } else {
                    self.handle_add(*config)
                };
                let _ = write_frame(&mut stream, &response);
            }
            AdminRequest::Remove { name } => {
                if self.stopping {
                    let _ = write_frame(&mut stream, &stopping_response());
                } else {
                    self.handle_remove(&name, stream);
                }
            }
            AdminRequest::Shutdown { name } => {
                let Some(idx) = self.find_instance(&name) else {
                    let _ = write_frame(&mut stream, &unknown_instance(&name));
                    return;
                };
                match self.instances[idx].pending_action.take() {
                    Some(PendingAction::Restart(Some(mut pending_stream))) => {
                        let response = AdminResponse::Error {
                            message: format!("restart of instance {name:?} cancelled by shutdown"),
                        };
                        let _ = write_frame(&mut pending_stream, &response);
                    }
                    Some(PendingAction::Restart(None)) | None => {}
                    other => {
                        self.instances[idx].pending_action = other;
                    }
                }
                let target = self.prepare_instance_stop(idx);
                let message = format!("shutdown requested for {name}");
                if let Some(target) = target {
                    self.spawn_ipc_reply(stream, move || {
                        let worker = finish_instance_stop(&target, SHUTDOWN_IPC_TIMEOUT);
                        AdminResponse::Ok { message, worker }
                    });
                } else {
                    let response = AdminResponse::Ok {
                        message,
                        worker: None,
                    };
                    let _ = write_frame(&mut stream, &response);
                }
            }
            AdminRequest::StopAll => {
                self.begin_stopping();
                let response = AdminResponse::Ok {
                    message: "supervisor stopping all instances".into(),
                    worker: None,
                };
                let _ = write_frame(&mut stream, &response);
            }
        }
    }

    fn forward_to_worker(&mut self, mut stream: UnixStream, name: String, request: ControlRequest) {
        let Some(idx) = self.find_instance(&name) else {
            let _ = write_frame(&mut stream, &unknown_instance(&name));
            return;
        };
        if self.instances[idx].child.is_none() || !self.instances[idx].desired_running {
            let response = AdminResponse::Error {
                message: format!("instance {name:?} is not running"),
            };
            let _ = write_frame(&mut stream, &response);
            return;
        }
        let socket = self.instances[idx].paths.control_socket.clone();
        self.spawn_ipc_reply(stream, move || {
            match send_control_timeout(&socket, &request, ADMIN_IPC_TIMEOUT) {
                Ok(response) => AdminResponse::Worker { response },
                Err(e) => AdminResponse::Error { message: e },
            }
        });
    }

    fn handle_start(&mut self, name: &str) -> AdminResponse {
        let Some(idx) = self.find_instance(name) else {
            return unknown_instance(name);
        };
        if self.instances[idx].pending_action.is_some() {
            return AdminResponse::Error {
                message: format!("instance {name:?} has a pending stop/restart"),
            };
        }
        if self.instances[idx].child.is_some()
            || matches!(
                self.instances[idx].state,
                InstanceState::Running | InstanceState::Backoff
            )
        {
            return AdminResponse::Error {
                message: format!("instance {name:?} is already running"),
            };
        }
        {
            let inst = &mut self.instances[idx];
            inst.desired_running = true;
            inst.restarts = 0;
            inst.next_start = None;
            inst.shutdown_deadline = None;
            inst.kill_sent = false;
            inst.last_exit_code = None;
            inst.last_exit_signal = None;
            inst.state = InstanceState::Stopped;
        }
        self.spawn_instance(idx);
        if self.instances[idx].child.is_some() {
            AdminResponse::Ok {
                message: format!("started instance {name:?}"),
                worker: None,
            }
        } else {
            AdminResponse::Error {
                message: format!("instance {name:?} failed to start"),
            }
        }
    }

    fn handle_restart(&mut self, name: &str, mut stream: UnixStream) {
        let Some(idx) = self.find_instance(name) else {
            let _ = write_frame(&mut stream, &unknown_instance(name));
            return;
        };
        if self.instances[idx].pending_action.is_some() {
            let response = AdminResponse::Error {
                message: format!("instance {name:?} has a pending stop/restart"),
            };
            let _ = write_frame(&mut stream, &response);
            return;
        }
        if self.instances[idx].child.is_none() {
            let response = self.finish_restart(name, true);
            let _ = write_frame(&mut stream, &response);
            return;
        }
        if let Some(target) = self.prepare_instance_stop(idx) {
            self.spawn_stop_task(target);
        }
        self.instances[idx].pending_action = Some(PendingAction::Restart(Some(stream)));
    }

    fn finish_restart(&mut self, name: &str, explicit: bool) -> AdminResponse {
        if self.stopping {
            return stopping_response();
        }
        let Some(idx) = self.find_instance(name) else {
            return unknown_instance(name);
        };
        {
            let inst = &mut self.instances[idx];
            inst.desired_running = true;
            if explicit {
                inst.restarts = 0;
            }
            inst.next_start = None;
            inst.shutdown_deadline = None;
            inst.kill_sent = false;
            inst.last_exit_code = None;
            inst.last_exit_signal = None;
            inst.state = InstanceState::Stopped;
        }
        self.spawn_instance(idx);
        if self.instances[idx].child.is_some() {
            AdminResponse::Ok {
                message: format!("restarted instance {name:?}"),
                worker: None,
            }
        } else {
            AdminResponse::Error {
                message: format!("instance {name:?} failed to restart"),
            }
        }
    }

    fn handle_add(&mut self, config: InstanceConfig) -> AdminResponse {
        let name = config.name.clone();
        if self.find_instance(&name).is_some() {
            return AdminResponse::Error {
                message: format!("duplicate instance name {name:?}"),
            };
        }
        let manifest = Manifest {
            root: None,
            worker: self.worker.clone(),
            instances: vec![config.clone()],
        };
        if let Err(message) = crate::config::validate_manifest(&manifest) {
            return AdminResponse::Error { message };
        }
        let paths = match InstancePaths::resolve(&self.root, &name) {
            Ok(paths) => paths,
            Err(message) => return AdminResponse::Error { message },
        };
        let existed = paths.dir.exists();
        if let Err(message) = paths.prepare(&config.flags) {
            return AdminResponse::Error { message };
        }
        let log = match open_log(&paths.log_path) {
            Ok(log) => log,
            Err(message) => return AdminResponse::Error { message },
        };
        let mut all_configs: Vec<InstanceConfig> = self
            .instances
            .iter()
            .map(|inst| inst.config.clone())
            .collect();
        all_configs.push(config.clone());
        self.redactor = Redactor::from_environment(&Manifest {
            root: None,
            worker: self.worker.clone(),
            instances: all_configs,
        });
        let idx = self.instances.len();
        self.instances.push(Instance {
            config,
            paths,
            log,
            desired_running: true,
            state: InstanceState::Stopped,
            child: None,
            pending_action: None,
            restarts: 0,
            next_start: None,
            last_exit_code: None,
            last_exit_signal: None,
            shutdown_deadline: None,
            kill_sent: false,
        });
        self.spawn_instance(idx);
        if self.instances[idx].child.is_some() {
            AdminResponse::Ok {
                message: format!("added instance {name:?}"),
                worker: None,
            }
        } else {
            let removed = self.instances.remove(idx);
            if !existed {
                let _ = std::fs::remove_dir_all(&removed.paths.dir);
            }
            self.refresh_redactor();
            AdminResponse::Error {
                message: format!("instance {name:?} was added but failed to start"),
            }
        }
    }

    fn handle_remove(&mut self, name: &str, mut stream: UnixStream) {
        let Some(idx) = self.find_instance(name) else {
            let _ = write_frame(&mut stream, &unknown_instance(name));
            return;
        };
        if self.instances[idx].pending_action.is_some() {
            let response = AdminResponse::Error {
                message: format!("instance {name:?} has a pending stop/restart"),
            };
            let _ = write_frame(&mut stream, &response);
            return;
        }
        if self.instances[idx].child.is_none() {
            let response = self.finish_remove(name);
            let _ = write_frame(&mut stream, &response);
            return;
        }
        if let Some(target) = self.prepare_instance_stop(idx) {
            self.spawn_stop_task(target);
        }
        self.instances[idx].pending_action = Some(PendingAction::Remove(stream));
    }

    fn finish_remove(&mut self, name: &str) -> AdminResponse {
        let Some(idx) = self.find_instance(name) else {
            return unknown_instance(name);
        };
        let removed = self.instances.remove(idx);
        cleanup_transient_runtime_files(&removed.paths);
        self.refresh_redactor();
        AdminResponse::Ok {
            message: format!("removed instance {name:?}"),
            worker: None,
        }
    }

    fn process_pending_actions(&mut self) {
        let names: Vec<String> = self
            .instances
            .iter()
            .filter(|inst| inst.pending_action.is_some())
            .map(|inst| inst.config.name.clone())
            .collect();
        for name in names {
            let Some(idx) = self.find_instance(&name) else {
                continue;
            };
            if self.instances[idx].child.is_some() {
                continue;
            }
            let Some(action) = self.instances[idx].pending_action.take() else {
                continue;
            };
            match action {
                PendingAction::Restart(reply) => {
                    let explicit = reply.is_some();
                    let response = self.finish_restart(&name, explicit);
                    if let Some(mut stream) = reply {
                        let _ = write_frame(&mut stream, &response);
                    }
                }
                PendingAction::Remove(mut stream) => {
                    let response = self.finish_remove(&name);
                    let _ = write_frame(&mut stream, &response);
                }
            }
        }
    }

    fn refresh_redactor(&mut self) {
        let instances: Vec<InstanceConfig> = self
            .instances
            .iter()
            .map(|inst| inst.config.clone())
            .collect();
        self.redactor = Redactor::from_environment(&Manifest {
            root: None,
            worker: self.worker.clone(),
            instances,
        });
    }

    fn spawn_ipc_reply<F>(&mut self, mut stream: UnixStream, task: F)
    where
        F: FnOnce() -> AdminResponse + Send + 'static,
    {
        let thread_stream = match stream.try_clone() {
            Ok(clone) => clone,
            Err(e) => {
                let response = AdminResponse::Error {
                    message: format!("could not dispatch admin IPC request: {e}"),
                };
                let _ = write_frame(&mut stream, &response);
                return;
            }
        };
        let handle = std::thread::Builder::new()
            .name("tonic-admin-ipc".into())
            .spawn(move || {
                let response = task();
                let mut writer = thread_stream;
                let _ = write_frame(&mut writer, &response);
            });
        match handle {
            Ok(handle) => self.helper_threads.push(handle),
            Err(e) => {
                let response = AdminResponse::Error {
                    message: format!("could not dispatch admin IPC request: {e}"),
                };
                let _ = write_frame(&mut stream, &response);
            }
        }
    }

    fn find_instance(&self, name: &str) -> Option<usize> {
        self.instances
            .iter()
            .position(|instance| instance.config.name == name)
    }

    fn summary(&self, idx: usize) -> InstanceSummary {
        let inst = &self.instances[idx];
        InstanceSummary {
            name: inst.config.name.clone(),
            state: inst.state.label().to_string(),
            pid: inst.child.as_ref().and_then(|child| {
                *child
                    .pid
                    .lock()
                    .unwrap_or_else(|poisoned| poisoned.into_inner())
            }),
            restarts: inst.restarts,
            restart_policy: inst.config.restart,
            max_retries: inst.config.max_retries,
            desired_running: inst.desired_running,
            proxy_configured: inst.config.proxy.is_some(),
            device_profile: effective_device_profile(&inst.config, &inst.paths.dir),
            netns: self
                .options
                .netns_override
                .clone()
                .or_else(|| inst.config.netns.clone()),
            last_exit_code: inst.last_exit_code,
            last_exit_signal: inst.last_exit_signal,
        }
    }

    fn write_state(&self, idx: usize) {
        let summary = self.summary(idx);
        if let Ok(text) = serde_json::to_string_pretty(&summary) {
            let text = format!("{text}\n");
            if let Err(e) =
                write_private_file(&self.instances[idx].paths.state_path, text.as_bytes())
            {
                append_log(
                    &self.instances[idx].log,
                    &self.redactor,
                    &format!(
                        "[supervisor] instance={} state write failed: {e}",
                        self.instances[idx].config.name
                    ),
                );
            }
        }
    }

    fn spawn_instance(&mut self, idx: usize) {
        let root = self.root.clone();
        let worker = self.worker.clone();
        let config = self.instances[idx].config.clone();
        let paths = self.instances[idx].paths.clone();
        let log = Arc::clone(&self.instances[idx].log);
        let redactor = self.redactor.clone();
        let attempt = self.instances[idx].restarts + 1;
        let netns = self
            .options
            .netns_override
            .clone()
            .or_else(|| config.netns.clone());
        let mut command = build_worker_command(&worker, &config, &paths, &root, netns.as_deref());
        match command.spawn() {
            Ok(mut child) => {
                let pid = child.id();
                let stdout = child.stdout.take();
                let stderr = child.stderr.take();
                let mut handles = Vec::new();
                if let Some(stdout) = stdout {
                    if let Ok(handle) = spawn_log_reader(
                        "stdout",
                        config.name.clone(),
                        stdout,
                        Arc::clone(&log),
                        redactor.clone(),
                    ) {
                        handles.push(handle);
                    }
                }
                if let Some(stderr) = stderr {
                    if let Ok(handle) = spawn_log_reader(
                        "stderr",
                        config.name.clone(),
                        stderr,
                        Arc::clone(&log),
                        redactor.clone(),
                    ) {
                        handles.push(handle);
                    }
                }
                {
                    let inst = &mut self.instances[idx];
                    inst.child = Some(RunningChild {
                        child,
                        pid: Arc::new(Mutex::new(Some(pid))),
                    });
                    inst.state = InstanceState::Running;
                    inst.next_start = None;
                    inst.shutdown_deadline = None;
                    inst.kill_sent = false;
                }
                self.log_threads.extend(handles);
                append_log(
                    &log,
                    &redactor,
                    &format!(
                        "[supervisor] instance={} pid={pid} started run={attempt}",
                        config.name
                    ),
                );
                self.write_state(idx);
            }
            Err(e) => {
                let message = format!("instance={} spawn failed: {e}", config.name);
                append_log(&log, &redactor, &format!("[supervisor] {message}"));
                self.on_spawn_failure(idx);
            }
        }
    }

    fn poll_children(&mut self) {
        let mut exited = Vec::new();
        let mut wait_errors = Vec::new();
        for (idx, inst) in self.instances.iter_mut().enumerate() {
            let mut reaped = None;
            if let Some(running) = inst.child.as_mut() {
                let pid_slot = Arc::clone(&running.pid);
                let mut pid_guard = pid_slot
                    .lock()
                    .unwrap_or_else(|poisoned| poisoned.into_inner());
                match running.child.try_wait() {
                    Ok(Some(status)) => {
                        let pid = pid_guard.take().unwrap_or_default();
                        reaped = Some((pid, status.code(), status.signal()));
                    }
                    Ok(None) => {}
                    Err(e) => wait_errors.push((idx, e.to_string())),
                }
            }
            if let Some((pid, code, signal)) = reaped {
                inst.child = None;
                inst.shutdown_deadline = None;
                inst.kill_sent = false;
                inst.last_exit_code = code;
                inst.last_exit_signal = signal;
                exited.push((idx, pid, code, signal));
            }
        }
        for (idx, message) in wait_errors {
            let log = Arc::clone(&self.instances[idx].log);
            let redactor = self.redactor.clone();
            append_log(
                &log,
                &redactor,
                &format!(
                    "[supervisor] instance={} wait error: {message}",
                    self.instances[idx].config.name
                ),
            );
        }
        for (idx, pid, code, signal) in exited {
            self.on_child_exit(idx, pid, code, signal);
        }
    }

    fn on_child_exit(&mut self, idx: usize, pid: u32, code: Option<i32>, signal: Option<i32>) {
        let name = self.instances[idx].config.name.clone();
        let log = Arc::clone(&self.instances[idx].log);
        let redactor = self.redactor.clone();
        let kind = ExitKind::from_status(code, signal);
        let code_text = code.map_or_else(|| "none".into(), |c| c.to_string());
        let signal_text = signal.map_or_else(|| "none".into(), |s| s.to_string());
        append_log(
            &log,
            &redactor,
            &format!(
                "[supervisor] instance={name} pid={pid} exited code={code_text} signal={signal_text}"
            ),
        );

        let stop_requested = self.stopping || !self.instances[idx].desired_running;
        let inst = &self.instances[idx];
        let decision = decide(
            inst.config.restart,
            kind,
            stop_requested,
            inst.config.max_retries,
            inst.restarts,
            inst.config.backoff_ms,
            inst.config.max_backoff_ms,
        );
        self.apply_decision(idx, kind, decision);
    }

    fn on_spawn_failure(&mut self, idx: usize) {
        let stop_requested = self.stopping || !self.instances[idx].desired_running;
        let inst = &self.instances[idx];
        let decision = decide(
            inst.config.restart,
            ExitKind::Failure,
            stop_requested,
            inst.config.max_retries,
            inst.restarts,
            inst.config.backoff_ms,
            inst.config.max_backoff_ms,
        );
        self.apply_decision(idx, ExitKind::Failure, decision);
    }

    fn apply_decision(&mut self, idx: usize, kind: ExitKind, decision: Decision) {
        let name = self.instances[idx].config.name.clone();
        let log = Arc::clone(&self.instances[idx].log);
        let redactor = self.redactor.clone();
        match decision {
            Decision::Stop { reason } => {
                let state = match reason {
                    StopReason::StopRequested => InstanceState::Stopped,
                    StopReason::MaxRetries => InstanceState::Failed,
                    StopReason::Policy => {
                        if kind == ExitKind::Success {
                            InstanceState::Stopped
                        } else {
                            InstanceState::Failed
                        }
                    }
                };
                {
                    let inst = &mut self.instances[idx];
                    inst.state = state;
                    inst.next_start = None;
                    inst.shutdown_deadline = None;
                    inst.kill_sent = false;
                }
                let reason_text = match reason {
                    StopReason::StopRequested => "stop requested",
                    StopReason::Policy => "restart policy",
                    StopReason::MaxRetries => "max retries reached",
                };
                append_log(
                    &log,
                    &redactor,
                    &format!(
                        "[supervisor] instance={name} state={} ({reason_text})",
                        state.label()
                    ),
                );
                self.write_state(idx);
            }
            Decision::Restart { attempt, delay } => {
                {
                    let inst = &mut self.instances[idx];
                    inst.restarts = attempt;
                    inst.state = InstanceState::Backoff;
                    inst.next_start = Some(Instant::now() + delay);
                    inst.shutdown_deadline = None;
                    inst.kill_sent = false;
                }
                append_log(
                    &log,
                    &redactor,
                    &format!(
                        "[supervisor] instance={name} restart attempt={attempt} delay_ms={}",
                        delay.as_millis()
                    ),
                );
                self.write_state(idx);
            }
        }
    }

    fn start_due(&mut self) {
        let now = Instant::now();
        let due: Vec<usize> = self
            .instances
            .iter()
            .enumerate()
            .filter(|(_, inst)| {
                inst.desired_running
                    && inst.child.is_none()
                    && inst.state == InstanceState::Backoff
                    && inst.next_start.is_some_and(|at| at <= now)
            })
            .map(|(idx, _)| idx)
            .collect();
        for idx in due {
            self.spawn_instance(idx);
        }
    }

    fn initiate_all_stops(&mut self) {
        let count = self.instances.len();
        let mut targets = Vec::new();
        for idx in 0..count {
            if let Some(target) = self.prepare_instance_stop(idx) {
                targets.push(target);
            }
        }
        for target in targets {
            self.spawn_stop_task(target);
        }
    }

    fn spawn_stop_task(&mut self, target: StopTarget) {
        let fallback = target.clone();
        let handle = std::thread::Builder::new()
            .name("tonic-stop-ipc".into())
            .spawn(move || {
                let _ = finish_instance_stop(&target, SHUTDOWN_IPC_TIMEOUT);
            });
        match handle {
            Ok(handle) => self.helper_threads.push(handle),
            Err(e) => {
                if signal_shared_pid(&fallback.pid, Signal::SIGTERM) {
                    append_log(
                        &fallback.log,
                        &fallback.redactor,
                        &format!(
                            "[supervisor] instance={} could not start stop thread ({e}); sent SIGTERM",
                            fallback.name
                        ),
                    );
                } else {
                    append_log(
                        &fallback.log,
                        &fallback.redactor,
                        &format!(
                            "[supervisor] instance={} could not start stop thread ({e}); worker already exited; skipping SIGTERM",
                            fallback.name
                        ),
                    );
                }
            }
        }
    }

    /// Mark one worker as stopping and arm its deadline without blocking on
    /// the worker's control socket. The returned target is handed to a
    /// short-lived thread that performs the bounded IPC Shutdown attempt and
    /// SIGTERM fallback.
    fn prepare_instance_stop(&mut self, idx: usize) -> Option<StopTarget> {
        let name = self.instances[idx].config.name.clone();
        let pid_slot = self.instances[idx]
            .child
            .as_ref()
            .map(|child| Arc::clone(&child.pid));
        let already_deadline = self.instances[idx].shutdown_deadline.is_some();
        let socket = self.instances[idx].paths.control_socket.clone();
        let log = Arc::clone(&self.instances[idx].log);
        let redactor = self.redactor.clone();
        {
            let inst = &mut self.instances[idx];
            inst.desired_running = false;
            inst.next_start = None;
            if pid_slot.is_none() {
                inst.state = InstanceState::Stopped;
                inst.shutdown_deadline = None;
                inst.kill_sent = false;
            }
        }
        let Some(pid) = pid_slot else {
            append_log(
                &log,
                &redactor,
                &format!("[supervisor] instance={name} stopped (no process)"),
            );
            self.write_state(idx);
            return None;
        };
        if already_deadline {
            return None;
        }
        self.instances[idx].shutdown_deadline = Some(Instant::now() + self.options.stop_timeout);
        Some(StopTarget {
            name,
            socket,
            pid,
            log,
            redactor,
        })
    }

    fn enforce_stop_deadlines(&mut self) {
        let now = Instant::now();
        let mut kill_now = Vec::new();
        for (idx, inst) in self.instances.iter_mut().enumerate() {
            let Some(deadline) = inst.shutdown_deadline else {
                continue;
            };
            if inst.child.is_none() {
                inst.shutdown_deadline = None;
                inst.kill_sent = false;
                continue;
            }
            if now >= deadline && !inst.kill_sent {
                inst.kill_sent = true;
                if let Some(child) = &inst.child {
                    kill_now.push((idx, Arc::clone(&child.pid)));
                }
            }
        }
        for (idx, pid_slot) in kill_now {
            if signal_shared_pid(&pid_slot, Signal::SIGKILL) {
                let log = Arc::clone(&self.instances[idx].log);
                let redactor = self.redactor.clone();
                append_log(
                    &log,
                    &redactor,
                    &format!(
                        "[supervisor] instance={} stop timeout elapsed; sent SIGKILL",
                        self.instances[idx].config.name
                    ),
                );
            }
        }
    }
}

fn prune_finished(threads: &mut Vec<JoinHandle<()>>) {
    let mut idx = 0;
    while idx < threads.len() {
        if threads[idx].is_finished() {
            let handle = threads.swap_remove(idx);
            let _ = handle.join();
        } else {
            idx += 1;
        }
    }
}

struct AdminSocketGuard {
    path: PathBuf,
}

impl Drop for AdminSocketGuard {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.path);
    }
}

fn open_log(path: &Path) -> Result<Arc<Mutex<File>>, String> {
    let file = OpenOptions::new()
        .create(true)
        .append(true)
        .mode(0o600)
        .open(path)
        .map_err(|e| format!("could not open worker log {}: {e}", path.display()))?;
    std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o600))
        .map_err(|e| format!("could not restrict worker log {}: {e}", path.display()))?;
    Ok(Arc::new(Mutex::new(file)))
}

fn write_log_line(log: &Arc<Mutex<File>>, line: &str) {
    let mut file = log.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
    let _ = writeln!(file, "{line}");
    let _ = file.flush();
}

fn append_log(log: &Arc<Mutex<File>>, redactor: &Redactor, line: &str) {
    write_log_line(log, &redactor.redact(line));
}

fn signal_shared_pid(pid: &Arc<Mutex<Option<u32>>>, signal: Signal) -> bool {
    let guard = pid.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
    let current = *guard;
    if let Some(pid) = current {
        signal_group(pid, signal);
        true
    } else {
        false
    }
}

fn finish_instance_stop(target: &StopTarget, ipc_timeout: Duration) -> Option<ControlResponse> {
    match send_control_timeout(&target.socket, &ControlRequest::Shutdown, ipc_timeout) {
        Ok(response @ ControlResponse::Ok { .. }) => {
            append_log(
                &target.log,
                &target.redactor,
                &format!(
                    "[supervisor] instance={} shutdown requested via control socket",
                    target.name
                ),
            );
            Some(response)
        }
        Ok(response) => {
            if signal_shared_pid(&target.pid, Signal::SIGTERM) {
                append_log(
                    &target.log,
                    &target.redactor,
                    &format!(
                        "[supervisor] instance={} worker rejected shutdown; sent SIGTERM",
                        target.name
                    ),
                );
            } else {
                append_log(
                    &target.log,
                    &target.redactor,
                    &format!(
                        "[supervisor] instance={} worker rejected shutdown; worker already exited; skipping SIGTERM",
                        target.name
                    ),
                );
            }
            Some(response)
        }
        Err(e) => {
            if signal_shared_pid(&target.pid, Signal::SIGTERM) {
                append_log(
                    &target.log,
                    &target.redactor,
                    &format!(
                        "[supervisor] instance={} control socket unavailable ({e}); sent SIGTERM",
                        target.name
                    ),
                );
            } else {
                append_log(
                    &target.log,
                    &target.redactor,
                    &format!(
                        "[supervisor] instance={} control socket unavailable ({e}); worker already exited; skipping SIGTERM",
                        target.name
                    ),
                );
            }
            None
        }
    }
}

fn spawn_log_reader<R: Read + Send + 'static>(
    tag: &'static str,
    name: String,
    reader: R,
    log: Arc<Mutex<File>>,
    redactor: Redactor,
) -> Result<JoinHandle<()>, String> {
    std::thread::Builder::new()
        .name(format!("tonic-{name}-{tag}"))
        .spawn(move || {
            let mut reader = BufReader::new(reader);
            let mut buf = Vec::new();
            loop {
                buf.clear();
                // Drain an oversized record without ever logging partial secrets.
                const LIMIT: u64 = 64 * 1024;
                match reader.by_ref().take(LIMIT + 1).read_until(b'\n', &mut buf) {
                    Ok(0) => break,
                    Ok(n) if n as u64 > LIMIT => {
                        if !buf.ends_with(b"\n") {
                            loop {
                                buf.clear();
                                match reader.by_ref().take(LIMIT).read_until(b'\n', &mut buf) {
                                    Err(_) | Ok(0) => return,
                                    Ok(_) if buf.ends_with(b"\n") => break,
                                    _ => {}
                                }
                            }
                        }
                        write_log_line(&log, "[oversized worker record omitted]");
                    }
                    Ok(_) => {
                        while buf.last().is_some_and(|b| *b == b'\r' || *b == b'\n') {
                            buf.pop();
                        }
                        let redacted = redactor.redact_bytes_lossy(&buf);
                        write_log_line(&log, &format!("[{name}:{tag}] {redacted}"));
                    }
                    Err(_) => break,
                }
            }
        })
        .map_err(|e| format!("could not start {tag} log reader: {e}"))
}

fn collect_cookie_env_from_args(args: &[String], out: &mut BTreeSet<String>) {
    let mut iter = args.iter();
    while let Some(arg) = iter.next() {
        if arg == "--cookie-env" {
            if let Some(var) = iter.next() {
                if !var.is_empty() && !var.contains('=') {
                    out.insert(var.clone());
                }
            }
        } else if let Some(var) = arg.strip_prefix("--cookie-env=") {
            if !var.is_empty() && !var.contains('=') {
                out.insert(var.to_string());
            }
        }
    }
}

fn instance_cookie_env_vars(worker: &WorkerSpec, instance: &InstanceConfig) -> BTreeSet<String> {
    let mut vars = BTreeSet::new();
    collect_cookie_env_from_args(&worker.args, &mut vars);
    collect_cookie_env_from_args(&instance.args, &mut vars);
    if let Some(var) = instance.cookie_env.as_deref().filter(|var| !var.is_empty()) {
        vars.insert(var.to_string());
    }
    vars
}

fn build_worker_command(
    worker: &WorkerSpec,
    instance: &InstanceConfig,
    paths: &InstancePaths,
    root: &Path,
    netns: Option<&str>,
) -> Command {
    // **INFERRED:** offline tests verify the argv prefix shape
    // (`ip netns exec <name> <program> ...`); creating/using a real network
    // namespace requires operator privileges and is not exercised in CI.
    let mut command = if let Some(netns) = netns {
        let mut command = Command::new("ip");
        command
            .arg("netns")
            .arg("exec")
            .arg(netns)
            .arg(&worker.program);
        command
    } else {
        Command::new(&worker.program)
    };
    command.args(&worker.args).args(&instance.args);
    command.arg("--profile").arg(&instance.name);
    command.arg("--control-socket").arg(&paths.control_socket);
    if let Some(var) = &instance.cookie_env {
        command.arg("--cookie-env").arg(var);
    }
    if let Some(id) = &instance.device_profile {
        command.arg("--device-profile").arg(id);
    }
    // Never copy the supervisor's ambient credentials or dynamic loader settings.
    command.env_clear();
    for var in instance_cookie_env_vars(worker, instance) {
        if let Some(value) = std::env::var_os(&var) {
            command.env(var, value);
        }
    }
    command.env("PATH", "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin");
    command.env("HOME", &paths.dir);
    if let Some(proxy) = &instance.proxy {
        for key in PROXY_ENV_VARS {
            command.env(key, proxy);
        }
    }
    command.env("TONIC_PROFILE_ROOT", root);
    command.env("TONIC_FILES_DIR", &paths.data_dir);
    command.env("TONIC_FLAGS", &paths.flags_path);
    command.current_dir(&paths.dir);
    command.stdin(Stdio::null());
    command.stdout(Stdio::piped());
    command.stderr(Stdio::piped());
    command.process_group(0);
    command
}

fn signal_group(pid: u32, signal: Signal) {
    let Ok(raw) = i32::try_from(pid) else {
        return;
    };
    let pid = Pid::from_raw(raw);
    if killpg(pid, signal).is_err() {
        let _ = kill(pid, signal);
    }
}

fn effective_device_profile(config: &InstanceConfig, dir: &Path) -> String {
    if let Some(id) = &config.device_profile {
        return id.clone();
    }
    match std::fs::read_to_string(dir.join("device-profile")) {
        Ok(text) => {
            let id = text.trim();
            if tonic_core::device_profile::get(id).is_some() {
                id.to_string()
            } else {
                "invalid: stored device-profile is unknown".to_string()
            }
        }
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
            tonic_core::device_profile::DEFAULT_ID.to_string()
        }
        Err(_) => "invalid: stored device-profile is unreadable".to_string(),
    }
}

fn unknown_instance(name: &str) -> AdminResponse {
    AdminResponse::Error {
        message: format!("unknown instance {name:?}"),
    }
}

fn stopping_response() -> AdminResponse {
    AdminResponse::Error {
        message: "supervisor is stopping".into(),
    }
}

/// Remove only supervisor/runtime transients when an instance is dropped.
/// Profile data (cookies, device-profile, session files, logs, screenshots)
/// stays on disk so a mistaken `remove` is not data loss.
fn cleanup_transient_runtime_files(paths: &InstancePaths) {
    let _ = std::fs::remove_file(&paths.control_socket);
    let _ = std::fs::remove_file(&paths.lock_path);
    let _ = std::fs::remove_file(&paths.state_path);
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::InstanceConfig;
    use crate::restart::RestartPolicy;
    use std::collections::BTreeMap;
    use std::ffi::OsString;
    use std::io::Cursor;

    fn instance(name: &str, proxy: Option<&str>) -> InstanceConfig {
        InstanceConfig {
            name: name.into(),
            args: vec![
                "--join-url".into(),
                "roblox://experiences/start?placeId=1818".into(),
            ],
            proxy: proxy.map(str::to_string),
            netns: None,
            restart: RestartPolicy::Never,
            max_retries: None,
            backoff_ms: 10,
            max_backoff_ms: 100,
            flags: BTreeMap::new(),
            cookie_env: None,
            device_profile: None,
        }
    }

    fn manifest(instances: Vec<InstanceConfig>) -> Manifest {
        Manifest {
            root: None,
            worker: WorkerSpec {
                program: "/opt/tonic/tonic-runtime".into(),
                args: vec!["--lib-dir".into(), "/opt/lib".into()],
            },
            instances,
        }
    }

    fn command_view(command: &Command, key: &str) -> Option<Option<OsString>> {
        command
            .get_envs()
            .find_map(|(name, value)| (name == key).then(|| value.map(|v| v.to_os_string())))
    }

    #[test]
    fn command_isolates_env_profile_flags_socket_and_proxy() {
        let root = PathBuf::from("/tmp/tonic-root");
        let paths = InstancePaths::resolve(&root, "alpha").unwrap();
        let cfg = instance("alpha", Some("socks5://u:secret@proxy-a:1080"));
        let command = build_worker_command(
            &WorkerSpec {
                program: "tonic-runtime".into(),
                args: vec!["--lib-dir".into(), "/lib".into()],
            },
            &cfg,
            &paths,
            &root,
            None,
        );
        assert_eq!(command.get_program(), "tonic-runtime");
        let args: Vec<String> = command
            .get_args()
            .map(|a| a.to_string_lossy().into_owned())
            .collect();
        assert!(args.windows(2).any(|w| w == ["--profile", "alpha"]));
        assert!(args.windows(2).any(|w| {
            w[0] == "--control-socket" && w[1] == paths.control_socket.to_string_lossy()
        }));
        assert_eq!(
            command_view(&command, "TONIC_PROFILE_ROOT"),
            Some(Some(OsString::from("/tmp/tonic-root")))
        );
        assert_eq!(
            command_view(&command, "TONIC_FILES_DIR"),
            Some(Some(paths.data_dir.clone().into_os_string()))
        );
        assert_eq!(
            command_view(&command, "TONIC_FLAGS"),
            Some(Some(paths.flags_path.clone().into_os_string()))
        );
        for key in PROXY_ENV_VARS {
            assert_eq!(
                command_view(&command, key),
                Some(Some(OsString::from("socks5://u:secret@proxy-a:1080"))),
                "{key}"
            );
        }
    }

    #[test]
    fn command_removes_proxy_env_when_instance_has_none_and_wraps_netns() {
        let root = PathBuf::from("/tmp/tonic-root");
        let paths = InstancePaths::resolve(&root, "beta").unwrap();
        let cfg = instance("beta", None);
        let command =
            build_worker_command(&WorkerSpec::default(), &cfg, &paths, &root, Some("tonic-b"));
        assert_eq!(command.get_program(), "ip");
        let args: Vec<String> = command
            .get_args()
            .map(|a| a.to_string_lossy().into_owned())
            .collect();
        assert_eq!(&args[..4], ["netns", "exec", "tonic-b", "tonic-runtime"]);
        for key in PROXY_ENV_VARS {
            assert_eq!(command_view(&command, key), None, "{key} must be absent");
        }
    }

    #[test]
    fn command_passes_cookie_env_from_config_when_configured() {
        let root = PathBuf::from("/tmp/tonic-root");
        let paths = InstancePaths::resolve(&root, "alpha").unwrap();
        let mut cfg = instance("alpha", None);
        cfg.cookie_env = Some("ROBLOX_COOKIE".into());

        let command = build_worker_command(&WorkerSpec::default(), &cfg, &paths, &root, None);
        let args: Vec<String> = command
            .get_args()
            .map(|a| a.to_string_lossy().into_owned())
            .collect();
        assert!(args
            .windows(2)
            .any(|w| w[0] == "--cookie-env" && w[1] == "ROBLOX_COOKIE"));
        assert_eq!(
            command_view(&command, "ROBLOX_COOKIE"),
            std::env::var_os("ROBLOX_COOKIE").map(Some),
            "configured cookie env must remain inherited"
        );
        assert_eq!(
            command_view(&command, "ACCT_COOKIE"),
            None,
            "sibling cookie env must be removed"
        );

        let plain = instance("alpha", None);
        let command = build_worker_command(&WorkerSpec::default(), &plain, &paths, &root, None);
        let args: Vec<String> = command
            .get_args()
            .map(|a| a.to_string_lossy().into_owned())
            .collect();
        assert!(!args.iter().any(|arg| arg == "--cookie-env"));
        for var in ["ROBLOX_COOKIE", "ACCT_COOKIE"] {
            assert_eq!(
                command_view(&command, var),
                None,
                "{var} must be removed from unauthenticated instances"
            );
        }
    }

    #[test]
    fn manifest_cookie_env_collects_args_and_config_and_keeps_worker_args_shared() {
        let worker = WorkerSpec {
            program: "tonic-runtime".into(),
            args: vec![
                "--lib-dir".into(),
                "/lib".into(),
                "--cookie-env=COMMON_COOKIE".into(),
            ],
        };
        let mut alpha = instance("alpha", None);
        alpha.cookie_env = Some("ROBLOX_COOKIE".into());
        alpha
            .args
            .extend(["--cookie-env".to_string(), "ALPHA_COOKIE".to_string()]);
        let beta = instance("beta", None);
        let vars: Vec<_> = instance_cookie_env_vars(&worker, &alpha)
            .into_iter()
            .collect();
        assert_eq!(vars, vec!["ALPHA_COOKIE", "COMMON_COOKIE", "ROBLOX_COOKIE"]);

        // A worker-level --cookie-env is shared intentionally by every child.
        let paths = InstancePaths::resolve(Path::new("/tmp/tonic-root"), "beta").unwrap();
        let command =
            build_worker_command(&worker, &beta, &paths, Path::new("/tmp/tonic-root"), None);
        assert_eq!(
            command_view(&command, "COMMON_COOKIE"),
            std::env::var_os("COMMON_COOKIE").map(Some),
            "worker.args cookie env stays inherited"
        );
        assert_eq!(command_view(&command, "ROBLOX_COOKIE"), None);
        assert_eq!(command_view(&command, "ALPHA_COOKIE"), None);

        let alpha_paths = InstancePaths::resolve(Path::new("/tmp/tonic-root"), "alpha").unwrap();
        let command = build_worker_command(
            &worker,
            &alpha,
            &alpha_paths,
            Path::new("/tmp/tonic-root"),
            None,
        );
        assert_eq!(
            command_view(&command, "ROBLOX_COOKIE"),
            std::env::var_os("ROBLOX_COOKIE").map(Some),
            "alpha keeps its cookie_env"
        );
        assert_eq!(
            command_view(&command, "ALPHA_COOKIE"),
            std::env::var_os("ALPHA_COOKIE").map(Some),
            "alpha args --cookie-env stays inherited"
        );
        assert_eq!(
            command_view(&command, "COMMON_COOKIE"),
            std::env::var_os("COMMON_COOKIE").map(Some)
        );
    }

    #[test]
    fn command_passes_device_profile_from_config_when_configured() {
        let root = PathBuf::from("/tmp/tonic-root");
        let paths = InstancePaths::resolve(&root, "alpha").unwrap();
        let mut cfg = instance("alpha", None);
        cfg.device_profile = Some("galaxy-tab-s9".into());
        let command = build_worker_command(&WorkerSpec::default(), &cfg, &paths, &root, None);
        let args: Vec<String> = command
            .get_args()
            .map(|a| a.to_string_lossy().into_owned())
            .collect();
        assert!(args
            .windows(2)
            .any(|w| w[0] == "--device-profile" && w[1] == "galaxy-tab-s9"));
        assert_eq!(effective_device_profile(&cfg, &paths.dir), "galaxy-tab-s9");

        let plain = instance("alpha", None);
        assert_eq!(effective_device_profile(&plain, &paths.dir), "pixel-8");
        let command = build_worker_command(&WorkerSpec::default(), &plain, &paths, &root, None);
        let args: Vec<String> = command
            .get_args()
            .map(|a| a.to_string_lossy().into_owned())
            .collect();
        assert!(!args.iter().any(|arg| arg == "--device-profile"));
    }

    #[test]
    fn effective_device_profile_surfaces_invalid_stored_files() {
        let dir =
            std::env::temp_dir().join(format!("tc-sup-device-profile-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        let config = instance("alpha", None);
        assert_eq!(effective_device_profile(&config, &dir), "pixel-8");

        std::fs::write(dir.join("device-profile"), "windows-11\n").unwrap();
        assert_eq!(
            effective_device_profile(&config, &dir),
            "invalid: stored device-profile is unknown"
        );

        std::fs::write(dir.join("device-profile"), "oneplus-11\n").unwrap();
        assert_eq!(effective_device_profile(&config, &dir), "oneplus-11");

        std::fs::write(dir.join("device-profile"), [0xff, 0xfe]).unwrap();
        assert_eq!(
            effective_device_profile(&config, &dir),
            "invalid: stored device-profile is unreadable"
        );

        let mut configured = config;
        configured.device_profile = Some("galaxy-s23".into());
        assert_eq!(effective_device_profile(&configured, &dir), "galaxy-s23");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn log_reader_keeps_lines_after_invalid_utf8_and_redacts_secret() {
        let base = if Path::new("/tmp").is_dir() {
            PathBuf::from("/tmp")
        } else {
            std::env::temp_dir()
        };
        let dir = base.join(format!("tc-sup-log-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        let log_path = dir.join("worker.log");
        let log = open_log(&log_path).unwrap();
        let mut cfg = instance("alpha", None);
        cfg.cookie_env = Some("ROBLOX_COOKIE".into());
        let m = manifest(vec![cfg]);
        let redactor = Redactor::from_lookup(&m, |name| {
            (name == "ROBLOX_COOKIE").then(|| "cookie-secret".to_string())
        });
        let mut bytes = vec![b'x'; 150_000];
        bytes.extend_from_slice(b"oversize-suffix\n");
        bytes.extend_from_slice(b"before \xff\xfe invalid\nsecret=cookie-secret after\n");
        let handle =
            spawn_log_reader("stdout", "alpha".into(), Cursor::new(bytes), log, redactor).unwrap();
        handle.join().unwrap();
        let text = std::fs::read_to_string(&log_path).unwrap();
        assert!(text.contains("oversized worker record omitted"));
        assert!(!text.contains("oversize-suffix"));
        assert!(text.len() < 256);
        assert!(text.contains("[alpha:stdout] before "), "{text}");
        assert!(text.contains("invalid"), "{text}");
        assert!(text.contains("secret=[REDACTED] after"), "{text}");
        assert!(!text.contains("cookie-secret"), "{text}");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn finish_instance_stop_skips_sigterm_when_shared_pid_is_none() {
        let base = if Path::new("/tmp").is_dir() {
            PathBuf::from("/tmp")
        } else {
            std::env::temp_dir()
        };
        let dir = base.join(format!("tc-sup-stop-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        let log_path = dir.join("worker.log");
        let log = open_log(&log_path).unwrap();
        let target = StopTarget {
            name: "alpha".into(),
            socket: dir.join("missing.sock"),
            pid: Arc::new(Mutex::new(None)),
            log,
            redactor: Redactor::new(),
        };
        let response = finish_instance_stop(&target, Duration::from_millis(50));
        assert!(response.is_none());
        let text = std::fs::read_to_string(&log_path).unwrap();
        assert!(
            text.contains("worker already exited; skipping SIGTERM"),
            "{text}"
        );
        assert!(!text.contains("sent SIGTERM"), "{text}");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn redactor_hides_proxy_credentials_in_supervisor_log_lines() {
        let m = manifest(vec![instance(
            "alpha",
            Some("http://alice:super-secret@proxy.example:8080"),
        )]);
        let r = Redactor::from_lookup(&m, |_| None);
        let line = r.redact("TONIC_PROXY=http://alice:super-secret@proxy.example:8080");
        assert!(!line.contains("super-secret"), "{line}");
        assert!(!line.contains("alice"), "{line}");
        assert!(line.contains("[REDACTED]"));
    }

    fn admin_roundtrip(sup: &mut Supervisor, request: AdminRequest) -> AdminResponse {
        let (mut client, server) = UnixStream::pair().unwrap();
        write_frame(&mut client, &request).unwrap();
        sup.handle_admin_connection(server);
        read_frame::<_, AdminResponse>(&mut client)
            .unwrap()
            .expect("admin response")
    }

    #[test]
    fn stopping_supervisor_rejects_lifecycle_requests() {
        let base = if Path::new("/tmp").is_dir() {
            PathBuf::from("/tmp")
        } else {
            std::env::temp_dir()
        };
        let root = base.join(format!("tc-sup-stopping-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(&root).unwrap();
        let m = manifest(vec![instance("alpha", None)]);
        let mut sup = Supervisor::new(&m, &root, SupervisorOptions::default()).unwrap();
        sup.stopping = true;
        for request in [
            AdminRequest::Start {
                name: "alpha".into(),
            },
            AdminRequest::Restart {
                name: "alpha".into(),
            },
            AdminRequest::Add {
                config: Box::new(instance("gamma", None)),
            },
            AdminRequest::Remove {
                name: "alpha".into(),
            },
        ] {
            let response = admin_roundtrip(&mut sup, request);
            assert_eq!(
                response,
                AdminResponse::Error {
                    message: "supervisor is stopping".into()
                }
            );
        }
        assert_eq!(sup.instances.len(), 1);
        assert!(sup.instances[0].child.is_none());
        assert!(!root.join("gamma").exists());
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn shutdown_cancels_pending_restart() {
        let base = if Path::new("/tmp").is_dir() {
            PathBuf::from("/tmp")
        } else {
            std::env::temp_dir()
        };
        let root = base.join(format!("tc-sup-shutdown-restart-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(&root).unwrap();
        let m = manifest(vec![instance("alpha", None)]);
        let mut sup = Supervisor::new(&m, &root, SupervisorOptions::default()).unwrap();
        let (mut pending_client, pending_server) = UnixStream::pair().unwrap();
        sup.instances[0].pending_action = Some(PendingAction::Restart(Some(pending_server)));

        let shutdown_response = admin_roundtrip(
            &mut sup,
            AdminRequest::Shutdown {
                name: "alpha".into(),
            },
        );
        assert!(
            matches!(shutdown_response, AdminResponse::Ok { .. }),
            "{shutdown_response:?}"
        );
        assert!(
            sup.instances[0].pending_action.is_none(),
            "pending restart should be cleared by shutdown"
        );
        let pending_response = read_frame::<_, AdminResponse>(&mut pending_client)
            .unwrap()
            .expect("cancelled restart reply");
        assert_eq!(
            pending_response,
            AdminResponse::Error {
                message: "restart of instance \"alpha\" cancelled by shutdown".into()
            }
        );
        let _ = std::fs::remove_dir_all(&root);
    }
}
