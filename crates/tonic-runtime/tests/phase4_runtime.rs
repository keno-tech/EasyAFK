//! Offline runtime test for Phase 4 control-plane screenshot capture and
//! live SetMode policy switching on an offscreen cpu-render EGL context.

use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::sync::mpsc;
use std::sync::Arc;
use std::time::Duration;
use tonic_core::ipc::{read_frame, write_frame, ControlRequest, ControlResponse, GraphicsMode};
use tonic_runtime::control::{ControlBackend, ControlServer, RuntimeBackend};
use tonic_runtime::graphics::{self, DrawSkip, GraphicsConfig, HeadlessGraphics};

fn scratch(tag: &str) -> PathBuf {
    let base = if Path::new("/tmp").is_dir() {
        PathBuf::from("/tmp")
    } else {
        std::env::temp_dir()
    };
    let dir = base.join(format!("tc-p4-run-{}-{tag}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

fn request(socket: &Path, req: &ControlRequest) -> ControlResponse {
    let mut stream = tonic_core::socket::connect(socket).expect("connect control socket");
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

fn assert_valid_png(bytes: &[u8], width: u32, height: u32) {
    assert!(bytes.starts_with(b"\x89PNG\r\n\x1a\n"));
    assert_eq!(&bytes[12..16], b"IHDR".as_slice());
    assert_eq!(u32::from_be_bytes(bytes[16..20].try_into().unwrap()), width);
    assert_eq!(
        u32::from_be_bytes(bytes[20..24].try_into().unwrap()),
        height
    );
    assert_eq!(&bytes[24..29], [8, 6, 0, 0, 0].as_slice());
    assert_eq!(&bytes[bytes.len() - 8..bytes.len() - 4], b"IEND".as_slice());
}

#[test]
fn screenshot_capture_and_setmode_live_toggle_work_on_offscreen_cpu_render() {
    let dir = scratch("control");
    std::env::remove_var("DISPLAY");
    std::env::remove_var("WAYLAND_DISPLAY");
    let socket = dir.join("control.sock");
    let config = GraphicsConfig::resolve(
        GraphicsMode::CpuRender,
        120,
        (160, 90),
        None,
        None,
        Some(false),
        Some(DrawSkip::Off),
        None,
        None,
    )
    .unwrap();
    assert_eq!((config.target_width, config.target_height), (160, 90));
    graphics::install_render_services();

    let render_config = config;
    let (ready_tx, ready_rx) = mpsc::channel();
    let (stop_tx, stop_rx) = mpsc::channel::<()>();
    let render = std::thread::spawn(move || {
        let graphics = HeadlessGraphics::start_with_config(&render_config).unwrap();
        graphics.clear_rgba([0x12, 0x34, 0x56, 0xff]).unwrap();
        ready_tx.send(()).unwrap();
        while stop_rx.try_recv().is_err() {
            graphics.swap_buffers().unwrap();
            std::thread::sleep(Duration::from_millis(1));
        }
    });
    ready_rx
        .recv_timeout(Duration::from_secs(5))
        .expect("render thread ready");
    assert_eq!(graphics::current_mode(), GraphicsMode::CpuRender);
    assert_eq!(graphics::current_target_size(), (160, 90));

    let backend = Arc::new(RuntimeBackend::with_profile_dir(&config, dir.clone()));
    let server = ControlServer::start(&socket, backend.clone()).unwrap();

    assert!(matches!(
        request(&socket, &ControlRequest::Status),
        ControlResponse::Status {
            mode: GraphicsMode::CpuRender,
            fps: 120,
            ..
        }
    ));

    for fps in [0, 241] {
        assert!(matches!(
            request(
                &socket,
                &ControlRequest::SetTuning {
                    mode: GraphicsMode::Minimal,
                    fps
                }
            ),
            ControlResponse::Error { .. }
        ));
        assert_eq!(backend.status().fps, 120);
        assert_eq!(backend.mode(), GraphicsMode::CpuRender);
    }
    for (mode, fps) in [
        (GraphicsMode::Minimal, 2),
        (GraphicsMode::CpuRender, 15),
        (GraphicsMode::CpuRender, 120),
    ] {
        assert!(matches!(
            request(&socket, &ControlRequest::SetTuning { mode, fps }),
            ControlResponse::Ok { .. }
        ));
        assert_eq!(backend.status().fps, fps);
        assert_eq!(graphics::current_mode(), mode);
    }

    let first = match request(&socket, &ControlRequest::Screenshot) {
        ControlResponse::Screenshot {
            path,
            width,
            height,
            bytes,
        } => (path, width, height, bytes),
        other => panic!("expected screenshot, got {other:?}"),
    };
    assert_eq!((first.1, first.2), (160, 90));
    let first_path = Path::new(&first.0);
    assert!(first_path.starts_with(dir.join("screenshots")));
    let first_bytes = std::fs::read(first_path).unwrap();
    assert_eq!(first.3, first_bytes.len() as u64);
    assert_valid_png(&first_bytes, 160, 90);
    assert_eq!(
        std::fs::metadata(first_path).unwrap().permissions().mode() & 0o777,
        0o600
    );
    assert_eq!(
        std::fs::metadata(dir.join("screenshots"))
            .unwrap()
            .permissions()
            .mode()
            & 0o777,
        0o700
    );

    // Live switch to minimal on the offscreen display: target policy becomes
    // 64x64, swaps are skipped, and screenshots are refused honestly.
    assert_eq!(
        request(
            &socket,
            &ControlRequest::SetMode {
                mode: GraphicsMode::Minimal
            }
        ),
        ControlResponse::Ok {
            mode: GraphicsMode::Minimal,
            pid: std::process::id(),
        }
    );
    assert_eq!(backend.mode(), GraphicsMode::Minimal);
    assert_eq!(graphics::current_mode(), GraphicsMode::Minimal);
    assert_eq!(graphics::current_target_size(), (64, 64));
    assert!(matches!(
        request(&socket, &ControlRequest::Status),
        ControlResponse::Status {
            mode: GraphicsMode::Minimal,
            ..
        }
    ));
    assert!(matches!(
        request(&socket, &ControlRequest::Screenshot),
        ControlResponse::Error { message } if message.contains("cpu-render")
    ));

    std::thread::sleep(Duration::from_millis(40));
    let (_, perf_a, skip_a) = graphics::current_swap_counts();
    std::thread::sleep(Duration::from_millis(60));
    let (_, perf_b, skip_b) = graphics::current_swap_counts();
    assert!(skip_b > skip_a, "minimal must skip swaps");
    assert_eq!(perf_b, perf_a, "minimal must not perform host swaps");

    // Live switch back to offscreen cpu-render: target restored, swaps
    // performed again, screenshots work again.
    assert_eq!(
        request(
            &socket,
            &ControlRequest::SetMode {
                mode: GraphicsMode::CpuRender
            }
        ),
        ControlResponse::Ok {
            mode: GraphicsMode::CpuRender,
            pid: std::process::id(),
        }
    );
    assert_eq!(backend.mode(), GraphicsMode::CpuRender);
    assert_eq!(graphics::current_mode(), GraphicsMode::CpuRender);
    assert_eq!(graphics::current_target_size(), (160, 90));

    std::thread::sleep(Duration::from_millis(40));
    let (_, perf_c, skip_c) = graphics::current_swap_counts();
    std::thread::sleep(Duration::from_millis(60));
    let (_, perf_d, skip_d) = graphics::current_swap_counts();
    assert!(perf_d > perf_c, "cpu-render must perform swaps");
    assert_eq!(skip_d, skip_c, "cpu-render must not skip swaps");

    let second = match request(&socket, &ControlRequest::Screenshot) {
        ControlResponse::Screenshot {
            path,
            width,
            height,
            bytes,
        } => (path, width, height, bytes),
        other => panic!("expected screenshot after mode toggle, got {other:?}"),
    };
    assert_eq!((second.1, second.2), (160, 90));
    let second_bytes = std::fs::read(&second.0).unwrap();
    assert_eq!(second.3, second_bytes.len() as u64);
    assert_valid_png(&second_bytes, 160, 90);

    stop_tx.send(()).unwrap();
    render.join().unwrap();
    server.shutdown();
    assert!(!socket.exists());
    let _ = std::fs::remove_dir_all(&dir);
}
