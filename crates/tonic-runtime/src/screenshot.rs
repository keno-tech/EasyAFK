//! Headless PNG screenshots captured on the EGL/render thread.
//!
//! The control-socket thread never touches GL: it posts a capture request to a
//! process-global slot and waits on a bounded channel. The next native
//! `eglSwapBuffers` on the render thread invokes the registered callback, which
//! reads the bound framebuffer. The requesting thread encodes and saves the PNG.

use std::collections::VecDeque;
use std::fs::OpenOptions;
use std::io::Write;
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt, PermissionsExt};
use std::path::Path;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::mpsc::{self, RecvTimeoutError, SyncSender};
use std::sync::{Mutex, MutexGuard};
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use tonic_linker_sys::headless::HeadlessFrame;

use tonic_core::{jpeg, png};

/// Result metadata returned to the control socket for a saved screenshot.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ScreenshotInfo {
    pub path: String,
    pub width: u32,
    pub height: u32,
    pub bytes: u64,
}

/// Frames that may wait at once. A live view asks for the next one while the
/// last is still being encoded, so it can keep up with the game.
const MAX_PENDING: usize = 3;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ImageFormat {
    Png,
    Jpeg,
}

impl ImageFormat {
    fn extension(self) -> &'static str {
        match self {
            Self::Png => "png",
            Self::Jpeg => "jpg",
        }
    }
}

struct PendingCapture {
    id: u64,
    reply: SyncSender<Result<HeadlessFrame, String>>,
}

static PENDING: Mutex<VecDeque<PendingCapture>> = Mutex::new(VecDeque::new());
static NEXT_CAPTURE: AtomicU64 = AtomicU64::new(0);
static CAPTURE_ACTIVE: AtomicBool = AtomicBool::new(false);
static SEQUENCE: AtomicU64 = AtomicU64::new(0);

fn pending() -> MutexGuard<'static, VecDeque<PendingCapture>> {
    PENDING.lock().unwrap_or_else(|e| e.into_inner())
}

/// Request one image of an upcoming render-thread frame and wait up to
/// `timeout` for it. Waiting requests each get a frame of their own, in order.
pub fn request_capture(
    profile_dir: &Path,
    timeout: Duration,
    format: ImageFormat,
) -> Result<ScreenshotInfo, String> {
    let directory = profile_dir.join("screenshots");
    let (tx, rx) = mpsc::sync_channel(1);
    let id = NEXT_CAPTURE.fetch_add(1, Ordering::Relaxed);
    {
        let mut waiting = pending();
        if waiting.len() >= MAX_PENDING {
            return Err("too many screenshot captures are already in progress".into());
        }
        waiting.push_back(PendingCapture { id, reply: tx });
        CAPTURE_ACTIVE.store(true, Ordering::Release);
    }
    match rx.recv_timeout(timeout) {
        Ok(result) => save_frame(&directory, result?, format),
        Err(RecvTimeoutError::Timeout) => {
            let mut waiting = pending();
            waiting.retain(|capture| capture.id != id);
            CAPTURE_ACTIVE.store(!waiting.is_empty(), Ordering::Release);
            drop(waiting);
            Err(format!(
                "timed out after {} ms waiting for the render thread to capture a frame (no CPU frame is bound yet, or the engine is not swapping in cpu-render mode)",
                timeout.as_millis()
            ))
        }
        Err(RecvTimeoutError::Disconnected) => {
            Err("screenshot render-thread capture was interrupted".into())
        }
    }
}

/// Called on the render thread from the native swap callback. Cheap when no
/// request is pending (one atomic load).
pub fn service_pending() {
    if !CAPTURE_ACTIVE.load(Ordering::Acquire) {
        return;
    }
    let next = {
        let mut waiting = pending();
        let next = waiting.pop_front();
        CAPTURE_ACTIVE.store(!waiting.is_empty(), Ordering::Release);
        next
    };
    if let Some(next) = next {
        let _ = next
            .reply
            .send(tonic_linker_sys::headless::read_current_frame_rgba());
    }
}

fn save_frame(
    directory: &Path,
    frame: HeadlessFrame,
    format: ImageFormat,
) -> Result<ScreenshotInfo, String> {
    let width = usize::try_from(frame.width).map_err(|_| "invalid frame width".to_string())?;
    let height = usize::try_from(frame.height).map_err(|_| "invalid frame height".to_string())?;
    let encoded = match format {
        ImageFormat::Png => png::encode_bottom_up_rgba_png(width, height, &frame.rgba)?,
        ImageFormat::Jpeg => {
            jpeg::encode_bottom_up_rgba_jpeg(width, height, &frame.rgba, jpeg::LIVE_QUALITY)?
        }
    };
    save_screenshot(directory, &encoded, frame.width, frame.height, format)
}

fn prepare_directory(directory: &Path) -> Result<(), String> {
    match std::fs::symlink_metadata(directory) {
        Ok(meta) => {
            if meta.file_type().is_symlink() || !meta.file_type().is_dir() {
                return Err(format!(
                    "screenshot path {} exists and is not a directory",
                    directory.display()
                ));
            }
        }
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
            let mut builder = std::fs::DirBuilder::new();
            builder.recursive(true).mode(0o700);
            builder
                .create(directory)
                .map_err(|e| format!("could not create {}: {e}", directory.display()))?;
        }
        Err(e) => {
            return Err(format!(
                "could not inspect screenshot path {}: {e}",
                directory.display()
            ));
        }
    }
    std::fs::set_permissions(directory, std::fs::Permissions::from_mode(0o700))
        .map_err(|e| format!("could not restrict {}: {e}", directory.display()))
}

fn save_screenshot(
    directory: &Path,
    image: &[u8],
    width: i32,
    height: i32,
    format: ImageFormat,
) -> Result<ScreenshotInfo, String> {
    prepare_directory(directory)?;
    let millis = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0);
    for _ in 0..100 {
        let seq = SEQUENCE.fetch_add(1, Ordering::Relaxed);
        let name = format!("screenshot-{millis}-{seq:04}.{}", format.extension());
        let path = directory.join(name);
        match OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&path)
        {
            Ok(mut file) => {
                let write_result = (|| -> Result<(), String> {
                    file.write_all(image)
                        .map_err(|e| format!("could not write {}: {e}", path.display()))?;
                    file.sync_all()
                        .map_err(|e| format!("could not sync {}: {e}", path.display()))?;
                    std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600))
                        .map_err(|e| format!("could not restrict {}: {e}", path.display()))?;
                    Ok(())
                })();
                if let Err(err) = write_result {
                    drop(file);
                    let _ = std::fs::remove_file(&path);
                    return Err(err);
                }
                return Ok(ScreenshotInfo {
                    path: path.display().to_string(),
                    width: u32::try_from(width).unwrap_or(0),
                    height: u32::try_from(height).unwrap_or(0),
                    bytes: image.len() as u64,
                });
            }
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(e) => {
                return Err(format!("could not create {}: {e}", path.display()));
            }
        }
    }
    Err("could not allocate a unique screenshot filename".into())
}

/// Capture the currently bound frame synchronously on the calling render
/// thread. Exposed for tests and render-thread diagnostics.
pub fn capture_current_frame_to_dir(directory: &Path) -> Result<ScreenshotInfo, String> {
    save_frame(
        directory,
        tonic_linker_sys::headless::read_current_frame_rgba()?,
        ImageFormat::Png,
    )
}

/// Register the native swap callback that services pending screenshots.
pub fn install_render_callback() {
    unsafe extern "C" fn frame_tick(_user: *mut std::ffi::c_void) {
        service_pending();
    }
    let callback: unsafe extern "C" fn(*mut std::ffi::c_void) = frame_tick;
    tonic_linker_sys::headless::set_frame_callback(Some(callback));
}

/// Test helper: whether a pending capture is still active.
#[cfg(test)]
pub fn has_pending() -> bool {
    CAPTURE_ACTIVE.load(Ordering::Acquire)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;
    use std::time::Instant;

    fn scratch(tag: &str) -> PathBuf {
        let base = if Path::new("/tmp").is_dir() {
            PathBuf::from("/tmp")
        } else {
            std::env::temp_dir()
        };
        let dir = base.join(format!("tc-shot-{}-{tag}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn timeout_is_bounded_when_no_render_thread_services_the_request() {
        let dir = scratch("timeout");
        // Wait if another test in this binary left a capture active.
        let mut guard = pending();
        guard.clear();
        CAPTURE_ACTIVE.store(false, Ordering::Release);
        drop(guard);
        let started = Instant::now();
        // As many as a live view uses may wait together. The next is refused.
        let waiting: Vec<_> = (0..MAX_PENDING)
            .map(|_| {
                let dir = dir.clone();
                std::thread::spawn(move || {
                    request_capture(&dir, Duration::from_millis(400), ImageFormat::Jpeg)
                })
            })
            .collect();
        while pending().len() < MAX_PENDING {
            std::thread::sleep(Duration::from_millis(2));
        }
        let err = request_capture(&dir, Duration::from_millis(50), ImageFormat::Png).unwrap_err();
        assert!(err.contains("too many"), "{err}");
        for thread in waiting {
            let err = thread.join().unwrap().unwrap_err();
            assert!(err.contains("timed out"), "{err}");
        }
        let err = request_capture(&dir, Duration::from_millis(50), ImageFormat::Png).unwrap_err();
        assert!(err.contains("timed out"), "{err}");
        assert!(started.elapsed() < Duration::from_secs(2));
        assert!(!has_pending());
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn refuses_symlinked_screenshot_directory() {
        let dir = scratch("symlink");
        let outside = dir.join("outside");
        std::fs::create_dir_all(&outside).unwrap();
        std::os::unix::fs::symlink(&outside, dir.join("screenshots")).unwrap();
        let err = prepare_directory(&dir.join("screenshots")).unwrap_err();
        assert!(err.contains("not a directory"), "{err}");
        assert!(std::fs::metadata(&outside).unwrap().is_dir());
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn saves_owner_only_files_and_rejects_non_directory_paths() {
        let dir = scratch("save");
        let shot_dir = dir.join("screenshots");
        let info = save_screenshot(&shot_dir, b"not-a-real-png", 4, 3, ImageFormat::Png).unwrap();
        assert!(info.path.ends_with(".png"));
        assert_eq!(info.width, 4);
        assert_eq!(info.height, 3);
        assert_eq!(info.bytes, 14);
        assert_eq!(
            std::fs::metadata(&info.path).unwrap().permissions().mode() & 0o777,
            0o600
        );
        assert_eq!(
            std::fs::metadata(&shot_dir).unwrap().permissions().mode() & 0o777,
            0o700
        );
        let _ = std::fs::remove_dir_all(&dir);
    }
}
