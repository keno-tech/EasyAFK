//! Command-line entry point for the headless worker.
//!
//! No arguments (and `--smoke`) keep the Phase 0/1A/1B offline smoke check
//! that CI runs. `fetch-apk` downloads, pins and extracts an APK. Any other
//! invocation is engine boot with the flags below.

use crate::deeplink::JoinUrl;
use crate::graphics::{self, DrawSkip, GraphicsConfig, LlvmpipeThreads, MallocArenaMax};
use crate::sha256::Sha256Hash;
use tonic_core::ipc::GraphicsMode;

pub const USAGE: &str = "\
usage:
  tonic-runtime [--smoke]
  tonic-runtime fetch-apk [--apk-url <https-url>] [--sha256 <sha256:hex>] [--dest <dir>]
  tonic-runtime audit-apk <path> [--json]
  tonic-runtime verify-screenshot --socket <path>
  tonic-runtime --lib-dir <dir> [engine options]

audit-apk inspects an APK, XAPK, split-APK directory, extracted lib_dir, or
libroblox.so offline (zero cookies/network), checking ELF arch, PT_LOAD
alignment, DT_RELR, aarch64 PT_TLS headroom, symtab unprovidable imports, and
Required/Optional Roblox JNI hooks. Exit status is non-zero on failure;
--json prints the structured report.

engine options:
  --apk <path>                 APK to serve assets from (extracted to cache)
  --lib-dir <dir>              directory holding the extracted libroblox.so
  --profile <name>             profile directory name (default: default)
  --device-profile <id>        Android device profile: pixel-8 (default), pixel-7a,
                               galaxy-s23, galaxy-tab-s9, oneplus-11
  --control-socket <path>      Unix control socket (default: <profile>/control.sock)
  --join-url <url>             roblox:// or roblox-player:// link to deliver
  --cookie-stdin               read one session value from a private pipe\n  --cookie-env <VAR>           environment variable holding .ROBLOSECURITY
  --graphics-mode <mode>       minimal | cpu-render (default: minimal)
      minimal is strictly offscreen/surfaceless. cpu-render uses Mesa
      llvmpipe in an X11/Wayland window when DISPLAY or WAYLAND_DISPLAY is
      available, otherwise offscreen with screenshot readback. LIBGL_ALWAYS_SOFTWARE=1
      is forced in every mode; no GPU is used.
  --fps <N>                    target FPS for native pacing, 1..=240 (default: 5)
  --viewport <WxH>             virtual viewport reported to the engine (default: 1280x720)
  --render-size <WxH>          explicit render target (default: 64x64 minimal, viewport cpu-render)
  --render-scale <S>           downscale render target from viewport, 0.05..=1.0
  --skip-swaps                 skip eglSwapBuffers (default in minimal)
  --no-skip-swaps              perform eglSwapBuffers (default in cpu-render)
  --skip-draws <mode>          off | all | every-n (default: all boot-deferred in
                               minimal, off in cpu-render)
  --draw-skip <N>              keep one draw call in every N; 1 = off (overrides
                               the default)
  --llvmpipe-threads <N|auto>  Mesa llvmpipe LP_NUM_THREADS, 1..=64 (default: 1 in
                               minimal unless LP_NUM_THREADS is set; auto in cpu-render;
                               explicit auto clears LP_NUM_THREADS)
  --malloc-arena-max <N|auto>  glibc malloc arena cap, 1..=64 (default: 2 in minimal
                               unless MALLOC_ARENA_MAX is set; auto in cpu-render;
                               explicit auto resets glibc to its automatic arena policy)
  --metrics-interval <secs>    periodic [perf] log interval; 0 = exit summary only (default: 0)
  --perf-threads               opt-in per-thread CPU, memory, and asset [perf] breakdown
                               at exit and on metric intervals (default: off)
  --run <secs>                 seconds to pump ALooper after handover (default: 15)
  --host-libc                  resolve libc from the host (diagnostic only)
  --report-unimplemented       print stub and unimplemented-gap reports on exit

control socket operations:
  Status, Launch (place_id plus optional job_id/access_code/link_code published
  as Game.launch gameId/accessCode/linkCode), Leave, SetMode (live minimal <->
  offscreen cpu-render where the current EGL display allows; an active OS
  window refuses minimal and asks for a restart), Screenshot (cpu-render only;
  PNG saved owner-only under <profile>/screenshots/), SendKey, SendMouse,
  SendText (queued for the looper/display pump thread; text and codes are
  never logged), Shutdown.
  verify-screenshot --socket <path> sends ControlRequest::Screenshot, checks
  the PNG signature, IHDR dimensions, byte count and that its pixels are not
  all identical or zero, prints sanitized stats, and deletes the file.
";

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FetchApkOptions {
    pub apk_url: Option<String>,
    pub sha256: Option<Sha256Hash>,
    pub dest: Option<std::path::PathBuf>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EngineOptions {
    pub apk: Option<std::path::PathBuf>,
    pub lib_dir: std::path::PathBuf,
    pub profile: String,
    pub device_profile: Option<String>,
    pub control_socket: Option<std::path::PathBuf>,
    pub join_url: Option<JoinUrl>,
    pub cookie_env: Option<String>,
    pub cookie_stdin: bool,
    pub graphics: GraphicsConfig,
    pub metrics_interval: u64,
    pub perf_threads: bool,
    pub run_seconds: u64,
    pub host_libc: bool,
    pub report_unimplemented: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Command {
    Smoke,
    FetchApk(FetchApkOptions),
    AuditApk {
        path: std::path::PathBuf,
        json: bool,
    },
    VerifyScreenshot {
        socket: std::path::PathBuf,
    },
    Engine(EngineOptions),
    Help,
}

type ArgIter<'a> = std::iter::Peekable<std::iter::Cloned<std::slice::Iter<'a, String>>>;

fn value(args: &mut ArgIter<'_>, flag: &str) -> Result<String, String> {
    args.next().ok_or_else(|| format!("{flag} needs a value"))
}

pub fn parse_args(args: &[String]) -> Result<Command, String> {
    let mut iter = args.iter().cloned().peekable();
    let Some(first) = iter.next() else {
        return Ok(Command::Smoke);
    };
    match first.as_str() {
        "--smoke" => {
            if iter.next().is_some() {
                return Err("--smoke takes no arguments".into());
            }
            Ok(Command::Smoke)
        }
        "-h" | "--help" => Ok(Command::Help),
        "fetch-apk" => parse_fetch(&mut iter),
        "audit-apk" => parse_audit_apk(&mut iter),
        "verify-screenshot" => parse_verify_screenshot(&mut iter),
        _ => parse_engine(first, &mut iter),
    }
}

fn parse_audit_apk(iter: &mut ArgIter<'_>) -> Result<Command, String> {
    let mut path = None;
    let mut json = false;
    for arg in iter.by_ref() {
        match arg.as_str() {
            "--json" => json = true,
            "-h" | "--help" => return Ok(Command::Help),
            other if other.starts_with('-') => {
                return Err(format!("unrecognised audit-apk argument: {other}"))
            }
            other => {
                if path.is_some() {
                    return Err(format!("audit-apk takes one path, got extra {other}"));
                }
                path = Some(std::path::PathBuf::from(other));
            }
        }
    }
    let path = path.ok_or("audit-apk needs a path")?;
    Ok(Command::AuditApk { path, json })
}

fn parse_verify_screenshot(iter: &mut ArgIter<'_>) -> Result<Command, String> {
    let mut socket = None;
    while let Some(arg) = iter.next() {
        match arg.as_str() {
            "--socket" => {
                let raw = value(iter, "--socket")?;
                if raw.is_empty() {
                    return Err("--socket needs a path".into());
                }
                socket = Some(std::path::PathBuf::from(raw));
            }
            "-h" | "--help" => return Ok(Command::Help),
            other => return Err(format!("unrecognised verify-screenshot argument: {other}")),
        }
    }
    let socket = socket.ok_or("--socket is required")?;
    Ok(Command::VerifyScreenshot { socket })
}

fn parse_fetch(iter: &mut ArgIter<'_>) -> Result<Command, String> {
    let mut opt = FetchApkOptions {
        apk_url: None,
        sha256: None,
        dest: None,
    };
    while let Some(arg) = iter.next() {
        match arg.as_str() {
            "--apk-url" => opt.apk_url = Some(value(iter, "--apk-url")?),
            "--sha256" => {
                let raw = value(iter, "--sha256")?;
                opt.sha256 = Some(Sha256Hash::parse(&raw)?);
            }
            "--dest" => opt.dest = Some(std::path::PathBuf::from(value(iter, "--dest")?)),
            "-h" | "--help" => return Ok(Command::Help),
            other => return Err(format!("unrecognised fetch-apk argument: {other}")),
        }
    }
    Ok(Command::FetchApk(opt))
}

fn parse_engine(first: String, iter: &mut ArgIter<'_>) -> Result<Command, String> {
    let mut apk = None;
    let mut lib_dir = None;
    let mut profile = crate::profile::DEFAULT_NAME.to_string();
    let mut device_profile = None;
    let mut control_socket = None;
    let mut join_url = None;
    let mut cookie_env = None;
    let mut cookie_stdin = false;
    let mut graphics_mode = GraphicsMode::Minimal;
    let mut fps = graphics::DEFAULT_FPS;
    let mut viewport = (
        graphics::DEFAULT_VIRTUAL_WIDTH,
        graphics::DEFAULT_VIRTUAL_HEIGHT,
    );
    let mut render_size = None;
    let mut render_scale = None;
    let mut skip_swaps = None;
    let mut draw_skip: Option<DrawSkip> = None;
    let mut skip_draws_flag = false;
    let mut draw_skip_flag = false;
    let mut llvmpipe_threads: Option<LlvmpipeThreads> = None;
    let mut malloc_arena_max: Option<MallocArenaMax> = None;
    let mut metrics_interval = 0u64;
    let mut perf_threads = false;
    let mut run_seconds = 15u64;
    let mut host_libc = false;
    let mut report_unimplemented = false;

    let mut pending: Option<String> = Some(first);
    loop {
        let arg = match pending.take() {
            Some(a) => a,
            None => match iter.next() {
                Some(a) => a,
                None => break,
            },
        };
        match arg.as_str() {
            "--apk" => apk = Some(std::path::PathBuf::from(value(iter, "--apk")?)),
            "--lib-dir" => lib_dir = Some(std::path::PathBuf::from(value(iter, "--lib-dir")?)),
            "--profile" => {
                let name = value(iter, "--profile")?;
                if !crate::profile::is_valid_name(&name) {
                    return Err(format!("--profile {name:?} is not a valid profile name"));
                }
                profile = name;
            }
            "--device-profile" => {
                let id = value(iter, "--device-profile")?;
                if tonic_core::device_profile::get(&id).is_none() {
                    return Err(format!(
                        "--device-profile {id:?} is not a device profile; known: {}",
                        tonic_core::device_profile::id_list()
                    ));
                }
                device_profile = Some(id);
            }
            "--control-socket" => {
                let raw = value(iter, "--control-socket")?;
                if raw.is_empty() {
                    return Err("--control-socket needs a path".into());
                }
                control_socket = Some(std::path::PathBuf::from(raw));
            }
            "--join-url" => {
                let raw = value(iter, "--join-url")?;
                join_url = Some(crate::deeplink::validate(&raw)?);
            }
            "--cookie-stdin" => cookie_stdin = true,
            "--cookie-env" => {
                let var = value(iter, "--cookie-env")?;
                if var.is_empty() || var.contains('=') {
                    return Err("--cookie-env needs an environment variable name".into());
                }
                cookie_env = Some(var);
            }
            "--graphics-mode" => {
                let raw = value(iter, "--graphics-mode")?;
                graphics_mode = crate::graphics::parse_mode(&raw).ok_or_else(|| {
                    format!(
                        "--graphics-mode {raw:?} is not a graphics mode; known: minimal, cpu-render"
                    )
                })?;
            }
            "--fps" => {
                let raw = value(iter, "--fps")?;
                let n: u16 = raw
                    .parse()
                    .map_err(|_| "--fps wants a whole number".to_string())?;
                if !(graphics::MIN_FPS..=graphics::MAX_FPS).contains(&n) {
                    return Err(format!(
                        "--fps must be between {} and {}",
                        graphics::MIN_FPS,
                        graphics::MAX_FPS
                    ));
                }
                fps = n;
            }
            "--viewport" => {
                let raw = value(iter, "--viewport")?;
                viewport =
                    graphics::parse_dimensions(&raw).map_err(|e| format!("--viewport: {e}"))?;
            }
            "--render-size" => {
                let raw = value(iter, "--render-size")?;
                render_size = Some(
                    graphics::parse_dimensions(&raw).map_err(|e| format!("--render-size: {e}"))?,
                );
            }
            "--render-scale" => {
                let raw = value(iter, "--render-scale")?;
                let scale: f64 = raw
                    .trim()
                    .parse()
                    .map_err(|_| "--render-scale wants a number".to_string())?;
                if !scale.is_finite()
                    || !(graphics::MIN_RENDER_SCALE..=graphics::MAX_RENDER_SCALE).contains(&scale)
                {
                    return Err(format!(
                        "--render-scale must be between {} and {}",
                        graphics::MIN_RENDER_SCALE,
                        graphics::MAX_RENDER_SCALE
                    ));
                }
                render_scale = Some(scale);
            }
            "--skip-swaps" => skip_swaps = Some(true),
            "--no-skip-swaps" => skip_swaps = Some(false),
            "--skip-draws" => {
                if draw_skip_flag {
                    return Err("--skip-draws and --draw-skip cannot be combined".into());
                }
                let raw = value(iter, "--skip-draws")?;
                draw_skip = Some(DrawSkip::parse_skip_draws(&raw).ok_or_else(|| {
                    format!("--skip-draws {raw:?} must be off, all, or every-<N> (N=1 is off)")
                })?);
                skip_draws_flag = true;
            }
            "--draw-skip" => {
                if skip_draws_flag {
                    return Err("--skip-draws and --draw-skip cannot be combined".into());
                }
                let raw = value(iter, "--draw-skip")?;
                draw_skip = Some(DrawSkip::parse_draw_skip(&raw).ok_or_else(|| {
                    format!(
                        "--draw-skip {raw:?} must be 1 (off) or N >= 2 to keep one draw call in every N"
                    )
                })?);
                draw_skip_flag = true;
            }
            "--llvmpipe-threads" => {
                let raw = value(iter, "--llvmpipe-threads")?;
                llvmpipe_threads =
                    Some(LlvmpipeThreads::parse(&raw).ok_or_else(|| {
                        format!("--llvmpipe-threads {raw:?} must be 1..=64 or auto")
                    })?);
            }
            "--malloc-arena-max" => {
                let raw = value(iter, "--malloc-arena-max")?;
                malloc_arena_max =
                    Some(MallocArenaMax::parse(&raw).ok_or_else(|| {
                        format!("--malloc-arena-max {raw:?} must be 1..=64 or auto")
                    })?);
            }
            "--metrics-interval" => {
                let raw = value(iter, "--metrics-interval")?;
                metrics_interval = raw
                    .parse()
                    .map_err(|_| "--metrics-interval wants whole seconds".to_string())?;
            }
            "--perf-threads" => perf_threads = true,
            "--run" => {
                let raw = value(iter, "--run")?;
                run_seconds = raw
                    .parse()
                    .map_err(|_| "--run wants a number of seconds".to_string())?;
            }
            "--host-libc" => host_libc = true,
            "--report-unimplemented" => report_unimplemented = true,
            "-h" | "--help" => return Ok(Command::Help),
            other => return Err(format!("unrecognised argument: {other}")),
        }
    }
    if cookie_stdin && cookie_env.is_some() {
        return Err("choose one session input".into());
    }
    let lib_dir = lib_dir.ok_or("--lib-dir is required")?;
    let graphics = GraphicsConfig::resolve(
        graphics_mode,
        fps,
        viewport,
        render_size,
        render_scale,
        skip_swaps,
        draw_skip,
        llvmpipe_threads,
        malloc_arena_max,
    )?;
    Ok(Command::Engine(EngineOptions {
        apk,
        lib_dir,
        profile,
        device_profile,
        control_socket,
        join_url,
        cookie_env,
        cookie_stdin,
        graphics,
        metrics_interval,
        perf_threads,
        run_seconds,
        host_libc,
        report_unimplemented,
    }))
}

/// Run a command from already-collected arguments.
pub fn run(args: &[String]) -> i32 {
    match parse_args(args) {
        Ok(Command::Help) => {
            print!("{USAGE}");
            0
        }
        Ok(Command::Smoke) => {
            if let Err(err) = crate::bootstrap_smoke() {
                eprintln!("tonic-runtime bootstrap failed: {err}");
                return 1;
            }
            println!("tonic-runtime: phase-0 baseline ok");
            println!("tonic-runtime: phase-1a headless baseline ok");
            println!("tonic-runtime: phase-1b symbol routing + android framework baseline ok");
            0
        }
        Ok(Command::FetchApk(opt)) => match crate::engine::fetch_apk(&opt) {
            Ok(()) => 0,
            Err(err) => {
                eprintln!("fetch-apk failed: {err}");
                1
            }
        },
        Ok(Command::AuditApk { path, json }) => {
            let report = crate::audit::audit_path(&path);
            if json {
                match serde_json::to_string_pretty(&report.to_json()) {
                    Ok(text) => println!("{text}"),
                    Err(err) => {
                        eprintln!("[audit] could not encode JSON report: {err}");
                        return 1;
                    }
                }
            } else {
                report.print_human();
            }
            if report.ok() {
                0
            } else {
                1
            }
        }
        Ok(Command::VerifyScreenshot { socket }) => {
            match crate::control::verify_screenshot_socket(&socket) {
                Ok(stats) => {
                    println!(
                        "[live] screenshot verified: width={} height={} bytes={} pixels={} distinct_colors={} non_zero_pixels={}",
                        stats.width,
                        stats.height,
                        stats.bytes,
                        stats.pixels,
                        stats.distinct_colors,
                        stats.non_zero_pixels
                    );
                    0
                }
                Err(err) => {
                    eprintln!("[live] screenshot verification failed: {err}");
                    1
                }
            }
        }
        Ok(Command::Engine(opt)) => crate::engine::run(opt),
        Err(err) => {
            eprintln!("error: {err}\n");
            eprint!("{USAGE}");
            2
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn args(list: &[&str]) -> Vec<String> {
        list.iter().map(|s| (*s).to_string()).collect()
    }

    #[test]
    fn session_input_is_exclusive() {
        let opts = args(&["--lib-dir", "/lib", "--cookie-stdin"]);
        assert!(matches!(parse_args(&opts), Ok(Command::Engine(e)) if e.cookie_stdin));
        for flags in [
            ["--cookie-env", "TEST", "--cookie-stdin"],
            ["--cookie-stdin", "--cookie-env", "TEST"],
        ] {
            let mut both = args(&["--lib-dir", "/lib"]);
            both.extend(args(&flags));
            assert!(parse_args(&both).is_err());
        }
    }

    #[test]
    fn no_args_and_smoke_select_the_offline_smoke_check() {
        assert_eq!(parse_args(&[]).unwrap(), Command::Smoke);
        assert_eq!(parse_args(&args(&["--smoke"])).unwrap(), Command::Smoke);
        assert!(parse_args(&args(&["--smoke", "--run", "1"])).is_err());
    }

    #[test]
    fn engine_flags_parse_into_typed_options() {
        let parsed = parse_args(&args(&[
            "--lib-dir",
            "/tmp/lib",
            "--apk",
            "/tmp/base.apk",
            "--profile",
            "alice",
            "--device-profile",
            "galaxy-tab-s9",
            "--control-socket",
            "/tmp/alice.sock",
            "--join-url",
            "roblox://experiences/start?placeId=1818",
            "--cookie-env",
            "ROBLOX_COOKIE",
            "--graphics-mode",
            "cpu-render",
            "--fps",
            "12",
            "--viewport",
            "1024x576",
            "--render-scale",
            "0.5",
            "--skip-swaps",
            "--skip-draws",
            "every-3",
            "--llvmpipe-threads",
            "4",
            "--malloc-arena-max",
            "auto",
            "--metrics-interval",
            "30",
            "--perf-threads",
            "--run",
            "45",
            "--host-libc",
            "--report-unimplemented",
        ]))
        .unwrap();
        let Command::Engine(opt) = parsed else {
            panic!("expected engine command");
        };
        assert_eq!(opt.lib_dir, std::path::PathBuf::from("/tmp/lib"));
        assert_eq!(opt.apk, Some(std::path::PathBuf::from("/tmp/base.apk")));
        assert_eq!(opt.profile, "alice");
        assert_eq!(opt.device_profile.as_deref(), Some("galaxy-tab-s9"));
        assert_eq!(
            opt.control_socket,
            Some(std::path::PathBuf::from("/tmp/alice.sock"))
        );
        assert_eq!(opt.join_url.unwrap().scheme(), "roblox");
        assert_eq!(opt.cookie_env.as_deref(), Some("ROBLOX_COOKIE"));
        assert_eq!(opt.graphics.mode, GraphicsMode::CpuRender);
        assert_eq!(opt.graphics.fps, 12);
        assert_eq!(
            (opt.graphics.viewport_width, opt.graphics.viewport_height),
            (1024, 576)
        );
        assert_eq!(
            (opt.graphics.target_width, opt.graphics.target_height),
            (512, 288)
        );
        assert!(opt.graphics.skip_swaps);
        assert_eq!(opt.graphics.draw_skip, DrawSkip::EveryN(3));
        assert!(opt.graphics.draw_skip_explicit);
        assert_eq!(opt.graphics.llvmpipe_threads, LlvmpipeThreads::Count(4));
        assert!(opt.graphics.llvmpipe_threads_explicit);
        assert_eq!(opt.graphics.malloc_arena_max, MallocArenaMax::Auto);
        assert!(opt.graphics.malloc_arena_max_explicit);
        assert_eq!(opt.metrics_interval, 30);
        assert!(opt.perf_threads);
        assert_eq!(opt.run_seconds, 45);
        assert!(opt.host_libc);
        assert!(opt.report_unimplemented);
    }

    #[test]
    fn engine_defaults_are_headless_and_require_lib_dir() {
        let parsed = parse_args(&args(&["--lib-dir", "lib"])).unwrap();
        let Command::Engine(opt) = parsed else {
            panic!("expected engine command");
        };
        assert_eq!(opt.profile, "default");
        assert_eq!(opt.device_profile, None);
        assert_eq!(opt.control_socket, None);
        assert_eq!(opt.graphics.mode, GraphicsMode::Minimal);
        assert_eq!(opt.graphics.fps, 5);
        assert_eq!(
            (opt.graphics.viewport_width, opt.graphics.viewport_height),
            (1280, 720)
        );
        assert_eq!(
            (opt.graphics.target_width, opt.graphics.target_height),
            (64, 64)
        );
        assert!(opt.graphics.skip_swaps);
        assert_eq!(opt.graphics.draw_skip, DrawSkip::All);
        assert!(!opt.graphics.draw_skip_explicit);
        assert_eq!(opt.graphics.llvmpipe_threads, LlvmpipeThreads::Count(1));
        assert_eq!(opt.graphics.malloc_arena_max, MallocArenaMax::Count(2));
        assert!(!opt.graphics.llvmpipe_threads_explicit);
        assert!(!opt.graphics.malloc_arena_max_explicit);
        assert_eq!(opt.metrics_interval, 0);
        assert!(!opt.perf_threads);
        assert_eq!(opt.run_seconds, 15);
        assert!(parse_args(&args(&[])).is_ok());
        assert!(parse_args(&args(&["--profile", "default"])).is_err());
    }

    #[test]
    fn graphics_overrides_resolve_per_mode() {
        let Command::Engine(render) = parse_args(&args(&[
            "--lib-dir",
            "lib",
            "--graphics-mode",
            "cpu-render",
        ]))
        .unwrap() else {
            panic!("expected engine");
        };
        assert_eq!(
            (render.graphics.target_width, render.graphics.target_height),
            (1280, 720)
        );
        assert!(!render.graphics.skip_swaps);
        assert_eq!(render.graphics.draw_skip, DrawSkip::Off);
        assert!(!render.graphics.draw_skip_explicit);
        assert_eq!(render.graphics.llvmpipe_threads, LlvmpipeThreads::Auto);
        assert_eq!(render.graphics.malloc_arena_max, MallocArenaMax::Auto);
        assert!(!render.graphics.llvmpipe_threads_explicit);
        assert!(!render.graphics.malloc_arena_max_explicit);

        let Command::Engine(explicit) = parse_args(&args(&[
            "--lib-dir",
            "lib",
            "--graphics-mode",
            "cpu-render",
            "--llvmpipe-threads",
            "8",
            "--malloc-arena-max",
            "3",
        ]))
        .unwrap() else {
            panic!("expected engine");
        };
        assert_eq!(
            explicit.graphics.llvmpipe_threads,
            LlvmpipeThreads::Count(8)
        );
        assert_eq!(explicit.graphics.malloc_arena_max, MallocArenaMax::Count(3));
        assert!(explicit.graphics.llvmpipe_threads_explicit);
        assert!(explicit.graphics.malloc_arena_max_explicit);

        let Command::Engine(minimal_auto) = parse_args(&args(&[
            "--lib-dir",
            "lib",
            "--llvmpipe-threads",
            "auto",
            "--malloc-arena-max",
            "auto",
        ]))
        .unwrap() else {
            panic!("expected engine");
        };
        assert_eq!(
            minimal_auto.graphics.llvmpipe_threads,
            LlvmpipeThreads::Auto
        );
        assert_eq!(minimal_auto.graphics.malloc_arena_max, MallocArenaMax::Auto);
        assert!(minimal_auto.graphics.llvmpipe_threads_explicit);
        assert!(minimal_auto.graphics.malloc_arena_max_explicit);

        let Command::Engine(bounds) = parse_args(&args(&[
            "--lib-dir",
            "lib",
            "--llvmpipe-threads",
            "64",
            "--malloc-arena-max",
            "1",
        ]))
        .unwrap() else {
            panic!("expected engine");
        };
        assert_eq!(bounds.graphics.llvmpipe_threads, LlvmpipeThreads::Count(64));
        assert_eq!(bounds.graphics.malloc_arena_max, MallocArenaMax::Count(1));
        assert!(bounds.graphics.llvmpipe_threads_explicit);
        assert!(bounds.graphics.malloc_arena_max_explicit);

        let Command::Engine(scaled) = parse_args(&args(&[
            "--lib-dir",
            "lib",
            "--viewport",
            "800x600",
            "--render-scale",
            "0.25",
            "--no-skip-swaps",
            "--draw-skip",
            "4",
        ]))
        .unwrap() else {
            panic!("expected engine");
        };
        assert_eq!(
            (scaled.graphics.target_width, scaled.graphics.target_height),
            (200, 150)
        );
        assert!(!scaled.graphics.skip_swaps);
        assert_eq!(scaled.graphics.draw_skip, DrawSkip::EveryN(4));
        assert!(scaled.graphics.draw_skip_explicit);

        let Command::Engine(explicit) = parse_args(&args(&[
            "--lib-dir",
            "lib",
            "--render-size",
            "320x180",
            "--skip-draws",
            "all",
        ]))
        .unwrap() else {
            panic!("expected engine");
        };
        assert_eq!(
            (
                explicit.graphics.target_width,
                explicit.graphics.target_height
            ),
            (320, 180)
        );
        assert_eq!(explicit.graphics.draw_skip, DrawSkip::All);
        assert!(explicit.graphics.draw_skip_explicit);

        let Command::Engine(off) =
            parse_args(&args(&["--lib-dir", "lib", "--draw-skip", "1"])).unwrap()
        else {
            panic!("expected engine");
        };
        assert_eq!(off.graphics.draw_skip, DrawSkip::Off);
        assert!(off.graphics.draw_skip_explicit);

        let Command::Engine(max) =
            parse_args(&args(&["--lib-dir", "lib", "--draw-skip", "2147483647"])).unwrap()
        else {
            panic!("expected engine");
        };
        assert_eq!(max.graphics.draw_skip, DrawSkip::EveryN(i32::MAX as u32));
        assert!(max.graphics.draw_skip_explicit);
    }

    #[test]
    fn invalid_engine_flag_values_are_refused() {
        for bad in [
            vec!["--lib-dir", "lib", "--profile", "../escape"],
            vec!["--lib-dir", "lib", "--device-profile", "cordial-pc"],
            vec!["--lib-dir", "lib", "--device-profile", "windows-11"],
            vec!["--lib-dir", "lib", "--control-socket", ""],
            vec!["--lib-dir", "lib", "--graphics-mode", "vulkan"],
            vec!["--lib-dir", "lib", "--fps", "0"],
            vec!["--lib-dir", "lib", "--fps", "241"],
            vec!["--lib-dir", "lib", "--run", "soon"],
            vec!["--lib-dir", "lib", "--join-url", "https://example.com"],
            vec!["--lib-dir", "lib", "--cookie-env", "BAD=NAME"],
            vec!["--lib-dir", "lib", "--viewport", "0x720"],
            vec!["--lib-dir", "lib", "--viewport", "1280x"],
            vec!["--lib-dir", "lib", "--viewport", "16385x720"],
            vec!["--lib-dir", "lib", "--render-size", "0x64"],
            vec!["--lib-dir", "lib", "--render-scale", "0.04"],
            vec!["--lib-dir", "lib", "--render-scale", "1.1"],
            vec!["--lib-dir", "lib", "--render-scale", "fast"],
            vec![
                "--lib-dir",
                "lib",
                "--render-size",
                "64x64",
                "--render-scale",
                "0.5",
            ],
            vec!["--lib-dir", "lib", "--skip-draws", "every-0"],
            vec!["--lib-dir", "lib", "--skip-draws", "some"],
            vec!["--lib-dir", "lib", "--draw-skip", "0"],
            vec!["--lib-dir", "lib", "--draw-skip", "3000000000"],
            vec!["--lib-dir", "lib", "--draw-skip", "2147483648"],
            vec!["--lib-dir", "lib", "--draw-skip", "many"],
            vec!["--lib-dir", "lib", "--skip-draws", "every-3000000000"],
            vec!["--lib-dir", "lib", "--skip-draws", "every-2147483648"],
            vec![
                "--lib-dir",
                "lib",
                "--skip-draws",
                "all",
                "--draw-skip",
                "2",
            ],
            vec!["--lib-dir", "lib", "--llvmpipe-threads", "0"],
            vec!["--lib-dir", "lib", "--llvmpipe-threads", "65"],
            vec!["--lib-dir", "lib", "--llvmpipe-threads", "many"],
            vec!["--lib-dir", "lib", "--malloc-arena-max", "0"],
            vec!["--lib-dir", "lib", "--malloc-arena-max", "65"],
            vec!["--lib-dir", "lib", "--malloc-arena-max", "many"],
            vec!["--lib-dir", "lib", "--flags-preset", "low-detail"],
            vec!["--lib-dir", "lib", "--metrics-interval", "soon"],
            vec!["--lib-dir", "lib", "--unknown"],
        ] {
            assert!(parse_args(&args(&bad)).is_err(), "{bad:?}");
        }
    }

    #[test]
    fn audit_apk_flags_parse() {
        assert_eq!(
            parse_args(&args(&["audit-apk", "/tmp/base.apk"])).unwrap(),
            Command::AuditApk {
                path: std::path::PathBuf::from("/tmp/base.apk"),
                json: false,
            }
        );
        assert_eq!(
            parse_args(&args(&["audit-apk", "--json", "lib/x86_64"])).unwrap(),
            Command::AuditApk {
                path: std::path::PathBuf::from("lib/x86_64"),
                json: true,
            }
        );
        assert!(parse_args(&args(&["audit-apk"])).is_err());
        assert!(parse_args(&args(&["audit-apk", "a", "b"])).is_err());
        assert!(parse_args(&args(&["audit-apk", "--bogus"])).is_err());
        assert_eq!(
            parse_args(&args(&["audit-apk", "--help"])).unwrap(),
            Command::Help
        );
        assert!(USAGE.contains("audit-apk <path> [--json]"));
    }

    #[test]
    fn verify_screenshot_flags_parse() {
        assert_eq!(
            parse_args(&args(&["verify-screenshot", "--socket", "/tmp/live.sock"])).unwrap(),
            Command::VerifyScreenshot {
                socket: std::path::PathBuf::from("/tmp/live.sock")
            }
        );
        assert!(parse_args(&args(&["verify-screenshot"])).is_err());
        assert!(parse_args(&args(&["verify-screenshot", "--socket", ""])).is_err());
        assert!(parse_args(&args(&["verify-screenshot", "--socket", "x", "extra"])).is_err());
    }

    #[test]
    fn fetch_apk_flags_parse_and_validate_hash() {
        let hash = crate::sha256::Sha256Hash::of(b"apk").to_string();
        let parsed = parse_args(&args(&[
            "fetch-apk",
            "--apk-url",
            "https://example.invalid/base.apk",
            "--sha256",
            &hash,
            "--dest",
            "/tmp/out",
        ]))
        .unwrap();
        let Command::FetchApk(opt) = parsed else {
            panic!("expected fetch-apk");
        };
        assert_eq!(
            opt.apk_url.as_deref(),
            Some("https://example.invalid/base.apk")
        );
        assert_eq!(opt.sha256, Some(Sha256Hash::of(b"apk")));
        assert_eq!(opt.dest, Some(std::path::PathBuf::from("/tmp/out")));
        assert!(parse_args(&args(&["fetch-apk", "--sha256", "not-a-hash"])).is_err());
        assert!(parse_args(&args(&["fetch-apk", "--bogus"])).is_err());
    }

    #[test]
    fn help_is_recognised_and_lists_every_device_profile() {
        assert_eq!(parse_args(&args(&["--help"])).unwrap(), Command::Help);
        assert_eq!(
            parse_args(&args(&["fetch-apk", "--help"])).unwrap(),
            Command::Help
        );
        for id in tonic_core::device_profile::valid_ids() {
            assert!(USAGE.contains(id), "usage missing device profile {id}");
        }
        assert!(
            USAGE.contains("--perf-threads"),
            "usage missing --perf-threads"
        );
        assert!(
            USAGE.contains("--llvmpipe-threads"),
            "usage missing --llvmpipe-threads"
        );
        assert!(
            USAGE.contains("--malloc-arena-max"),
            "usage missing --malloc-arena-max"
        );
        assert!(
            !USAGE.contains("--flags-preset"),
            "usage must not advertise removed --flags-preset"
        );
        let err =
            parse_args(&args(&["--lib-dir", "lib", "--device-profile", "cordial"])).unwrap_err();
        assert!(err.contains("pixel-8"), "{err}");
        assert!(err.contains("oneplus-11"), "{err}");
    }
}
