//! Owner-only Unix control sockets shared by the runtime and supervisor.
//!
//! A socket path left behind by a crashed process is removed only when it is
//! really a Unix socket and a connection attempt fails as stale
//! (`ConnectionRefused`/`NotFound`). An active listener, a regular file, a
//! symlink, or a socket we are not permitted to connect to is left untouched
//! and reported as an error. Sockets are narrowed to `0600` immediately after
//! binding. Callers should still keep the containing directory `0700`.

use std::io::ErrorKind;
use std::os::unix::fs::{DirBuilderExt, FileTypeExt, PermissionsExt};
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::Path;

/// Wake on a new connection, periodically checking for shutdown.
pub fn wait_for_connection(listener: &UnixListener) {
    use nix::poll::{poll, PollFd, PollFlags};
    use std::os::fd::AsFd;

    let mut fds = [PollFd::new(listener.as_fd(), PollFlags::POLLIN)];
    if poll(&mut fds, 20u16).is_err() {
        std::thread::sleep(std::time::Duration::from_millis(10));
    }
}

fn ensure_parent(path: &Path) -> Result<(), String> {
    let Some(parent) = path.parent() else {
        return Ok(());
    };
    if parent.as_os_str().is_empty() || parent.exists() {
        return Ok(());
    }
    // `DirBuilderExt::mode(0o700)` applies only to directories created here.
    // Pre-existing shared parents (for example /tmp) are never chmodded.
    let mut builder = std::fs::DirBuilder::new();
    builder.recursive(true).mode(0o700);
    builder
        .create(parent)
        .map_err(|e| format!("could not create {}: {e}", parent.display()))
}

/// Remove `path` only if it is a stale Unix socket that cannot be connected.
///
/// Returns an error for an active listener or a non-socket path, without
/// touching the existing object.
pub fn remove_stale_socket(path: &Path) -> Result<(), String> {
    let metadata = match std::fs::symlink_metadata(path) {
        Ok(metadata) => metadata,
        Err(e) if e.kind() == ErrorKind::NotFound => return Ok(()),
        Err(e) => return Err(format!("could not inspect {}: {e}", path.display())),
    };
    if !metadata.file_type().is_socket() {
        return Err(format!(
            "socket path {} already exists and is not a Unix socket; refusing to remove it",
            path.display()
        ));
    }
    match UnixStream::connect(path) {
        Ok(_) => Err(format!("socket path {} is already in use", path.display())),
        Err(e) if matches!(e.kind(), ErrorKind::ConnectionRefused | ErrorKind::NotFound) => {
            std::fs::remove_file(path)
                .map_err(|e| format!("could not remove stale socket {}: {e}", path.display()))
        }
        Err(e) => Err(format!(
            "socket path {} exists but cannot be connected ({e}); refusing to remove it",
            path.display()
        )),
    }
}

/// Bind an owner-only (`0600`) Unix listener, replacing only a stale socket.
pub fn bind_owner_only(path: &Path) -> Result<UnixListener, String> {
    ensure_parent(path)?;
    remove_stale_socket(path)?;
    let listener = UnixListener::bind(path)
        .map_err(|e| format!("could not bind control socket {}: {e}", path.display()))?;
    if let Err(e) = std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o600)) {
        let _ = std::fs::remove_file(path);
        return Err(format!(
            "could not set owner-only permissions on {}: {e}",
            path.display()
        ));
    }
    Ok(listener)
}

/// Connect to a Unix control socket, naming the path on failure.
pub fn connect(path: &Path) -> Result<UnixStream, String> {
    UnixStream::connect(path).map_err(|e| format!("could not connect to {}: {e}", path.display()))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;

    fn scratch(tag: &str) -> PathBuf {
        // Keep the temp root short: a Unix socket path must fit `sun_path`
        // (104 bytes on macOS, 108 on Linux).
        let base = if Path::new("/tmp").is_dir() {
            PathBuf::from("/tmp")
        } else {
            std::env::temp_dir()
        };
        let dir = base.join(format!("tc-sock-{}-{tag}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn binds_owner_only_and_cleans_stale_socket() {
        let dir = scratch("stale");
        let path = dir.join("control.sock");
        {
            let listener = bind_owner_only(&path).unwrap();
            let mode = std::fs::metadata(&path).unwrap().permissions().mode();
            assert_eq!(mode & 0o777, 0o600);
            let _ = listener;
        }
        // Dropping a UnixListener leaves the socket file behind (stale).
        assert!(path.exists());
        let listener = bind_owner_only(&path).expect("stale socket must be replaced");
        assert!(connect(&path).is_ok());
        drop(listener);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn refuses_active_socket_regular_file_and_symlink() {
        let dir = scratch("refuse");
        let path = dir.join("control.sock");
        let listener = bind_owner_only(&path).unwrap();
        let err = bind_owner_only(&path).unwrap_err();
        assert!(err.contains("already in use"), "{err}");
        assert!(path.exists());
        drop(listener);

        let regular = dir.join("regular");
        std::fs::write(&regular, b"keep").unwrap();
        let err = bind_owner_only(&regular).unwrap_err();
        assert!(err.contains("not a Unix socket"), "{err}");
        assert_eq!(std::fs::read(&regular).unwrap(), b"keep");

        let link = dir.join("link");
        std::os::unix::fs::symlink(&regular, &link).unwrap();
        let err = bind_owner_only(&link).unwrap_err();
        assert!(err.contains("not a Unix socket"), "{err}");
        assert!(regular.exists());
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn missing_parent_is_created_owner_only() {
        let dir = scratch("parent");
        let path = dir.join("nested/deeper/control.sock");
        let listener = bind_owner_only(&path).unwrap();
        let mode = std::fs::metadata(path.parent().unwrap())
            .unwrap()
            .permissions()
            .mode();
        assert_eq!(mode & 0o777, 0o700);
        assert!(connect(&path).is_ok());
        drop(listener);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn pre_existing_parent_permissions_are_not_changed() {
        let dir = scratch("shared-parent");
        std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(0o755)).unwrap();
        let path = dir.join("nested/deeper/control.sock");
        let listener = bind_owner_only(&path).unwrap();
        assert_eq!(
            std::fs::metadata(&dir).unwrap().permissions().mode() & 0o777,
            0o755
        );
        assert_eq!(
            std::fs::metadata(path.parent().unwrap())
                .unwrap()
                .permissions()
                .mode()
                & 0o777,
            0o700
        );
        assert!(connect(&path).is_ok());
        drop(listener);
        let _ = std::fs::remove_dir_all(&dir);
    }
}
