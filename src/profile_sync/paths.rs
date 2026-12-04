//! All provider/history state belongs to one local workspace, not the shared ID
//! alone. Database transfer protects the whole folder, including journal aliases.
use anyhow::Context;
use shep_profile_core::history;
use std::path::{Path, PathBuf};

pub(crate) const DIRECTORY: &str = "profile-sync";
#[derive(Clone)]
pub(crate) struct Paths {
    root: PathBuf,
    pub(super) key: Option<std::sync::Arc<crate::cache_cipher::Key>>,
}
impl Paths {
    pub fn for_cache(cache: &Path) -> anyhow::Result<Self> {
        Ok(Self {
            root: cache
                .parent()
                .context("The mail cache needs a workspace directory")?
                .join(DIRECTORY),
            key: None,
        })
    }
    pub fn with_key(mut self, key: Option<std::sync::Arc<crate::cache_cipher::Key>>) -> Self {
        self.key = key;
        self
    }
    /// Runs `body` with the upload journal and closes it afterwards, whatever
    /// the result, so the next opener never meets a connection still closing.
    pub async fn with_journal<T>(
        &self,
        body: impl AsyncFnOnce(super::journal::Journal) -> anyhow::Result<T>,
    ) -> anyhow::Result<T> {
        let journal = self.open_journal().await?;
        let held = journal.clone();
        let result = body(journal).await;
        held.close()
            .await
            .context("Could not close the profile upload journal")?;
        result
    }
    #[cfg(test)]
    pub async fn journal(&self) -> anyhow::Result<super::journal::Journal> {
        self.open_journal().await
    }
    async fn open_journal(&self) -> anyhow::Result<super::journal::Journal> {
        let root = self.root.clone();
        let key = self.key.clone();
        tokio::task::spawn_blocking(move || {
            std::fs::create_dir_all(&root)?;
            let path = root.join("drive.sqlite");
            match key {
                Some(key) => super::journal::Journal::open_encrypted(&path, key),
                None => super::journal::Journal::open(Some(&path)),
            }
        })
        .await?
    }
    pub fn catalog(
        &self,
        scope: &shep_profile_core::drive::catalog::Scope,
    ) -> anyhow::Result<PathBuf> {
        Ok(self
            .root
            .join(format!("catalog-{}.sqlite", scope.storage_key()?)))
    }
    pub fn history(&self, binding: &history::Binding) -> anyhow::Result<PathBuf> {
        Ok(self.root.join(format!("{}.sqlite", binding.storage_key()?)))
    }
}

/// Export's destination parent is already canonicalized. Inspect every member
/// of this provider directory, including catalog observations, so a hard link or symlink cannot overwrite a
/// live history, its SQLite sidecar, or the independent-process ownership file.
pub(crate) fn protect(cache_parent: &Path, target: &Path) -> anyhow::Result<()> {
    let root = cache_parent.join(DIRECTORY);
    let canonical = match root.canonicalize() {
        Ok(path) => path,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => root.clone(),
        Err(error) => return Err(error.into()),
    };
    anyhow::ensure!(
        !target.starts_with(&root)
            && !target.starts_with(&canonical)
            && !crate::transfer::same_path(&root, target)
            && !crate::transfer::same_path(&canonical, target),
        "Choose an export destination outside Shep's profile sync data."
    );
    let mut directories = vec![root];
    let mut visited = std::collections::HashSet::new();
    while let Some(directory) = directories.pop() {
        let canonical = match directory.canonicalize() {
            Ok(path) => path,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => continue,
            Err(error) => return Err(error.into()),
        };
        anyhow::ensure!(
            !target.starts_with(&canonical),
            "Choose an export destination outside Shep's profile observations."
        );
        if !visited.insert(canonical) {
            continue;
        }
        for entry in std::fs::read_dir(&directory)? {
            let path = entry?.path();
            anyhow::ensure!(
                !crate::transfer::same_file(&path, target)?,
                "This export destination aliases active profile sync data. Choose another file."
            );
            if path.is_dir() {
                directories.push(path);
            }
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[tokio::test]
    async fn scoped_journal_is_closed_after_its_body_whether_it_succeeds_or_fails() {
        let dir = tempfile::tempdir().unwrap();
        let paths = Paths::for_cache(&dir.path().join("cache.sqlite")).unwrap();
        let log = paths.root.join("drive.sqlite-wal");
        let failed = paths
            .with_journal(async |journal| -> anyhow::Result<()> {
                // A clone held by the body, as a replica holds one, is released with it.
                let _replica_handle = journal.clone();
                journal
                    .prepare(crate::profile_sync::drive::tests::reserved())
                    .await?;
                assert!(log.exists());
                anyhow::bail!("fixture failure")
            })
            .await;
        assert_eq!(failed.unwrap_err().to_string(), "fixture failure");
        // The last WAL connection removes its log as it closes.
        assert!(!log.exists());
        let kept = paths
            .with_journal(async |journal| {
                let upload = crate::profile_sync::drive::tests::reserved();
                let saved = journal.load(&upload.binding, upload.remote.key).await?;
                Ok(saved.is_some() && log.exists())
            })
            .await
            .unwrap();
        assert!(kept);
        assert!(!log.exists());
    }
    #[tokio::test]
    async fn cache_key_follows_profile_transport_history_and_discovery_restarts() {
        use shep_profile_core::{
            Action, Change, SettingKey,
            drive::catalog::{Discovery, Scope},
        };
        let dir = tempfile::tempdir().unwrap();
        let key = std::sync::Arc::new(crate::cache_cipher::Key::generate().unwrap());
        let paths = Paths::for_cache(&dir.path().join("cache.sqlite"))
            .unwrap()
            .with_key(Some(key.clone()));
        let journal = paths.journal().await.unwrap();
        let binding = history::Binding {
            namespace: "so.shep.fixture".into(),
            principal: "drive:private-fixture-owner".into(),
            profile: uuid::Uuid::new_v4(),
            generation: uuid::Uuid::new_v4(),
        };
        let history_path = paths.history(&binding).unwrap();
        let mut replica = crate::profile_sync::replica::Replica::open(
            history_path.clone(),
            binding.clone(),
            journal.clone(),
        )
        .await
        .unwrap();
        let state = replica.state().await.unwrap();
        let state = replica
            .edit(history::LocalEdit {
                operation: uuid::Uuid::new_v4(),
                expected_revision: state.revision,
                changes: vec![Change {
                    action: Action::Setting {
                        key: SettingKey::Appearance,
                        value: serde_json::json!("Dark"),
                    },
                    extra: Default::default(),
                }],
                resolutions: vec![],
            })
            .await
            .unwrap();
        replica.close().await.unwrap();
        assert!(
            rusqlite::Connection::open(&history_path)
                .unwrap()
                .query_row("SELECT count(*) FROM sqlite_schema", [], |r| r
                    .get::<_, i64>(0))
                .is_err()
        );
        let reopened =
            crate::profile_sync::replica::Replica::open(history_path, binding.clone(), journal)
                .await
                .unwrap();
        assert_eq!(reopened.state().await.unwrap().revision, state.revision);
        reopened.close().await.unwrap();
        let scope = Scope {
            namespace: binding.namespace,
            principal: binding.principal,
        };
        let catalog_path = paths.catalog(&scope).unwrap();
        let connections = crate::cache_cipher::profile_connections(Some(key));
        let catalog =
            Discovery::open_with(catalog_path.clone(), scope.clone(), connections.clone())
                .await
                .unwrap();
        let initial = catalog.state().await.unwrap();
        catalog.close().await.unwrap();
        let reopened = Discovery::open_with(catalog_path.clone(), scope, connections)
            .await
            .unwrap();
        assert_eq!(reopened.state().await.unwrap().revision, initial.revision);
        reopened.close().await.unwrap();
        for path in [paths.root.join("drive.sqlite"), catalog_path] {
            let c = rusqlite::Connection::open(&path).unwrap();
            assert!(
                c.query_row("SELECT count(*) FROM sqlite_schema", [], |r| r
                    .get::<_, i64>(0))
                    .is_err()
            );
        }
    }
    async fn denied(store: &crate::store::Store, path: PathBuf) {
        let mut export = crate::transfer::export_database(store.clone(), path, true)
            .await
            .unwrap();
        assert!(export.finish().await.is_err());
    }
    #[tokio::test]
    async fn profile_paths_are_workspace_scoped_and_export_protects_every_existing_file_and_alias()
    {
        let dir = tempfile::tempdir().unwrap();
        let cache = dir.path().join("cache.sqlite");
        let store = crate::store::Store::open(&cache).unwrap();
        let paths = Paths::for_cache(&cache).unwrap();
        let _journal = paths.journal().await.unwrap();
        let binding = history::Binding {
            namespace: "so.shep.fixture".into(),
            principal: "drive:fixture".into(),
            profile: uuid::Uuid::new_v4(),
            generation: uuid::Uuid::new_v4(),
        };
        let history_path = paths.history(&binding).unwrap();
        let worker = history::Worker::open(history_path.clone(), binding.clone())
            .await
            .unwrap();
        assert_ne!(
            history_path,
            Paths::for_cache(&dir.path().join("another/cache.sqlite"))
                .unwrap()
                .history(&binding)
                .unwrap()
        );
        let entries = std::fs::read_dir(&paths.root)
            .unwrap()
            .map(|p| p.unwrap().path())
            .collect::<Vec<_>>();
        assert!(entries.iter().any(|p| {
            p.file_name()
                .unwrap()
                .to_string_lossy()
                .contains("history-lock")
        }));
        for path in &entries {
            denied(&store, path.clone()).await;
        }
        #[cfg(unix)]
        for (index, path) in entries.iter().enumerate() {
            let alias = dir.path().join(format!("alias-{index}.sqlite"));
            std::fs::hard_link(path, &alias).unwrap();
            denied(&store, alias.clone()).await;
            std::fs::remove_file(&alias).unwrap();
            std::os::unix::fs::symlink(path, &alias).unwrap();
            denied(&store, alias).await;
        }
        assert!(protect(dir.path(), &paths.root.join("future-history.sqlite")).is_err());
        assert!(protect(dir.path(), &dir.path().join("ordinary-export.sqlite")).is_ok());
        worker.close().await.unwrap();
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn profile_catalog_nested_observations_and_directory_aliases_are_protected() {
        let dir = tempfile::tempdir().unwrap();
        let cache = dir.path().join("cache.sqlite");
        let store = crate::store::Store::open(&cache).unwrap();
        let root = dir.path().join(DIRECTORY);
        let nested = root.join("catalog.sqlite.observations");
        std::fs::create_dir_all(&nested).unwrap();
        let observed = nested.join("observed.sqlite");
        std::fs::write(&observed, b"protected fixture").unwrap();
        let alias = dir.path().join("export.sqlite");
        std::fs::hard_link(&observed, &alias).unwrap();
        denied(&store, alias.clone()).await;
        assert_eq!(std::fs::read(&observed).unwrap(), b"protected fixture");
        std::fs::remove_file(&alias).unwrap();
        std::os::unix::fs::symlink(&nested, &alias).unwrap();
        denied(&store, alias.join("future.sqlite")).await;
        // A directory cycle cannot make an ordinary export recurse forever.
        std::os::unix::fs::symlink(&root, nested.join("cycle")).unwrap();
        assert!(protect(dir.path(), &dir.path().join("ordinary.sqlite")).is_ok());
        let external = dir.path().join("external-observations");
        std::fs::create_dir(&external).unwrap();
        std::os::unix::fs::symlink(&external, nested.join("external")).unwrap();
        assert!(protect(dir.path(), &external.join("future.sqlite")).is_err());
    }
}
