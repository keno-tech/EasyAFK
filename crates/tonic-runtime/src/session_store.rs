//! Process-local session records. Never import or modify legacy profile files.
use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::sync::Mutex;

static RECORDS: Mutex<BTreeMap<PathBuf, String>> = Mutex::new(BTreeMap::new());

pub(crate) fn load(dir: &Path, name: &str) -> Option<String> {
    RECORDS.lock().ok()?.get(&dir.join(name)).cloned()
}

pub(crate) fn save(dir: &Path, name: &str, value: &str) -> std::io::Result<()> {
    RECORDS
        .lock()
        .map_err(|_| std::io::Error::other("session store unavailable"))?
        .insert(dir.join(name), value.to_owned());
    Ok(())
}

pub(crate) fn erase(dir: &Path, name: &str) -> std::io::Result<()> {
    RECORDS
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .remove(&dir.join(name));
    Ok(())
}

#[test]
fn profiles_are_separate_and_legacy_files_are_untouched() {
    let root = std::env::temp_dir().join(format!("session-test-{}", std::process::id()));
    std::fs::create_dir(&root).unwrap();
    for name in ["cookies", "identity"] {
        let old = root.join(name);
        std::fs::write(&old, "legacy").unwrap();
        assert_eq!(load(&root, name), None);
        save(&root, name, "dummy").unwrap();
        assert_eq!(load(&root, name).as_deref(), Some("dummy"));
        assert_eq!(load(&root.join("other"), name), None);
        erase(&root, name).unwrap();
        assert_eq!(load(&root, name), None);
        assert_eq!(std::fs::read_to_string(old).unwrap(), "legacy");
    }
    std::fs::remove_dir_all(root).unwrap();
}
