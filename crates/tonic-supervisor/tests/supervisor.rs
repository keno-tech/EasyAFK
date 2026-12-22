//! Offline Linux integration tests for the multi-instance supervisor.
//!
//! These use the `tonic-stub-worker` binary from this package, which exercises
//! the same owner-only control socket framing, `.lock` flock profile claim, and
//! environment layout as `tonic-runtime` without an APK, GPU, or network.

use nix::errno::Errno;
use nix::sys::signal::{kill as send_signal, Signal};
use nix::unistd::Pid;
use serde_json::{json, Value};
use std::fs::File;
use std::io::Write;
use std::os::unix::fs::PermissionsExt;
use std::os::unix::net::UnixStream;
use std::os::unix::process::ExitStatusExt;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, ExitStatus, Output, Stdio};
use std::time::{Duration, Instant};
use tonic_core::ipc::{read_frame, ControlRequest, ControlResponse, GraphicsMode, MAX_FRAME_LEN};
use tonic_supervisor::protocol::{
    send_admin, send_control_timeout, AdminRequest, AdminResponse, InstanceSummary,
};

// The stub binary is built alongside the supervisor binary when this package's
// tests are built; resolving it from the supervisor binary avoids relying on a
// hyphenated compile-time env name while still using Cargo's target directory.
fn supervisor_bin() -> PathBuf {
    PathBuf::from(env!("CARGO_BIN_EXE_tonic-supervisor"))
}

fn stub_bin() -> PathBuf {
    if let Ok(path) = std::env::var("CARGO_BIN_EXE_tonic-stub-worker") {
        return PathBuf::from(path);
    }
    let sibling = supervisor_bin().with_file_name("tonic-stub-worker");
    assert!(
        sibling.exists(),
        "stub worker binary not found at {}",
        sibling.display()
    );
    sibling
}

struct TestDir {
    path: PathBuf,
}

impl TestDir {
    fn new(tag: &str) -> Self {
        let base = if Path::new("/tmp").is_dir() {
            PathBuf::from("/tmp")
        } else {
            std::env::temp_dir()
        };
        let path = base.join(format!("tc-sup-it-{}-{tag}", std::process::id()));
        let _ = std::fs::remove_dir_all(&path);
        std::fs::create_dir_all(&path).unwrap();
        Self { path }
    }
}

impl Drop for TestDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.path);
    }
}

struct SupervisorRun {
    child: Child,
    pid: u32,
    admin_socket: PathBuf,
    out_path: PathBuf,
    err_path: PathBuf,
    exited: Option<ExitStatus>,
}

impl SupervisorRun {
    fn start(
        dir: &TestDir,
        root: &Path,
        manifest: &Path,
        extra_env: &[(&str, &str)],
        stop_timeout_ms: u64,
    ) -> Self {
        let out_path = dir.path.join("supervisor.out");
        let err_path = dir.path.join("supervisor.err");
        let out = File::create(&out_path).unwrap();
        let err = File::create(&err_path).unwrap();
        let mut command = Command::new(supervisor_bin());
        command
            .arg("--root")
            .arg(root)
            .arg("run")
            .arg("--config")
            .arg(manifest)
            .arg("--stop-timeout-ms")
            .arg(stop_timeout_ms.to_string())
            .stdin(Stdio::null())
            .stdout(Stdio::from(out))
            .stderr(Stdio::from(err));
        command.env("ROBLOX_COOKIE", "cookie-super-secret");
        command.env("TEST_PARENT_SECRET", "sentinel");
        command.env("WG_CONF", "[Interface]\nPrivateKey = wg-private-secret=\n");
        for (key, value) in extra_env {
            command.env(key, value);
        }
        let child = command.spawn().expect("spawn tonic-supervisor");
        let pid = child.id();
        Self {
            child,
            pid,
            admin_socket: root.join("supervisor.sock"),
            out_path,
            err_path,
            exited: None,
        }
    }

    fn admin(&self, request: &AdminRequest) -> Result<AdminResponse, String> {
        send_admin(&self.admin_socket, request)
    }

    fn wait_for_running(&self, names: &[&str], timeout: Duration) -> Vec<InstanceSummary> {
        let deadline = Instant::now() + timeout;
        loop {
            if let Ok(AdminResponse::List { instances }) = self.admin(&AdminRequest::List) {
                let ready = names.iter().all(|name| {
                    instances.iter().any(|inst| {
                        inst.name == *name
                            && inst.state == "running"
                            && inst.pid.is_some()
                            && matches!(
                                self.admin(&AdminRequest::Status {
                                    name: (*name).to_string()
                                }),
                                Ok(AdminResponse::Status {
                                    worker: Some(ControlResponse::Status { .. }),
                                    ..
                                })
                            )
                    })
                });
                if ready {
                    return instances;
                }
            }
            assert!(
                Instant::now() < deadline,
                "instances {names:?} did not become running; stderr:\n{}",
                self.stderr()
            );
            std::thread::sleep(Duration::from_millis(20));
        }
    }

    fn wait_exit(&mut self, timeout: Duration) -> ExitStatus {
        let deadline = Instant::now() + timeout;
        loop {
            match self.child.try_wait().unwrap() {
                Some(status) => {
                    self.exited = Some(status);
                    return status;
                }
                None if Instant::now() < deadline => std::thread::sleep(Duration::from_millis(20)),
                None => panic!(
                    "supervisor did not exit within {timeout:?}; stderr:\n{}",
                    self.stderr()
                ),
            }
        }
    }

    fn signal(&self, signal: Signal) {
        send_signal(Pid::from_raw(self.pid as i32), signal).expect("signal supervisor");
    }

    fn stdout(&self) -> String {
        std::fs::read_to_string(&self.out_path).unwrap_or_default()
    }

    fn stderr(&self) -> String {
        std::fs::read_to_string(&self.err_path).unwrap_or_default()
    }

    fn stop_all(mut self) -> ExitStatus {
        let _ = self.admin(&AdminRequest::StopAll);
        let status = self.wait_exit(Duration::from_secs(8));
        drop(self);
        status
    }
}

impl Drop for SupervisorRun {
    fn drop(&mut self) {
        if self.exited.is_some() {
            return;
        }
        if self.child.try_wait().ok().flatten().is_some() {
            return;
        }
        let _ = send_admin(&self.admin_socket, &AdminRequest::StopAll);
        let deadline = Instant::now() + Duration::from_secs(2);
        loop {
            if let Ok(Some(status)) = self.child.try_wait() {
                self.exited = Some(status);
                return;
            }
            if Instant::now() >= deadline {
                break;
            }
            std::thread::sleep(Duration::from_millis(20));
        }
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

fn cli(args: &[&str]) -> Output {
    Command::new(supervisor_bin())
        .args(args)
        .output()
        .expect("run tonic-supervisor CLI")
}

fn cli_json(args: &[&str]) -> Value {
    let mut with_json = args.to_vec();
    with_json.push("--json");
    let output = cli(&with_json);
    assert!(
        output.status.success(),
        "CLI {args:?} failed: status={:?}\nstdout:\n{}\nstderr:\n{}",
        output.status,
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
    serde_json::from_slice(&output.stdout).expect("CLI JSON output")
}

fn write_manifest(path: &Path, manifest: &Value) {
    std::fs::write(path, serde_json::to_string_pretty(manifest).unwrap()).unwrap();
}

fn wait_until<F: FnMut() -> bool>(timeout: Duration, mut condition: F) -> bool {
    let deadline = Instant::now() + timeout;
    loop {
        if condition() {
            return true;
        }
        if Instant::now() >= deadline {
            return false;
        }
        std::thread::sleep(Duration::from_millis(20));
    }
}

fn pid_gone(pid: u32) -> bool {
    matches!(
        send_signal(Pid::from_raw(pid as i32), None),
        Err(Errno::ESRCH)
    )
}

fn instance_status(run: &SupervisorRun, name: &str) -> (InstanceSummary, Option<ControlResponse>) {
    match run
        .admin(&AdminRequest::Status {
            name: name.to_string(),
        })
        .unwrap()
    {
        AdminResponse::Status { instance, worker } => (instance, worker),
        other => panic!("unexpected status response: {other:?}"),
    }
}

fn list_instances(run: &SupervisorRun) -> Vec<InstanceSummary> {
    match run.admin(&AdminRequest::List).unwrap() {
        AdminResponse::List { instances } => instances,
        other => panic!("unexpected list response: {other:?}"),
    }
}

fn direct_control(socket: &Path, request: &ControlRequest) -> ControlResponse {
    send_control_timeout(socket, request, Duration::from_secs(2)).expect("direct control IPC")
}

fn raw_error_response(socket: &Path, bytes: &[u8]) -> String {
    let mut stream = UnixStream::connect(socket).expect("connect raw socket");
    stream
        .set_read_timeout(Some(Duration::from_secs(2)))
        .unwrap();
    stream
        .set_write_timeout(Some(Duration::from_secs(2)))
        .unwrap();
    stream.write_all(bytes).unwrap();
    match read_frame::<_, ControlResponse>(&mut stream).unwrap() {
        Some(ControlResponse::Error { message }) => message,
        other => panic!("expected error response, got {other:?}"),
    }
}

fn raw_admin_error_response(socket: &Path, bytes: &[u8]) -> String {
    let mut stream = UnixStream::connect(socket).expect("connect admin raw socket");
    stream
        .set_read_timeout(Some(Duration::from_secs(2)))
        .unwrap();
    stream
        .set_write_timeout(Some(Duration::from_secs(2)))
        .unwrap();
    stream.write_all(bytes).unwrap();
    match read_frame::<_, AdminResponse>(&mut stream).unwrap() {
        Some(AdminResponse::Error { message }) => message,
        other => panic!("expected admin error response, got {other:?}"),
    }
}

fn mode_of(path: &Path) -> u32 {
    std::fs::metadata(path).unwrap().permissions().mode() & 0o777
}

#[test]
fn concurrent_instances_are_isolated_and_answer_independent_ipc() {
    let dir = TestDir::new("concurrent");
    let root = dir.path.join("root");
    let root_s = root.to_str().unwrap().to_string();
    let manifest_path = dir.path.join("manifest.json");
    let leak = "http://leakuser:leaksecret@leak.example:9999";
    let alpha_proxy = "socks5://user-a:secret-alpha@proxy-a.example:1080";
    let beta_proxy = "http://user-b:secret-beta@proxy-b.example:8080";

    write_manifest(
        &manifest_path,
        &json!({
            "worker": {
                "program": stub_bin().to_string_lossy(),
                "args": []
            },
            "instances": [
                {
                    "name": "alpha",
                    "args": ["--report", root.join("alpha/env-report.json").to_string_lossy()],
                    "cookie_env": "ROBLOX_COOKIE",
                    "device_profile": "pixel-7a",
                    "proxy": alpha_proxy,
                    "restart": "never",
                    "backoff_ms": 20,
                    "max_backoff_ms": 100,
                    "flags": { "DFIntTaskSchedulerTargetFps": "6" }
                },
                {
                    "name": "beta",
                    "args": ["--report", root.join("beta/env-report.json").to_string_lossy()],
                    "proxy": beta_proxy,
                    "restart": "never",
                    "backoff_ms": 20,
                    "max_backoff_ms": 100,
                    "flags": { "FFlagDebugDisableTelemetryV2Stat": "True" }
                },
                {
                    "name": "gamma",
                    "args": ["--report", root.join("gamma/env-report.json").to_string_lossy()],
                    "restart": "always",
                    "max_retries": 5,
                    "backoff_ms": 20,
                    "max_backoff_ms": 100
                }
            ]
        }),
    );

    let extra_env = [
        ("TONIC_PROXY", leak),
        ("ALL_PROXY", leak),
        ("HTTP_PROXY", leak),
        ("HTTPS_PROXY", leak),
        ("all_proxy", leak),
        ("http_proxy", leak),
        ("https_proxy", leak),
    ];
    let run = SupervisorRun::start(&dir, &root, &manifest_path, &extra_env, 1000);
    let instances = run.wait_for_running(&["alpha", "beta", "gamma"], Duration::from_secs(8));
    let names: Vec<&str> = instances.iter().map(|i| i.name.as_str()).collect();
    assert_eq!(names, vec!["alpha", "beta", "gamma"]);
    assert_eq!(mode_of(&run.admin_socket), 0o600, "admin socket mode");
    // The supervisor canonicalizes the root; `/tmp` is a symlink on some hosts.
    let root_canon = std::fs::canonicalize(&root).unwrap();

    // Distinct instance directories, sockets, lock files, flags, and logs.
    let mut pids = Vec::new();
    let mut sockets = Vec::new();
    for (idx, name) in ["alpha", "beta", "gamma"].iter().enumerate() {
        let inst = root.join(name);
        assert!(inst.is_dir(), "missing {}", inst.display());
        assert_eq!(mode_of(&inst), 0o700, "{name} dir mode");
        for file in ["flags.json", "worker.log", "supervisor-state.json", ".lock"] {
            let path = inst.join(file);
            assert!(path.exists(), "missing {}", path.display());
            assert_eq!(mode_of(&path), 0o600, "{name}/{file} mode");
        }
        let socket = inst.join("control.sock");
        assert!(socket.exists(), "missing {}", socket.display());
        assert_eq!(mode_of(&socket), 0o600, "{name} socket mode");
        assert_eq!(mode_of(&inst.join("data")), 0o700, "{name} data dir mode");
        sockets.push(socket.clone());

        let flags: Value =
            serde_json::from_str(&std::fs::read_to_string(inst.join("flags.json")).unwrap())
                .unwrap();
        match *name {
            "alpha" => assert_eq!(flags["DFIntTaskSchedulerTargetFps"], "6"),
            "beta" => assert_eq!(flags["FFlagDebugDisableTelemetryV2Stat"], "True"),
            "gamma" => assert_eq!(flags, json!({})),
            _ => unreachable!(),
        }

        // Worker status via the public CLI JSON path.
        let status_json = cli_json(&["--root", &root_s, "status", name]);
        assert_eq!(status_json["status"], "status");
        assert_eq!(status_json["instance"]["name"], *name);
        assert_eq!(status_json["instance"]["state"], "running");
        let expected_profile = if *name == "alpha" {
            "pixel-7a"
        } else {
            "pixel-8"
        };
        assert_eq!(status_json["instance"]["device_profile"], expected_profile);
        let pid = status_json["instance"]["pid"].as_u64().unwrap() as u32;
        assert_eq!(status_json["worker"]["pid"].as_u64().unwrap() as u32, pid);
        assert_eq!(status_json["worker"]["mode"], "minimal");
        assert_eq!(status_json["worker"]["fps"], 5);
        assert_eq!(status_json["worker"]["state"], "idle");
        assert!(status_json["worker"]["place_id"].is_null());
        assert!(status_json["worker"]["uptime_ms"].as_u64().is_some());
        assert!(instances[idx].pid == Some(pid));
        assert!(!pids.contains(&pid), "worker pids must differ");
        pids.push(pid);

        // Env/proxy report: distinct roots/files/flags and no cross-instance
        // proxy leakage; gamma has no proxy so inherited parent proxies must
        // have been removed.
        let report: Value =
            serde_json::from_str(&std::fs::read_to_string(inst.join("env-report.json")).unwrap())
                .unwrap();
        assert_eq!(report["profile"], *name);
        assert_eq!(report["has_cookie"], *name == "alpha");
        assert_eq!(report["has_unrelated_secret"], false);
        if *name == "alpha" {
            assert_eq!(report["device_profile"], "pixel-7a");
        } else {
            assert!(report["device_profile"].is_null());
        }
        let canonical_inst = root_canon.join(name);
        assert_eq!(
            report["profile_root"].as_str().unwrap(),
            root_canon.to_str().unwrap()
        );
        assert_eq!(
            report["profile_dir"].as_str().unwrap(),
            canonical_inst.to_str().unwrap()
        );
        assert_eq!(
            report["files_dir"].as_str().unwrap(),
            canonical_inst.join("data").to_str().unwrap()
        );
        assert_eq!(
            report["flags_path"].as_str().unwrap(),
            canonical_inst.join("flags.json").to_str().unwrap()
        );
        assert_eq!(
            report["control_socket"].as_str().unwrap(),
            canonical_inst.join("control.sock").to_str().unwrap()
        );
        let vars = report["proxy_vars"].as_object().unwrap();
        for key in [
            "TONIC_PROXY",
            "ALL_PROXY",
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "all_proxy",
            "http_proxy",
            "https_proxy",
        ] {
            let entry = vars
                .get(key)
                .unwrap_or_else(|| panic!("{name} missing {key}"));
            match *name {
                "alpha" => {
                    assert_eq!(entry["set"], true, "{key}");
                    assert_eq!(entry["host"], "proxy-a.example", "{key}");
                    assert_eq!(entry["has_credentials"], true, "{key}");
                }
                "beta" => {
                    assert_eq!(entry["set"], true, "{key}");
                    assert_eq!(entry["host"], "proxy-b.example", "{key}");
                    assert_eq!(entry["has_credentials"], true, "{key}");
                }
                _ => {
                    assert_eq!(entry["set"], false, "{key} leaked into gamma");
                    assert!(entry["host"].is_null(), "{key}");
                }
            }
        }
    }
    assert_ne!(sockets[0], sockets[1]);
    assert_ne!(sockets[1], sockets[2]);

    // Independent IPC Launch/Status per worker.
    let launch_alpha = cli_json(&["--root", &root_s, "launch", "alpha", "--place-id", "111"]);
    assert_eq!(launch_alpha["status"], "worker");
    assert_eq!(launch_alpha["response"]["status"], "ok");
    let launch_beta = cli_json(&["--root", &root_s, "launch", "beta", "--place-id", "222"]);
    assert_eq!(launch_beta["response"]["status"], "ok");
    let (_, alpha_worker) = instance_status(&run, "alpha");
    let (_, beta_worker) = instance_status(&run, "beta");
    let alpha_place = match alpha_worker.unwrap() {
        ControlResponse::Status {
            place_id, state, ..
        } => {
            assert_eq!(state, "in_game");
            place_id
        }
        other => panic!("unexpected alpha status {other:?}"),
    };
    let beta_place = match beta_worker.unwrap() {
        ControlResponse::Status {
            place_id, state, ..
        } => {
            assert_eq!(state, "in_game");
            place_id
        }
        other => panic!("unexpected beta status {other:?}"),
    };
    assert_eq!(alpha_place, Some(111));
    assert_eq!(beta_place, Some(222));
    assert!(matches!(
        direct_control(&sockets[0], &ControlRequest::Status),
        ControlResponse::Status {
            place_id: Some(111),
            ..
        }
    ));
    assert!(matches!(
        direct_control(&sockets[1], &ControlRequest::Status),
        ControlResponse::Status {
            place_id: Some(222),
            ..
        }
    ));

    // Malformed and oversized frames are rejected cleanly while the server
    // keeps serving valid requests. Check both worker and supervisor sockets.
    let mut malformed = 3u32.to_be_bytes().to_vec();
    malformed.extend_from_slice(b"bad");
    assert!(raw_error_response(&sockets[0], &malformed).contains("invalid JSON"));
    let oversized = ((MAX_FRAME_LEN as u32) + 1).to_be_bytes();
    assert!(raw_error_response(&sockets[0], &oversized).contains("exceeds"));
    assert!(matches!(
        direct_control(&sockets[0], &ControlRequest::Status),
        ControlResponse::Status { .. }
    ));
    assert!(raw_admin_error_response(&run.admin_socket, &malformed).contains("invalid JSON"));
    assert!(matches!(
        run.admin(&AdminRequest::List).unwrap(),
        AdminResponse::List { .. }
    ));

    // Duplicate profile name is rejected by flock while alpha holds its lock,
    // and manifest duplicate names are refused before spawning.
    let dup_socket = root.join("dup.sock");
    let dup_report = root.join("dup-report.json");
    let dup_output = Command::new(stub_bin())
        .env("TONIC_PROFILE_ROOT", &root)
        .arg("--profile")
        .arg("alpha")
        .arg("--control-socket")
        .arg(&dup_socket)
        .arg("--report")
        .arg(&dup_report)
        .output()
        .expect("spawn duplicate stub worker");
    assert_eq!(dup_output.status.code(), Some(1));
    assert!(
        String::from_utf8_lossy(&dup_output.stderr).contains("already in use"),
        "stderr: {}",
        String::from_utf8_lossy(&dup_output.stderr)
    );
    assert!(!dup_socket.exists());
    let dup_manifest = dir.path.join("dup-manifest.json");
    write_manifest(
        &dup_manifest,
        &json!({
            "worker": { "program": stub_bin().to_string_lossy() },
            "instances": [{ "name": "alpha" }, { "name": "alpha" }]
        }),
    );
    let dup_validate = cli(&[
        "--root",
        &root_s,
        "validate",
        "--config",
        dup_manifest.to_str().unwrap(),
    ]);
    assert_eq!(dup_validate.status.code(), Some(2));
    assert!(
        String::from_utf8_lossy(&dup_validate.stderr).contains("duplicate instance name"),
        "stderr: {}",
        String::from_utf8_lossy(&dup_validate.stderr)
    );

    // Independent raw IPC Shutdown: alpha exits cleanly, beta stays up.
    let alpha_pid = pids[0];
    assert!(matches!(
        direct_control(&sockets[0], &ControlRequest::Shutdown),
        ControlResponse::Ok { .. }
    ));
    assert!(wait_until(Duration::from_secs(5), || {
        !sockets[0].exists() && pid_gone(alpha_pid)
    }));
    let (alpha_summary, _) = instance_status(&run, "alpha");
    assert_eq!(alpha_summary.state, "stopped");
    assert!(alpha_summary.pid.is_none());
    let (beta_summary, beta_worker) = instance_status(&run, "beta");
    assert_eq!(beta_summary.state, "running");
    assert!(beta_summary.pid.is_some());
    assert!(matches!(beta_worker, Some(ControlResponse::Status { .. })));

    // Explicit CLI Shutdown of gamma (configured `always`) must not respawn.
    let gamma_pid = pids[2];
    let gamma_shutdown = cli_json(&["--root", &root_s, "shutdown", "gamma"]);
    assert_eq!(gamma_shutdown["status"], "ok");
    assert!(wait_until(Duration::from_secs(5), || {
        let (summary, _) = instance_status(&run, "gamma");
        summary.state == "stopped" && pid_gone(gamma_pid)
    }));
    std::thread::sleep(Duration::from_millis(150));
    let (gamma_summary, _) = instance_status(&run, "gamma");
    assert_eq!(gamma_summary.state, "stopped");
    assert!(gamma_summary.pid.is_none());
    assert_eq!(gamma_summary.restarts, 0);
    assert!(!sockets[2].exists());

    // Worker logs captured stdout with credentials redacted; host stays
    // visible and no proxy secret appears in any log or status output.
    for (name, host, secret) in [
        ("alpha", "proxy-a.example", "secret-alpha"),
        ("beta", "proxy-b.example", "secret-beta"),
    ] {
        let log = std::fs::read_to_string(root.join(name).join("worker.log")).unwrap();
        assert!(
            log.contains(&format!("proxy_host={host}")),
            "{name} log: {log}"
        );
        assert!(log.contains("proxy_url=[REDACTED]"), "{name} log: {log}");
        assert!(!log.contains(secret), "{name} leaked {secret}: {log}");
        assert!(
            !log.contains("user-a") && !log.contains("user-b"),
            "{name} leaked userinfo: {log}"
        );
        let status_json =
            serde_json::to_string(&cli_json(&["--root", &root_s, "status", name])).unwrap();
        assert!(!status_json.contains(secret));
        assert!(!status_json.contains(host));
    }
    let gamma_log = std::fs::read_to_string(root.join("gamma").join("worker.log")).unwrap();
    assert!(!gamma_log.contains("leaksecret"));
    assert!(!gamma_log.contains("leak.example"));
    let supervisor_out = run.stdout();
    let supervisor_err = run.stderr();
    for secret in [
        "secret-alpha",
        "secret-beta",
        "cookie-super-secret",
        "wg-private-secret",
        "leaksecret",
    ] {
        assert!(!supervisor_out.contains(secret), "stdout leaked {secret}");
        assert!(!supervisor_err.contains(secret), "stderr leaked {secret}");
    }

    // Stop all: CLI waits for socket cleanup, supervisor exits 0, and every
    // worker process is gone (no orphan children).
    let beta_pid = beta_summary.pid.unwrap();
    let stop_out = cli(&["--root", &root_s, "--json", "stop"]);
    assert!(
        stop_out.status.success(),
        "stop failed: {}",
        String::from_utf8_lossy(&stop_out.stderr)
    );
    let stop_json: Value = serde_json::from_slice(&stop_out.stdout).unwrap();
    assert_eq!(stop_json["status"], "ok");
    let mut run = run;
    let exit = run.wait_exit(Duration::from_secs(8));
    assert_eq!(exit.code(), Some(0));
    assert!(!run.admin_socket.exists(), "admin socket not unlinked");
    assert!(wait_until(Duration::from_secs(5), || {
        pid_gone(beta_pid) && pid_gone(gamma_pid)
    }));
}

#[test]
fn restart_policies_backoff_retry_caps_and_terminal_states() {
    let dir = TestDir::new("restart");
    let root = dir.path.join("root");
    let manifest_path = dir.path.join("manifest.json");
    write_manifest(
        &manifest_path,
        &json!({
            "worker": { "program": stub_bin().to_string_lossy() },
            "instances": [
                {
                    "name": "never_fail",
                    "args": ["--exit-after-ms", "20", "--exit-code", "1"],
                    "restart": "never",
                    "max_retries": 3,
                    "backoff_ms": 20,
                    "max_backoff_ms": 50
                },
                {
                    "name": "onfail_ok",
                    "args": ["--exit-after-ms", "20", "--exit-code", "0"],
                    "restart": "on-failure",
                    "max_retries": 3,
                    "backoff_ms": 20,
                    "max_backoff_ms": 50
                },
                {
                    "name": "onfail_retry",
                    "args": ["--exit-after-ms", "20", "--exit-code", "1"],
                    "restart": "on-failure",
                    "max_retries": 3,
                    "backoff_ms": 20,
                    "max_backoff_ms": 50
                },
                {
                    "name": "always_retry",
                    "args": ["--exit-after-ms", "20", "--exit-code", "0"],
                    "restart": "always",
                    "max_retries": 1,
                    "backoff_ms": 20,
                    "max_backoff_ms": 50
                }
            ]
        }),
    );
    let run = SupervisorRun::start(&dir, &root, &manifest_path, &[], 1000);
    let terminal = wait_until(Duration::from_secs(8), || {
        let Ok(AdminResponse::List { instances }) = run.admin(&AdminRequest::List) else {
            return false;
        };
        let get = |name: &str| instances.iter().find(|i| i.name == name).unwrap();
        get("never_fail").state == "failed"
            && get("never_fail").restarts == 0
            && get("never_fail").last_exit_code == Some(1)
            && get("onfail_ok").state == "stopped"
            && get("onfail_ok").restarts == 0
            && get("onfail_ok").last_exit_code == Some(0)
            && get("onfail_retry").state == "failed"
            && get("onfail_retry").restarts == 3
            && get("onfail_retry").last_exit_code == Some(1)
            && get("always_retry").state == "failed"
            && get("always_retry").restarts == 1
            && get("always_retry").last_exit_code == Some(0)
            && instances.iter().all(|i| i.pid.is_none())
    });
    assert!(
        terminal,
        "restart states not reached: {:?}\nlogs:\n{}",
        list_instances(&run),
        std::fs::read_to_string(root.join("onfail_retry/worker.log")).unwrap_or_default()
    );

    let log = |name: &str| {
        std::fs::read_to_string(root.join(name).join("worker.log")).unwrap_or_default()
    };
    let starts = |name: &str| log(name).matches("started run=").count();
    assert_eq!(starts("never_fail"), 1);
    assert_eq!(starts("onfail_ok"), 1);
    assert_eq!(starts("onfail_retry"), 4, "initial + max_retries(3)");
    assert_eq!(starts("always_retry"), 2, "initial + max_retries(1)");
    let retry_log = log("onfail_retry");
    for delay in ["delay_ms=20", "delay_ms=40", "delay_ms=50"] {
        assert!(retry_log.contains(delay), "missing {delay} in {retry_log}");
    }
    assert!(log("always_retry").contains("delay_ms=20"));
    assert!(!log("never_fail").contains("restart attempt"));
    assert!(!log("onfail_ok").contains("restart attempt"));

    let status = run.stop_all();
    assert_eq!(status.code(), Some(0));
}

#[test]
fn screenshot_command_returns_owner_only_png_and_refuses_minimal() {
    let dir = TestDir::new("screenshot");
    let root = dir.path.join("root");
    let root_canon = std::fs::canonicalize(&dir.path).unwrap().join("root");
    let root_s = root.to_str().unwrap().to_string();
    let manifest_path = dir.path.join("manifest.json");
    write_manifest(
        &manifest_path,
        &json!({
            "worker": { "program": stub_bin().to_string_lossy() },
            "instances": [{
                "name": "shot",
                "args": ["--mode", "cpu-render"],
                "restart": "never"
            }]
        }),
    );
    let run = SupervisorRun::start(&dir, &root, &manifest_path, &[], 1000);
    run.wait_for_running(&["shot"], Duration::from_secs(8));

    let shot = cli_json(&["--root", &root_s, "screenshot", "shot"]);
    assert_eq!(shot["status"], "worker");
    assert_eq!(shot["response"]["status"], "screenshot");
    assert_eq!(shot["response"]["width"], 8);
    assert_eq!(shot["response"]["height"], 6);
    let path_text = shot["response"]["path"].as_str().unwrap();
    let path = PathBuf::from(path_text);
    assert!(
        path.starts_with(root_canon.join("shot").join("screenshots")),
        "screenshot path escaped profile: {path_text}"
    );
    let bytes = std::fs::read(&path).unwrap();
    assert_eq!(
        shot["response"]["bytes"].as_u64().unwrap(),
        bytes.len() as u64
    );
    assert!(bytes.starts_with(b"\x89PNG\r\n\x1a\n"));
    assert_eq!(mode_of(&path), 0o600);
    assert_eq!(mode_of(path.parent().unwrap()), 0o700);

    // The root passed to the stub is the supervisor's resolved root.
    let control_socket = std::fs::canonicalize(&root)
        .unwrap()
        .join("shot/control.sock");
    assert!(matches!(
        direct_control(
            &control_socket,
            &ControlRequest::SetMode {
                mode: GraphicsMode::Minimal
            }
        ),
        ControlResponse::Ok {
            mode: GraphicsMode::Minimal,
            ..
        }
    ));
    let refused = cli(&["--root", &root_s, "--json", "screenshot", "shot"]);
    assert_eq!(refused.status.code(), Some(1));
    let refused_json: Value = serde_json::from_slice(&refused.stdout).unwrap();
    assert_eq!(refused_json["status"], "worker");
    assert_eq!(refused_json["response"]["status"], "error");
    assert!(
        refused_json["response"]["message"]
            .as_str()
            .unwrap()
            .contains("cpu-render"),
        "{refused_json}"
    );
    let status = run.stop_all();
    assert_eq!(status.code(), Some(0));
}

fn fnv1a(text: &str) -> u64 {
    let mut hash: u64 = 0xcbf2_9ce4_8422_2325;
    for byte in text.as_bytes() {
        hash ^= u64::from(*byte);
        hash = hash.wrapping_mul(0x0000_0100_0000_01b3);
    }
    hash
}

#[test]
fn lifecycle_mode_hot_add_remove_input_and_redaction() {
    let dir = TestDir::new("lifecycle");
    let root = dir.path.join("root");
    let root_s = root.to_str().unwrap().to_string();
    let manifest_path = dir.path.join("manifest.json");
    write_manifest(
        &manifest_path,
        &json!({
            "worker": { "program": stub_bin().to_string_lossy() },
            "instances": [
                {
                    "name": "alpha",
                    "args": ["--report", root.join("alpha/env-report.json").to_string_lossy()],
                    "proxy": "socks5://user-a:secret-alpha@proxy-a.example:1080",
                    "cookie_env": "ROBLOX_COOKIE",
                    "restart": "never",
                    "backoff_ms": 20,
                    "max_backoff_ms": 100
                },
                {
                    "name": "beta",
                    "restart": "on-failure",
                    "backoff_ms": 20,
                    "max_backoff_ms": 100
                }
            ]
        }),
    );
    let run = SupervisorRun::start(&dir, &root, &manifest_path, &[], 1000);
    let instances = run.wait_for_running(&["alpha", "beta"], Duration::from_secs(8));
    let alpha_pid = instances
        .iter()
        .find(|i| i.name == "alpha")
        .unwrap()
        .pid
        .unwrap();
    let beta_pid = instances
        .iter()
        .find(|i| i.name == "beta")
        .unwrap()
        .pid
        .unwrap();

    // set-mode forwards to just the named worker.
    let mode = cli_json(&["--root", &root_s, "set-mode", "alpha", "cpu-render"]);
    assert_eq!(mode["status"], "worker");
    assert_eq!(mode["response"]["status"], "ok");
    assert_eq!(mode["response"]["mode"], "cpu-render");
    let (_, alpha_worker) = instance_status(&run, "alpha");
    assert!(matches!(
        alpha_worker,
        Some(ControlResponse::Status {
            mode: GraphicsMode::CpuRender,
            ..
        })
    ));
    let (_, beta_worker) = instance_status(&run, "beta");
    assert!(matches!(
        beta_worker,
        Some(ControlResponse::Status {
            mode: GraphicsMode::Minimal,
            ..
        })
    ));
    assert_eq!(
        cli_json(&["--root", &root_s, "set-mode", "alpha", "minimal"])["response"]["mode"],
        "minimal"
    );

    // Headless key/mouse/text RPCs forward to the worker and log only safe
    // metadata; the text itself never appears in any log or CLI output.
    assert_eq!(
        cli_json(&[
            "--root",
            &root_s,
            "send-key",
            "alpha",
            "--evdev-code",
            "30",
            "--down",
            "--modifiers",
            "1"
        ])["response"]["status"],
        "ok"
    );
    assert_eq!(
        cli_json(&[
            "--root",
            &root_s,
            "send-key",
            "alpha",
            "--evdev-code",
            "30",
            "--up"
        ])["response"]["status"],
        "ok"
    );
    assert_eq!(
        cli_json(&[
            "--root",
            &root_s,
            "send-mouse",
            "alpha",
            "--action",
            "move",
            "--x",
            "10",
            "--y",
            "20",
            "--dx",
            "1.5",
            "--dy",
            "-2.5"
        ])["response"]["status"],
        "ok"
    );
    assert_eq!(
        cli_json(&[
            "--root",
            &root_s,
            "send-mouse",
            "alpha",
            "--action",
            "button-down",
            "--x",
            "10",
            "--y",
            "20"
        ])["response"]["status"],
        "ok"
    );
    assert_eq!(
        cli_json(&[
            "--root",
            &root_s,
            "send-mouse",
            "alpha",
            "--action",
            "button-up",
            "--x",
            "10",
            "--y",
            "20"
        ])["response"]["status"],
        "ok"
    );
    assert_eq!(
        cli_json(&[
            "--root",
            &root_s,
            "send-mouse",
            "alpha",
            "--action",
            "wheel",
            "--x",
            "10",
            "--y",
            "20",
            "--wheel",
            "1"
        ])["response"]["status"],
        "ok"
    );
    let bad_key = cli(&[
        "--root",
        &root_s,
        "--json",
        "send-key",
        "alpha",
        "--evdev-code",
        "0",
        "--down",
    ]);
    assert_ne!(bad_key.status.code(), Some(0));
    assert!(String::from_utf8_lossy(&bad_key.stderr).contains("evdev_code"));

    let secret_text = "private-chat-é-secret";
    let text_out = cli(&[
        "--root",
        &root_s,
        "--json",
        "send-text",
        "alpha",
        "--text",
        secret_text,
        "--submit",
    ]);
    assert!(
        text_out.status.success(),
        "send-text failed: {}\n{}",
        String::from_utf8_lossy(&text_out.stdout),
        String::from_utf8_lossy(&text_out.stderr)
    );
    let text_json: Value = serde_json::from_slice(&text_out.stdout).unwrap();
    assert_eq!(text_json["status"], "worker");
    assert_eq!(text_json["response"]["status"], "ok");
    let alpha_log_path = root.join("alpha/worker.log");
    let expected_text_line = format!(
        "[stub] input text bytes={} chars={} submit=true",
        secret_text.len(),
        secret_text.chars().count()
    );
    assert!(wait_until(Duration::from_secs(5), || {
        std::fs::read_to_string(&alpha_log_path)
            .map(|text| {
                text.contains("[stub] input key evdev=30 down=true modifiers=1")
                    && text.contains("[stub] input mouse action=move")
                    && text.contains("[stub] input mouse action=wheel")
                    && text.contains(&expected_text_line)
            })
            .unwrap_or(false)
    }));
    let alpha_log = std::fs::read_to_string(&alpha_log_path).unwrap();
    assert!(!alpha_log.contains(secret_text), "{alpha_log}");
    assert!(!String::from_utf8_lossy(&text_out.stdout).contains(secret_text));
    assert!(!String::from_utf8_lossy(&text_out.stderr).contains(secret_text));

    let bad_text = run
        .admin(&AdminRequest::SendText {
            name: "alpha".into(),
            text: "bad\0text".into(),
            submit: false,
        })
        .unwrap();
    match bad_text {
        AdminResponse::Worker {
            response: ControlResponse::Error { message },
        } => {
            assert!(message.contains("NUL"), "{message}");
            assert!(!message.contains("bad"), "{message}");
        }
        other => panic!("unexpected bad send-text response: {other:?}"),
    }

    // Launch with server-targeted/private codes: values reach the worker but
    // never appear in CLI output, logs, or the stub's report file.
    let access_code = "access-secret-123";
    let link_code = "link-secret-456";
    let job_id = "srv-job-789";
    let launch_out = cli(&[
        "--root",
        &root_s,
        "--json",
        "launch",
        "alpha",
        "--place-id",
        "1818",
        "--job-id",
        job_id,
        "--access-code",
        access_code,
        "--link-code",
        link_code,
    ]);
    assert!(
        launch_out.status.success(),
        "launch failed: {}",
        String::from_utf8_lossy(&launch_out.stderr)
    );
    let launch_json: Value = serde_json::from_slice(&launch_out.stdout).unwrap();
    assert_eq!(launch_json["status"], "worker");
    assert_eq!(launch_json["response"]["status"], "ok");
    let report_path = root.join("alpha/stub-launch-report.json");
    assert!(wait_until(Duration::from_secs(5), || report_path.exists()));
    let report_text = std::fs::read_to_string(&report_path).unwrap();
    let report: Value = serde_json::from_str(&report_text).unwrap();
    assert_eq!(report["place_id"], 1818);
    assert_eq!(report["job_id"]["bytes"], job_id.len());
    assert_eq!(report["job_id"]["fnv1a"].as_u64().unwrap(), fnv1a(job_id));
    assert_eq!(report["access_code"]["bytes"], access_code.len());
    assert_eq!(
        report["access_code"]["fnv1a"].as_u64().unwrap(),
        fnv1a(access_code)
    );
    assert_eq!(report["link_code"]["bytes"], link_code.len());
    assert_eq!(
        report["link_code"]["fnv1a"].as_u64().unwrap(),
        fnv1a(link_code)
    );
    for secret in [access_code, link_code, job_id] {
        assert!(!report_text.contains(secret), "report leaked {secret}");
        assert!(
            !String::from_utf8_lossy(&launch_out.stdout).contains(secret),
            "stdout leaked {secret}"
        );
    }
    assert!(wait_until(Duration::from_secs(5), || {
        std::fs::read_to_string(&alpha_log_path)
            .map(|text| {
                text.contains("[stub] launch place=1818 carried=[gameId,accessCode,linkCode]")
            })
            .unwrap_or(false)
    }));
    let alpha_log = std::fs::read_to_string(&alpha_log_path).unwrap();
    for secret in [access_code, link_code] {
        assert!(!alpha_log.contains(secret), "worker log leaked {secret}");
    }

    // start: stopped instance restarts with retries reset; already-running
    // and unknown names fail clearly.
    assert_eq!(
        cli_json(&["--root", &root_s, "shutdown", "alpha"])["status"],
        "ok"
    );
    assert!(wait_until(Duration::from_secs(5), || {
        let (summary, _) = instance_status(&run, "alpha");
        summary.state == "stopped" && pid_gone(alpha_pid)
    }));
    let restart_alpha = cli_json(&["--root", &root_s, "start", "alpha"]);
    assert_eq!(restart_alpha["status"], "ok");
    assert!(restart_alpha["message"]
        .as_str()
        .unwrap()
        .contains("started"));
    let instances = run.wait_for_running(&["alpha"], Duration::from_secs(8));
    let alpha_pid2 = instances
        .iter()
        .find(|i| i.name == "alpha")
        .unwrap()
        .pid
        .unwrap();
    assert_ne!(alpha_pid2, alpha_pid);
    let (alpha_summary, _) = instance_status(&run, "alpha");
    assert_eq!(alpha_summary.restarts, 0);

    let already = cli(&["--root", &root_s, "--json", "start", "beta"]);
    assert_eq!(already.status.code(), Some(1));
    let already_json: Value = serde_json::from_slice(&already.stdout).unwrap();
    assert_eq!(already_json["status"], "error");
    assert!(already_json["message"]
        .as_str()
        .unwrap()
        .contains("already running"));
    let unknown_start = cli(&["--root", &root_s, "--json", "start", "missing"]);
    assert_eq!(unknown_start.status.code(), Some(1));
    assert!(String::from_utf8_lossy(&unknown_start.stdout).contains("unknown instance"));
    let (beta_summary, _) = instance_status(&run, "beta");
    assert_eq!(beta_summary.pid, Some(beta_pid));

    // restart: clean IPC shutdown then respawn one worker; sibling untouched.
    let restart_out = cli_json(&["--root", &root_s, "restart", "alpha"]);
    assert_eq!(restart_out["status"], "ok");
    assert!(restart_out["message"]
        .as_str()
        .unwrap()
        .contains("restarted"));
    assert!(wait_until(Duration::from_secs(8), || {
        let (summary, _) = instance_status(&run, "alpha");
        summary.state == "running"
            && summary.pid.is_some_and(|pid| pid != alpha_pid2)
            && pid_gone(alpha_pid2)
    }));
    let (beta_summary, _) = instance_status(&run, "beta");
    assert_eq!(beta_summary.pid, Some(beta_pid));
    assert_eq!(beta_summary.state, "running");
    let alpha_log = std::fs::read_to_string(&alpha_log_path).unwrap();
    assert!(
        alpha_log.contains("shutdown requested via control socket"),
        "{alpha_log}"
    );

    // Hot add: validate and start gamma with isolated paths/secrets redacted.
    let gamma_path = dir.path.join("gamma.json");
    let gamma_proxy = "http://user-g:secret-gamma@proxy-g.example:8080";
    write_manifest(
        &gamma_path,
        &json!({
            "name": "gamma",
            "args": ["--report", root.join("gamma/env-report.json").to_string_lossy()],
            "proxy": gamma_proxy,
            "cookie_env": "ROBLOX_COOKIE",
            "device_profile": "pixel-7a",
            "restart": "never",
            "backoff_ms": 20,
            "max_backoff_ms": 100,
            "flags": { "DFIntTaskSchedulerTargetFps": "7" }
        }),
    );
    let (alpha_before, _) = instance_status(&run, "alpha");
    let alpha_before_pid = alpha_before.pid.unwrap();
    let add_out = cli(&[
        "--root",
        &root_s,
        "--json",
        "add",
        "--config",
        gamma_path.to_str().unwrap(),
    ]);
    assert!(
        add_out.status.success(),
        "add failed: {}",
        String::from_utf8_lossy(&add_out.stderr)
    );
    let add_text = String::from_utf8_lossy(&add_out.stdout);
    let add_json: Value = serde_json::from_str(&add_text).unwrap();
    assert_eq!(add_json["status"], "ok");
    assert!(add_json["message"].as_str().unwrap().contains("added"));
    for secret in ["secret-gamma", "user-g", "cookie-super-secret"] {
        assert!(!add_text.contains(secret), "add output leaked {secret}");
    }
    let instances = run.wait_for_running(&["alpha", "gamma"], Duration::from_secs(8));
    let gamma_pid = instances
        .iter()
        .find(|i| i.name == "gamma")
        .unwrap()
        .pid
        .unwrap();
    assert_eq!(
        instances.iter().find(|i| i.name == "alpha").unwrap().pid,
        Some(alpha_before_pid)
    );
    assert_eq!(
        cli_json(&["--root", &root_s, "set-mode", "gamma", "cpu-render"])["response"]["status"],
        "ok"
    );
    let (_, gamma_worker) = instance_status(&run, "gamma");
    assert!(matches!(
        gamma_worker,
        Some(ControlResponse::Status {
            mode: GraphicsMode::CpuRender,
            ..
        })
    ));
    assert_eq!(mode_of(&root.join("gamma")), 0o700);
    assert_eq!(mode_of(&root.join("gamma/flags.json")), 0o600);
    let flags: Value =
        serde_json::from_str(&std::fs::read_to_string(root.join("gamma/flags.json")).unwrap())
            .unwrap();
    assert_eq!(flags["DFIntTaskSchedulerTargetFps"], "7");
    let gamma_report: Value =
        serde_json::from_str(&std::fs::read_to_string(root.join("gamma/env-report.json")).unwrap())
            .unwrap();
    assert_eq!(gamma_report["device_profile"], "pixel-7a");
    assert_eq!(gamma_report["profile"], "gamma");
    let gamma_log = std::fs::read_to_string(root.join("gamma/worker.log")).unwrap();
    assert!(gamma_log.contains("proxy_url=[REDACTED]"), "{gamma_log}");
    for secret in ["secret-gamma", "user-g", "cookie-super-secret"] {
        assert!(!gamma_log.contains(secret), "gamma log leaked {secret}");
        assert!(!run.stdout().contains(secret), "stdout leaked {secret}");
        assert!(!run.stderr().contains(secret), "stderr leaked {secret}");
    }

    // Duplicate and invalid add configs are rejected without disturbing others.
    let dup_add = cli(&[
        "--root",
        &root_s,
        "--json",
        "add",
        "--config",
        gamma_path.to_str().unwrap(),
    ]);
    assert_eq!(dup_add.status.code(), Some(1));
    let dup_json: Value = serde_json::from_slice(&dup_add.stdout).unwrap();
    assert_eq!(dup_json["status"], "error");
    assert!(dup_json["message"]
        .as_str()
        .unwrap()
        .contains("duplicate instance name"));
    let bad_profile_path = dir.path.join("bad-profile.json");
    write_manifest(
        &bad_profile_path,
        &json!({ "name": "delta", "device_profile": "cordial-pc" }),
    );
    let bad_profile = cli(&["add", "--config", bad_profile_path.to_str().unwrap()]);
    assert_ne!(bad_profile.status.code(), Some(0));
    assert!(String::from_utf8_lossy(&bad_profile.stderr).contains("unknown device_profile"));
    let bad_args_path = dir.path.join("bad-args.json");
    write_manifest(
        &bad_args_path,
        &json!({ "name": "delta", "args": ["--profile", "beta"] }),
    );
    let bad_args = cli(&["add", "--config", bad_args_path.to_str().unwrap()]);
    assert_ne!(bad_args.status.code(), Some(0));
    assert!(String::from_utf8_lossy(&bad_args.stderr).contains("supervisor-managed --profile"));
    assert!(!root.join("delta").exists());
    let (gamma_summary, _) = instance_status(&run, "gamma");
    assert_eq!(gamma_summary.pid, Some(gamma_pid));
    assert_eq!(gamma_summary.state, "running");

    // Hot remove: beta stops cleanly and is dropped from the supervisor, but
    // its persistent profile files survive.
    let beta_dir = root.join("beta");
    std::fs::create_dir_all(beta_dir.join("screenshots")).unwrap();
    std::fs::write(beta_dir.join("device-profile"), "pixel-7a\n").unwrap();
    std::fs::write(beta_dir.join("cookies.db"), "cookie-jar").unwrap();
    std::fs::write(beta_dir.join("data/session.dat"), "session-state").unwrap();
    std::fs::write(beta_dir.join("screenshots/shot.png"), "png").unwrap();
    let remove_out = cli_json(&["--root", &root_s, "remove", "beta"]);
    assert_eq!(remove_out["status"], "ok");
    assert!(wait_until(Duration::from_secs(5), || pid_gone(beta_pid)));
    assert!(
        beta_dir.is_dir(),
        "remove must preserve the profile directory"
    );
    assert_eq!(
        std::fs::read_to_string(beta_dir.join("device-profile")).unwrap(),
        "pixel-7a\n"
    );
    assert_eq!(
        std::fs::read_to_string(beta_dir.join("cookies.db")).unwrap(),
        "cookie-jar"
    );
    assert_eq!(
        std::fs::read_to_string(beta_dir.join("data/session.dat")).unwrap(),
        "session-state"
    );
    assert_eq!(
        std::fs::read_to_string(beta_dir.join("screenshots/shot.png")).unwrap(),
        "png"
    );
    assert!(beta_dir.join("worker.log").exists());
    assert!(!beta_dir.join("control.sock").exists());
    let names: Vec<String> = list_instances(&run)
        .into_iter()
        .map(|inst| inst.name)
        .collect();
    assert_eq!(names, vec!["alpha".to_string(), "gamma".to_string()]);
    let (alpha_after, _) = instance_status(&run, "alpha");
    assert_eq!(alpha_after.pid, Some(alpha_before_pid));
    assert_eq!(alpha_after.state, "running");
    let (gamma_after, _) = instance_status(&run, "gamma");
    assert_eq!(gamma_after.pid, Some(gamma_pid));
    assert_eq!(gamma_after.state, "running");
    let remove_missing = cli(&["--root", &root_s, "--json", "remove", "missing"]);
    assert_eq!(remove_missing.status.code(), Some(1));
    assert!(String::from_utf8_lossy(&remove_missing.stdout).contains("unknown instance"));

    for secret in [
        "secret-alpha",
        "secret-gamma",
        "cookie-super-secret",
        access_code,
        link_code,
        secret_text,
    ] {
        assert!(
            !run.stdout().contains(secret),
            "supervisor stdout leaked {secret}"
        );
        assert!(
            !run.stderr().contains(secret),
            "supervisor stderr leaked {secret}"
        );
    }

    let status = run.stop_all();
    assert_eq!(status.code(), Some(0));
}

#[test]
fn slow_restart_and_remove_keep_sibling_admin_responsive() {
    let dir = TestDir::new("slow-stop");
    let root = dir.path.join("root");
    let manifest_path = dir.path.join("manifest.json");
    write_manifest(
        &manifest_path,
        &json!({
            "worker": { "program": stub_bin().to_string_lossy() },
            "instances": [
                {
                    "name": "slow_restart",
                    "args": ["--stop-delay-ms", "1500"],
                    "restart": "never"
                },
                {
                    "name": "slow_remove",
                    "args": ["--stop-delay-ms", "1500"],
                    "restart": "never"
                },
                { "name": "sibling", "restart": "never" }
            ]
        }),
    );
    let run = SupervisorRun::start(&dir, &root, &manifest_path, &[], 5000);
    let instances = run.wait_for_running(
        &["slow_restart", "slow_remove", "sibling"],
        Duration::from_secs(8),
    );
    let pid_of = |name: &str| {
        instances
            .iter()
            .find(|i| i.name == name)
            .unwrap()
            .pid
            .unwrap()
    };
    let slow_restart_pid = pid_of("slow_restart");
    let slow_remove_pid = pid_of("slow_remove");
    let sibling_pid = pid_of("sibling");

    // A slow restart must not stall sibling admin traffic.
    let (tx, rx) = std::sync::mpsc::channel();
    let admin_socket = run.admin_socket.clone();
    let restart_thread = std::thread::spawn(move || {
        let response = send_admin(
            &admin_socket,
            &AdminRequest::Restart {
                name: "slow_restart".into(),
            },
        );
        let _ = tx.send(response);
    });
    let restart_log = root.join("slow_restart/worker.log");
    assert!(
        wait_until(Duration::from_secs(8), || {
            std::fs::read_to_string(&restart_log)
                .map(|text| text.contains("shutdown requested via control socket"))
                .unwrap_or(false)
        }),
        "restart never reached worker shutdown; stderr:\n{}",
        run.stderr()
    );
    assert!(matches!(
        rx.try_recv(),
        Err(std::sync::mpsc::TryRecvError::Empty)
    ));
    let concurrent_restart = run
        .admin(&AdminRequest::Restart {
            name: "slow_restart".into(),
        })
        .unwrap();
    assert!(
        matches!(concurrent_restart, AdminResponse::Error { ref message } if message.contains("pending")),
        "{concurrent_restart:?}"
    );
    let concurrent_start = run
        .admin(&AdminRequest::Start {
            name: "slow_restart".into(),
        })
        .unwrap();
    assert!(
        matches!(concurrent_start, AdminResponse::Error { ref message } if message.contains("pending")),
        "{concurrent_start:?}"
    );
    let concurrent_remove = run
        .admin(&AdminRequest::Remove {
            name: "slow_restart".into(),
        })
        .unwrap();
    assert!(
        matches!(concurrent_remove, AdminResponse::Error { ref message } if message.contains("pending")),
        "{concurrent_remove:?}"
    );
    let started = Instant::now();
    let list = run.admin(&AdminRequest::List).unwrap();
    let status = run
        .admin(&AdminRequest::Status {
            name: "sibling".into(),
        })
        .unwrap();
    let elapsed = started.elapsed();
    assert!(matches!(list, AdminResponse::List { .. }), "{list:?}");
    assert!(
        matches!(
            status,
            AdminResponse::Status {
                worker: Some(ControlResponse::Status { .. }),
                ..
            }
        ),
        "{status:?}"
    );
    assert!(
        elapsed < Duration::from_millis(1000),
        "sibling admin blocked for {elapsed:?} during slow restart"
    );
    let restart_response = rx
        .recv_timeout(Duration::from_secs(8))
        .expect("restart reply")
        .unwrap();
    restart_thread.join().unwrap();
    assert!(
        matches!(restart_response, AdminResponse::Ok { ref message, .. } if message.contains("restarted")),
        "{restart_response:?}"
    );
    assert!(wait_until(Duration::from_secs(8), || {
        let (summary, _) = instance_status(&run, "slow_restart");
        summary.state == "running"
            && summary.pid.is_some_and(|pid| pid != slow_restart_pid)
            && pid_gone(slow_restart_pid)
    }));
    let (sibling_after, _) = instance_status(&run, "sibling");
    assert_eq!(sibling_after.pid, Some(sibling_pid));
    assert_eq!(sibling_after.state, "running");

    // A slow remove must not stall sibling admin traffic either.
    let (tx, rx) = std::sync::mpsc::channel();
    let admin_socket = run.admin_socket.clone();
    let remove_thread = std::thread::spawn(move || {
        let response = send_admin(
            &admin_socket,
            &AdminRequest::Remove {
                name: "slow_remove".into(),
            },
        );
        let _ = tx.send(response);
    });
    let remove_log = root.join("slow_remove/worker.log");
    assert!(
        wait_until(Duration::from_secs(8), || {
            std::fs::read_to_string(&remove_log)
                .map(|text| text.contains("shutdown requested via control socket"))
                .unwrap_or(false)
        }),
        "remove never reached worker shutdown; stderr:\n{}",
        run.stderr()
    );
    assert!(matches!(
        rx.try_recv(),
        Err(std::sync::mpsc::TryRecvError::Empty)
    ));
    let concurrent_remove = run
        .admin(&AdminRequest::Remove {
            name: "slow_remove".into(),
        })
        .unwrap();
    assert!(
        matches!(concurrent_remove, AdminResponse::Error { ref message } if message.contains("pending")),
        "{concurrent_remove:?}"
    );
    let started = Instant::now();
    let list = run.admin(&AdminRequest::List).unwrap();
    let status = run
        .admin(&AdminRequest::Status {
            name: "sibling".into(),
        })
        .unwrap();
    let elapsed = started.elapsed();
    assert!(matches!(list, AdminResponse::List { .. }), "{list:?}");
    assert!(
        matches!(
            status,
            AdminResponse::Status {
                worker: Some(ControlResponse::Status { .. }),
                ..
            }
        ),
        "{status:?}"
    );
    assert!(
        elapsed < Duration::from_millis(1000),
        "sibling admin blocked for {elapsed:?} during slow remove"
    );
    let remove_response = rx
        .recv_timeout(Duration::from_secs(8))
        .expect("remove reply")
        .unwrap();
    remove_thread.join().unwrap();
    assert!(
        matches!(remove_response, AdminResponse::Ok { ref message, .. } if message.contains("removed")),
        "{remove_response:?}"
    );
    assert!(wait_until(Duration::from_secs(5), || {
        pid_gone(slow_remove_pid)
    }));
    let names: Vec<String> = list_instances(&run)
        .into_iter()
        .map(|inst| inst.name)
        .collect();
    assert_eq!(
        names,
        vec!["slow_restart".to_string(), "sibling".to_string()]
    );
    assert!(root.join("slow_remove").is_dir());
    let (sibling_after, _) = instance_status(&run, "sibling");
    assert_eq!(sibling_after.pid, Some(sibling_pid));
    let status = run.stop_all();
    assert_eq!(status.code(), Some(0));
}

#[test]
fn remove_preserves_profile_data_and_failed_add_rolls_back_safely() {
    let dir = TestDir::new("remove-add");
    let root = dir.path.join("root");
    let root_s = root.to_str().unwrap().to_string();
    let worker_link = dir.path.join("worker-bin");
    std::os::unix::fs::symlink(stub_bin(), &worker_link).unwrap();
    let manifest_path = dir.path.join("manifest.json");
    write_manifest(
        &manifest_path,
        &json!({
            "worker": { "program": worker_link.to_string_lossy() },
            "instances": [
                { "name": "keep", "restart": "never" },
                { "name": "gone", "args": ["--no-control"], "restart": "never" }
            ]
        }),
    );
    let run = SupervisorRun::start(&dir, &root, &manifest_path, &[], 1000);
    let keep_instances = run.wait_for_running(&["keep"], Duration::from_secs(8));
    let keep_pid = keep_instances
        .iter()
        .find(|i| i.name == "keep")
        .unwrap()
        .pid
        .unwrap();
    assert!(wait_until(Duration::from_secs(5), || {
        list_instances(&run)
            .iter()
            .find(|i| i.name == "gone")
            .is_some_and(|i| i.state == "running" && i.pid.is_some())
    }));
    let gone_pid = list_instances(&run)
        .iter()
        .find(|i| i.name == "gone")
        .unwrap()
        .pid
        .unwrap();

    let gone_dir = root.join("gone");
    std::fs::create_dir_all(gone_dir.join("screenshots")).unwrap();
    std::fs::create_dir_all(gone_dir.join("data")).unwrap();
    std::fs::write(gone_dir.join("device-profile"), "pixel-7a\n").unwrap();
    std::fs::write(gone_dir.join("cookies.db"), "cookie-jar").unwrap();
    std::fs::write(gone_dir.join("data/session.dat"), "session-state").unwrap();
    std::fs::write(gone_dir.join("screenshots/shot.png"), "png").unwrap();
    // Stale socket-like file left behind by a worker that never bound it.
    std::fs::write(gone_dir.join("control.sock"), "stale").unwrap();

    let remove_out = cli_json(&["--root", &root_s, "remove", "gone"]);
    assert_eq!(remove_out["status"], "ok");
    assert!(wait_until(Duration::from_secs(5), || pid_gone(gone_pid)));
    assert!(
        gone_dir.is_dir(),
        "remove must preserve the profile directory"
    );
    assert_eq!(
        std::fs::read_to_string(gone_dir.join("device-profile")).unwrap(),
        "pixel-7a\n"
    );
    assert_eq!(
        std::fs::read_to_string(gone_dir.join("cookies.db")).unwrap(),
        "cookie-jar"
    );
    assert_eq!(
        std::fs::read_to_string(gone_dir.join("data/session.dat")).unwrap(),
        "session-state"
    );
    assert_eq!(
        std::fs::read_to_string(gone_dir.join("screenshots/shot.png")).unwrap(),
        "png"
    );
    assert!(gone_dir.join("worker.log").exists());
    assert!(
        !gone_dir.join("control.sock").exists(),
        "stale control.sock should be cleaned up"
    );
    let (keep_summary, keep_worker) = instance_status(&run, "keep");
    assert_eq!(keep_summary.pid, Some(keep_pid));
    assert_eq!(keep_summary.state, "running");
    assert!(matches!(keep_worker, Some(ControlResponse::Status { .. })));

    // A pre-existing profile directory must survive a failed hot add.
    let delta_dir = root.join("delta");
    std::fs::create_dir_all(delta_dir.join("data")).unwrap();
    std::fs::write(delta_dir.join("device-profile"), "galaxy-s23\n").unwrap();
    std::fs::write(delta_dir.join("data/cookies.db"), "keep-me").unwrap();
    let delta_cfg = dir.path.join("delta.json");
    write_manifest(&delta_cfg, &json!({ "name": "delta", "restart": "never" }));
    // Break future spawns without disturbing already-running workers.
    std::fs::remove_file(&worker_link).unwrap();
    let add_existing = cli(&[
        "--root",
        &root_s,
        "--json",
        "add",
        "--config",
        delta_cfg.to_str().unwrap(),
    ]);
    assert_eq!(add_existing.status.code(), Some(1));
    let add_existing_json: Value = serde_json::from_slice(&add_existing.stdout).unwrap();
    assert_eq!(add_existing_json["status"], "error");
    assert!(
        add_existing_json["message"]
            .as_str()
            .unwrap()
            .contains("failed to start"),
        "{add_existing_json}"
    );
    assert!(delta_dir.is_dir(), "failed add deleted pre-existing dir");
    assert_eq!(
        std::fs::read_to_string(delta_dir.join("device-profile")).unwrap(),
        "galaxy-s23\n"
    );
    assert_eq!(
        std::fs::read_to_string(delta_dir.join("data/cookies.db")).unwrap(),
        "keep-me"
    );
    assert!(
        !list_instances(&run).iter().any(|i| i.name == "delta"),
        "failed add stayed in instance list"
    );

    // A failed add for a brand-new name still rolls back the directory it made.
    let epsilon_cfg = dir.path.join("epsilon.json");
    write_manifest(
        &epsilon_cfg,
        &json!({ "name": "epsilon", "restart": "never" }),
    );
    let add_new = cli(&[
        "--root",
        &root_s,
        "--json",
        "add",
        "--config",
        epsilon_cfg.to_str().unwrap(),
    ]);
    assert_eq!(add_new.status.code(), Some(1));
    assert!(!root.join("epsilon").exists());

    let status = run.stop_all();
    assert_eq!(status.code(), Some(0));
}

#[test]
fn sigterm_clean_stop_propagates_and_overrides_always_without_orphans() {
    let dir = TestDir::new("sigterm");
    let root = dir.path.join("root");
    let manifest_path = dir.path.join("manifest.json");
    write_manifest(
        &manifest_path,
        &json!({
            "worker": { "program": stub_bin().to_string_lossy() },
            "instances": [
                {
                    "name": "always_ipc",
                    "restart": "always",
                    "max_retries": 5,
                    "backoff_ms": 20,
                    "max_backoff_ms": 100
                },
                {
                    "name": "always_sigterm",
                    "args": ["--no-control"],
                    "restart": "always",
                    "max_retries": 5,
                    "backoff_ms": 20,
                    "max_backoff_ms": 100
                }
            ]
        }),
    );
    let mut run = SupervisorRun::start(&dir, &root, &manifest_path, &[], 1000);
    let instances = run.wait_for_running(&["always_ipc"], Duration::from_secs(8));
    let ipc_pid = instances
        .iter()
        .find(|i| i.name == "always_ipc")
        .unwrap()
        .pid
        .unwrap();
    // The second instance has no control socket, so wait for it separately.
    assert!(wait_until(Duration::from_secs(5), || {
        list_instances(&run)
            .iter()
            .find(|i| i.name == "always_sigterm")
            .is_some_and(|i| i.state == "running" && i.pid.is_some())
    }));
    let sigterm_pid = list_instances(&run)
        .iter()
        .find(|i| i.name == "always_sigterm")
        .unwrap()
        .pid
        .unwrap();

    run.signal(Signal::SIGTERM);
    let status = run.wait_exit(Duration::from_secs(8));
    assert_eq!(status.code(), Some(0), "stderr: {}", run.stderr());
    assert_eq!(status.signal(), None);
    assert!(!run.admin_socket.exists());
    assert!(wait_until(Duration::from_secs(5), || {
        pid_gone(ipc_pid) && pid_gone(sigterm_pid)
    }));
    let ipc_log = std::fs::read_to_string(root.join("always_ipc/worker.log")).unwrap();
    let sigterm_log = std::fs::read_to_string(root.join("always_sigterm/worker.log")).unwrap();
    assert_eq!(ipc_log.matches("started run=").count(), 1, "{ipc_log}");
    assert_eq!(
        sigterm_log.matches("started run=").count(),
        1,
        "{sigterm_log}"
    );
    assert!(
        ipc_log.contains("shutdown requested via control socket"),
        "{ipc_log}"
    );
    assert!(sigterm_log.contains("sent SIGTERM"), "{sigterm_log}");
}
