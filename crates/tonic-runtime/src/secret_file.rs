//! Local device-profile preferences only. Session data belongs in session_store.
use std::io::Write as _;
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};

fn path_in(dir: &Path, name: &str) -> PathBuf {
    dir.join(name)
}

pub(crate) fn load(dir: &Path, name: &str) -> Option<String> {
    std::fs::read_to_string(path_in(dir, name)).ok()
}

pub(crate) fn save(dir: &Path, name: &str, text: &str) -> std::io::Result<()> {
    std::fs::create_dir_all(dir)?;
    if let Ok(meta) = std::fs::metadata(dir) {
        let mut perms = meta.permissions();
        if perms.mode() & 0o077 != 0 {
            perms.set_mode(0o700);
            std::fs::set_permissions(dir, perms)?;
        }
    }
    let target = path_in(dir, name);
    let tmp = dir.join(format!("{name}.new"));
    let mut file = std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&tmp)?;
    file.write_all(text.as_bytes())?;
    file.flush()?;
    drop(file);
    let mut perms = std::fs::metadata(&tmp)?.permissions();
    perms.set_mode(0o600);
    std::fs::set_permissions(&tmp, perms)?;
    std::fs::rename(&tmp, &target).inspect_err(|_| {
        let _ = std::fs::remove_file(&tmp);
    })
}

#[cfg(test)]
fn erase(dir: &Path, name: &str) -> std::io::Result<()> {
    let target = path_in(dir, name);
    match std::fs::remove_file(&target) {
        Ok(()) => Ok(()),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(()),
        Err(e) => Err(e),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn scratch(tag: &str) -> PathBuf {
        let dir =
            std::env::temp_dir().join(format!("tonic-secret-file-{}-{tag}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        dir
    }

    #[test]
    fn saved_file_is_owner_only_and_roundtrips() {
        let dir = scratch("roundtrip");
        save(&dir, "token", "secret-value").unwrap();
        assert_eq!(load(&dir, "token").as_deref(), Some("secret-value"));
        let mode = std::fs::metadata(dir.join("token"))
            .unwrap()
            .permissions()
            .mode();
        assert_eq!(mode & 0o177, 0);
        let dir_mode = std::fs::metadata(&dir).unwrap().permissions().mode();
        assert_eq!(dir_mode & 0o077, 0);
        assert!(!dir.join("token.new").exists());
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn missing_and_erased_files_read_as_absent() {
        let dir = scratch("erase");
        assert!(load(&dir, "token").is_none());
        save(&dir, "token", "value").unwrap();
        erase(&dir, "token").unwrap();
        assert!(load(&dir, "token").is_none());
        assert!(erase(&dir, "token").is_ok());
        let _ = std::fs::remove_dir_all(&dir);
    }
}
