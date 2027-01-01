//! Discovery-owned command hooks. Only Lore's native factory executes scripts.
use crate::{
    NAME,
    v1::{CommandReport, CommandTarget},
};
use lore_server::hooks::{
    Hook, HookContext, HookError, HookFactory, HookPoint, StatusCode, command::CommandHookFactory,
};
use serde::{Deserialize, Serialize};
use serde_json::json;
use std::{
    fs,
    io::Write,
    path::{Path, PathBuf},
    process::{Command, Stdio},
    sync::{Arc, Mutex},
    time::{Duration, Instant},
};
use uuid::Uuid;
type Result<T> = std::result::Result<T, &'static str>;
pub fn sha(data: &[u8]) -> String {
    hex::encode(ring::digest::digest(&ring::digest::SHA256, data))
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Manifest {
    format: u32,
    rules: Vec<Rule>,
}
#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Rule {
    id: String,
    hook_point: String,
    handler: String,
    script_type: String,
    timeout_ms: u32,
    refuse_status: Option<String>,
    catalog_version: u32,
    script: String,
}
#[derive(Serialize, Deserialize)]
struct Saved {
    identity: String,
    digest: String,
    blocked: Vec<String>,
    body: String,
}
struct Lease(PathBuf);
impl Drop for Lease {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}
struct Snapshot {
    native: Option<Box<dyn Hook>>,
    digest: String,
    count: u32,
    data: Vec<u8>,
    _files: Lease,
}
#[derive(Default)]
struct State {
    active: Option<Arc<Snapshot>>,
    blocked: Vec<String>,
    legacy: bool,
    known: bool,
    epoch: u64,
    wanted: String,
    busy: bool,
    error: &'static str,
}
pub struct Managed {
    root: PathBuf,
    identity: String,
    enabled: bool,
    state: Mutex<State>,
}
fn program() -> Option<PathBuf> {
    #[cfg(windows)]
    {
        let pf = std::env::var_os("ProgramFiles")
            .map(PathBuf::from)
            .map(|p| p.join(r"PowerShell\7\pwsh.exe"));
        let sys = std::env::var_os("SystemRoot")
            .map(PathBuf::from)
            .map(|p| p.join(r"System32\WindowsPowerShell\v1.0\powershell.exe"));
        [pf, sys]
            .into_iter()
            .flatten()
            .find(|p| p.is_absolute() && p.is_file())
    }
    #[cfg(not(windows))]
    {
        use std::os::unix::fs::PermissionsExt;
        let p = PathBuf::from("/bin/sh");
        (cfg!(any(target_os = "linux", target_os = "macos"))
            && p.metadata()
                .is_ok_and(|m| m.is_file() && m.permissions().mode() & 0o111 != 0))
        .then_some(p)
    }
}
fn language() -> &'static str {
    if cfg!(windows) { "powershell" } else { "shell" }
}
fn directory(p: &Path) -> Result<()> {
    let mut b = fs::DirBuilder::new();
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;
        b.mode(0o700);
    }
    b.create(p).map_err(|_| "cache")
}
fn write(p: &Path, data: &[u8]) -> Result<()> {
    let mut b = fs::OpenOptions::new();
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        b.mode(0o600);
    }
    let mut f = b
        .create_new(true)
        .write(true)
        .open(p)
        .map_err(|_| "cache")?;
    f.write_all(data)
        .and_then(|_| f.sync_all())
        .map_err(|_| "cache")
}
fn syntax(program: &Path, path: &Path) -> Result<()> {
    let mut cmd = Command::new(program);
    if cfg!(windows) {
        cmd.env("MLS_CHECK_PATH",path).args(["-NoProfile","-NonInteractive","-Command","$e=$null; $null=[System.Management.Automation.Language.Parser]::ParseFile($env:MLS_CHECK_PATH,[ref]$null,[ref]$e); if ($e.Count) { exit 1 }"]);
    } else {
        cmd.arg("-n").arg(path);
    }
    let mut child = cmd
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|_| "interpreter")?;
    let start = Instant::now();
    loop {
        if let Ok(Some(status)) = child.try_wait() {
            return if status.success() {
                Ok(())
            } else {
                Err("syntax")
            };
        }
        if start.elapsed() > Duration::from_secs(3) {
            let _ = child.kill();
            let _ = child.wait();
            return Err("timeout");
        }
        std::thread::sleep(Duration::from_millis(10));
    }
}
fn args(r: &Rule, path: &Path) -> Result<Vec<String>> {
    let mut a = Vec::<String>::new();
    if cfg!(windows) {
        a.extend(["-NoProfile", "-NonInteractive", "-File"].map(String::from));
    }
    let file = path.to_str().ok_or("cache")?;
    if file.contains(['{', '}']) {
        return Err("cache");
    }
    a.push(file.into());
    for k in ["hook_point", "correlation_id", "repository", "user"] {
        a.push(format!("LORE_{}={{{k}}}", k.to_uppercase()));
    }
    if r.hook_point.starts_with("Branch") {
        a.extend(
            [
                "LORE_BRANCH={branch}",
                "LORE_BRANCH_NAME={metadata:branch_name}",
            ]
            .map(String::from),
        );
    }
    if r.hook_point == "BranchPush" {
        a.push("LORE_REVISION={revision}".into());
        if r.handler == "post" {
            a.push("LORE_REVISION_NUMBER={revision_number}".into());
        }
    }
    Ok(a)
}
fn build(root: &Path, data: &[u8], digest: &str) -> Result<Snapshot> {
    if data.len() > 2 << 20 || sha(data) != digest {
        return Err("invalid");
    }
    let m: Manifest = serde_json::from_slice(data).map_err(|_| "invalid")?;
    if m.format != 1 || m.rules.len() > 10 {
        return Err("invalid");
    }
    let files = Lease(root.join(format!("run-{}", Uuid::new_v4())));
    directory(&files.0)?;
    let mut run = vec![];
    let mut seen = std::collections::HashSet::new();
    for r in &m.rules {
        if r.id.is_empty()
            || r.id.len() > 128
            || !r
                .id
                .bytes()
                .all(|c| c.is_ascii_alphanumeric() || c == b'-' || c == b'_')
            || r.catalog_version != 1
            || r.script_type != language()
            || !(1..=30000).contains(&r.timeout_ms)
            || !matches!(
                r.hook_point.as_str(),
                "BranchCreate" | "BranchDelete" | "BranchPush" | "RepositoryCreate" | "Obliterate"
            )
            || !matches!(r.handler.as_str(), "pre" | "post")
            || !seen.insert((&r.hook_point, &r.handler))
            || r.script.contains('\0')
            || r.script.len() > 70000
        {
            return Err("invalid");
        }
        let exe = program().ok_or("interpreter")?;
        let path = files.0.join(format!(
            "hook-{}.{}",
            r.id,
            if cfg!(windows) { "ps1" } else { "sh" }
        ));
        write(&path, r.script.as_bytes())?;
        syntax(&exe, &path)?;
        let mut entry = json!({"hook_points":[r.hook_point],"handler":r.handler,"program":exe,"args":args(r,&path)?,"timeout_ms":r.timeout_ms});
        if let Some(code) = &r.refuse_status {
            entry["refuse_status"] = json!(code)
        }
        run.push(entry);
    }
    let native = if run.is_empty() {
        None
    } else {
        let config = toml::Value::try_from(json!({"run":run})).map_err(|_| "invalid")?;
        Some(CommandHookFactory.create(&config).map_err(|_| "invalid")?)
    };
    Ok(Snapshot {
        native,
        digest: digest.into(),
        count: m.rules.len() as u32,
        data: data.to_vec(),
        _files: files,
    })
}
impl Managed {
    pub fn open(root: PathBuf, identity: &str, enabled: bool) -> Result<Self> {
        if !root.try_exists().map_err(|_| "cache")? {
            directory(&root)?
        }
        let meta = root.symlink_metadata().map_err(|_| "cache")?;
        if !meta.is_dir() {
            return Err("cache");
        }
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            if meta.permissions().mode() & 0o077 != 0 {
                return Err("cache");
            }
        }
        let mut s = State::default();
        let current = root.join("current");
        let marker = root.join("managed");
        s.known = marker.try_exists().map_err(|_| "cache")?
            || current.try_exists().map_err(|_| "cache")?;
        if !enabled {
            if !marker.exists() {
                write(&marker, b"managed")?
            }
            if current.exists() {
                fs::remove_file(current).map_err(|_| "cache")?
            }
        } else if s.known {
            s.error = "cache";
            if let Ok(meta) = current.symlink_metadata()
                && meta.is_file()
                && meta.len() < 14 << 20
                && let Ok(bytes) = fs::read(&current)
                && let Some((sum, payload)) = bytes.split_at_checked(64)
                && sha(payload).as_bytes() == sum
                && let Ok(saved) = serde_json::from_slice::<Saved>(payload)
                && saved.identity == identity
                && let Ok(active) = build(&root, saved.body.as_bytes(), &saved.digest)
            {
                s.active = Some(Arc::new(active));
                s.blocked = saved.blocked;
                s.error = "";
            }
        }
        Ok(Self {
            root,
            identity: identity.into(),
            enabled,
            state: Mutex::new(s),
        })
    }
    fn persist(&self, data: &[u8], digest: &str, blocked: &[String]) -> Result<()> {
        let saved = Saved {
            identity: self.identity.clone(),
            digest: digest.into(),
            blocked: blocked.into(),
            body: String::from_utf8(data.to_vec()).map_err(|_| "invalid")?,
        };
        let payload = serde_json::to_vec(&saved).map_err(|_| "cache")?;
        let tmp = self.root.join(Uuid::new_v4().to_string());
        write(&tmp, &[sha(&payload).as_bytes(), &payload].concat())?;
        fs::rename(tmp, self.root.join("current")).map_err(|_| "cache")?;
        #[cfg(unix)]
        fs::File::open(&self.root)
            .and_then(|f| f.sync_all())
            .map_err(|_| "cache")?;
        Ok(())
    }
    pub fn install(&self, data: &[u8], digest: &str, blocked: &[String], epoch: u64) -> Result<()> {
        let active = build(&self.root, data, digest)?;
        let mut s = self.state.lock().unwrap();
        if epoch != s.epoch || !self.enabled {
            return Err("stale");
        }
        self.persist(data, digest, blocked)?;
        s.active = Some(Arc::new(active));
        s.blocked = blocked.into();
        s.known = true;
        s.error = "";
        Ok(())
    }
    pub fn report(&self) -> CommandReport {
        static OS_VERSION: std::sync::LazyLock<String> =
            std::sync::LazyLock::new(|| sysinfo::System::long_os_version().unwrap_or_default());
        let s = self.state.lock().unwrap();
        CommandReport {
            protocol: 1,
            mls_version: env!("APP_VERSION").into(),
            lore_server_version: env!("LORE_TAG").trim_start_matches('v').into(),
            os: std::env::consts::OS.into(),
            os_version: OS_VERSION.clone(),
            arch: std::env::consts::ARCH.into(),
            enabled: self.enabled,
            catalogs: vec![1],
            script_types: program()
                .map(|_| vec![language().into()])
                .unwrap_or_default(),
            applied_digest: s
                .active
                .as_ref()
                .map(|a| a.digest.clone())
                .unwrap_or_default(),
            active_count: s.active.as_ref().map_or(0, |a| a.count),
            error_code: s.error.into(),
            syncing: s.busy,
        }
    }
    // Staged files belong to the connection that requested them. A new
    // connection must authenticate again, even for the same digest.
    pub fn disconnected(&self) {
        let mut s = self.state.lock().unwrap();
        s.epoch += 1;
        s.wanted.clear();
    }
    pub fn target(&self, t: Option<&CommandTarget>) -> Option<u64> {
        if !self.enabled {
            return None;
        }
        let mut s = self.state.lock().unwrap();
        let Some(t) = t else {
            s.legacy = !s.known;
            s.epoch += 1;
            s.wanted.clear();
            return None;
        };
        s.legacy = false;
        s.known = true;
        if !self.root.join("managed").exists()
            && write(&self.root.join("managed"), b"managed").is_err()
        {
            s.error = "cache";
            return None;
        }
        if t.protocol != 1
            || t.digest.len() != 64
            || !t.digest.bytes().all(|b| b.is_ascii_hexdigit())
        {
            s.epoch += 1;
            s.wanted.clear();
            s.error = "invalid";
            return None;
        }
        let key = format!("{}:{:?}:{:?}", t.digest, t.blocked_pre, t.incompatible_ids);
        if key != s.wanted {
            s.epoch += 1;
            s.wanted = key
        }
        if !t.incompatible_ids.is_empty() {
            s.error = "incompatible";
            if s.blocked != t.blocked_pre {
                s.blocked = t.blocked_pre.clone();
                if let Some(a) = &s.active
                    && self.persist(&a.data, &a.digest, &s.blocked).is_err()
                {
                    s.error = "cache";
                    let _ = fs::remove_file(self.root.join("current"));
                }
            }
            return None;
        }
        if s.busy {
            return None;
        }
        if s.active.as_ref().is_some_and(|a| a.digest == t.digest) && s.blocked == t.blocked_pre {
            s.error = "";
            return None;
        }
        s.busy = true;
        Some(s.epoch)
    }
    pub fn finish(&self, epoch: u64, result: Result<()>) {
        let mut s = self.state.lock().unwrap();
        s.busy = false;
        if s.epoch == epoch {
            s.error = result.err().unwrap_or("")
        }
    }
    pub async fn pre(&self, ctx: &HookContext) -> std::result::Result<(), HookError> {
        if !self.enabled {
            return Ok(());
        }
        let snapshot = {
            let s = self.state.lock().unwrap();
            if s.legacy {
                return Ok(());
            }
            if s.blocked.contains(&format!("{:?}", ctx.hook_point())) || s.active.is_none() {
                return Err(HookError::rejected(
                    NAME,
                    "Managed command hooks unavailable",
                    StatusCode::Unavailable,
                ));
            }
            s.active.clone()
        };
        if let Some(a) = snapshot
            && let Some(h) = &a.native
        {
            // Lore forwards only the message and status through gRPC. Mark
            // explicit branch refusals, never transport or execution failures.
            h.pre_handler(ctx).await.map_err(|err| match err {
                HookError::Rejected {
                    hook_name,
                    message,
                    status,
                } if matches!(
                    ctx.hook_point(),
                    HookPoint::BranchCreate | HookPoint::BranchDelete
                ) =>
                {
                    let reason: String = message.trim().chars().take(512).collect();
                    HookError::rejected(
                        hook_name,
                        format!("Blocked by a Command Hook: {reason}"),
                        status,
                    )
                }
                other => other,
            })?
        }
        Ok(())
    }
    pub async fn post(&self, ctx: &HookContext) -> std::result::Result<(), HookError> {
        let snapshot = self.state.lock().unwrap().active.clone();
        if let Some(a) = snapshot
            && let Some(h) = &a.native
        {
            h.post_handler(ctx).await?
        }
        Ok(())
    }
}
#[cfg(all(test, unix))]
mod tests {
    use super::*;
    #[tokio::test]
    async fn native_and_cache() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("managed-hooks");
        let m = Managed::open(path.clone(), "identity", true).unwrap();
        let ctx = lore_server::hooks::HookContext::builder()
            .correlation_id("test")
            .repository(Default::default())
            .user("alice")
            .hook_point(lore_server::hooks::HookPoint::BranchCreate)
            .build();
        assert!(m.pre(&ctx).await.is_err());
        let data=br#"{"format":1,"rules":[{"id":"abc","hookPoint":"BranchCreate","handler":"pre","timeoutMs":1500,"scriptType":"shell","refuseStatus":"INVALID_ARGUMENT","catalogVersion":1,"script":"echo denied; exit 1"}]}"#;
        m.install(data, &sha(data), &[], 0).unwrap();
        assert!(matches!(m.pre(&ctx).await, Err(HookError::Rejected {
            message, status: StatusCode::InvalidArgument, ..
        }) if message == "Blocked by a Command Hook: denied"));
        assert!(
            m.pre(&ctx)
                .await
                .unwrap_err()
                .to_string()
                .contains("denied")
        );
        drop(m);
        let m = Managed::open(path.clone(), "identity", true).unwrap();
        assert!(
            m.pre(&ctx)
                .await
                .unwrap_err()
                .to_string()
                .contains("denied")
        );
        let empty = br#"{"format":1,"rules":[]}"#;
        m.install(empty, &sha(empty), &[], 0).unwrap();
        m.pre(&ctx).await.unwrap();
        drop(m);
        Managed::open(path.clone(), "identity", false)
            .unwrap()
            .pre(&ctx)
            .await
            .unwrap();
        assert!(
            Managed::open(path, "identity", true)
                .unwrap()
                .pre(&ctx)
                .await
                .is_err()
        );
    }
}

#[cfg(all(test, unix))]
#[tokio::test]
async fn incompatible_never_applies_a_subset() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("managed-hooks");
    let m = Managed::open(path.clone(), "identity", true).unwrap();
    let ctx = HookContext::builder()
        .correlation_id("test")
        .repository(Default::default())
        .user("alice")
        .hook_point(lore_server::hooks::HookPoint::BranchPush)
        .build();
    assert!(m.target(None).is_none());
    m.pre(&ctx).await.unwrap();
    let data = br#"{"format":1,"rules":[]}"#;
    let mut t = CommandTarget {
        protocol: 1,
        digest: sha(data),
        ..Default::default()
    };
    let epoch = m.target(Some(&t)).unwrap();
    assert!(m.pre(&ctx).await.is_err());
    m.install(data, &t.digest, &[], epoch).unwrap();
    m.finish(epoch, Ok(()));
    m.pre(&ctx).await.unwrap();
    t.blocked_pre.push("BranchPush".into());
    t.incompatible_ids.push("a".into());
    assert!(m.target(Some(&t)).is_none());
    assert!(m.pre(&ctx).await.is_err());
    assert_eq!(m.report().error_code, "incompatible");
    #[cfg(target_os = "linux")]
    assert!(!m.report().os_version.is_empty());
    drop(m);
    let m = Managed::open(path.clone(), "identity", true).unwrap();
    m.target(None);
    assert!(m.pre(&ctx).await.is_err());
    t.blocked_pre.clear();
    t.incompatible_ids.clear();
    let epoch = m.target(Some(&t)).unwrap();
    m.install(data, &t.digest, &[], epoch).unwrap();
    m.finish(epoch, Ok(()));
    m.pre(&ctx).await.unwrap();
    drop(m);
    let m = Managed::open(path, "changed", true).unwrap();
    m.target(None);
    assert!(m.pre(&ctx).await.is_err());
}

#[test]
fn disconnected_pull_cannot_commit() {
    let dir = tempfile::tempdir().unwrap();
    let m = Managed::open(dir.path().join("managed-hooks"), "id", true).unwrap();
    let data = br#"{"format":1,"rules":[]}"#;
    let t = CommandTarget {
        protocol: 1,
        digest: sha(data),
        ..Default::default()
    };
    let epoch = m.target(Some(&t)).unwrap();
    m.disconnected();
    assert_eq!(m.install(data, &t.digest, &[], epoch), Err("stale"));
    m.finish(epoch, Err("stale"));
    assert!(m.report().applied_digest.is_empty());
    assert_ne!(m.target(Some(&t)), Some(epoch));
}

#[cfg(all(test, unix))]
#[test]
fn shared_manifest_and_native_refusals() {
    let dir = tempfile::tempdir().unwrap();
    let data = include_str!("../tests/data/managed-v1.json");
    assert_eq!(
        sha(data.as_bytes()),
        "66eff453cff24030f5ce4600304160ead828e0511f64ae1abc5622ef4b3b3583"
    );
    for code in [
        "PERMISSION_DENIED",
        "INVALID_ARGUMENT",
        "FAILED_PRECONDITION",
        "RESOURCE_EXHAUSTED",
        "ABORTED",
        "INTERNAL",
        "UNAVAILABLE",
    ] {
        let body = data.replace("INVALID_ARGUMENT", code);
        let bytes = body.as_bytes();
        let loaded = build(dir.path(), bytes, &sha(bytes)).unwrap();
        assert_eq!(loaded.count, 1);
    }
    for invalid in [
        data.replace("INVALID_ARGUMENT", "OK"),
        data.replace("pre", "post"),
        data.replace("\"a\"", "\"../a\""),
        data.replace("shell", "powershell"),
        data.replace("exit 1", "if then"),
    ] {
        let bytes = invalid.as_bytes();
        assert!(build(dir.path(), bytes, &sha(bytes)).is_err());
    }
    assert!(build(dir.path(), data.as_bytes(), &sha(b"")).is_err());
}

#[cfg(all(test, unix))]
#[tokio::test]
async fn live_lease_survives_replacement_and_syntax_check_has_no_side_effects() {
    let dir = tempfile::tempdir().unwrap();
    let root = dir.path().join("managed-hooks");
    let m = Arc::new(Managed::open(root.clone(), "test", true).unwrap());
    let file = dir.path().join("started");
    let mut value: serde_json::Value =
        serde_json::from_str(include_str!("../tests/data/managed-v1.json")).unwrap();
    value["rules"][0]["hookPoint"] = json!("BranchCreate");
    value["rules"][0]["script"] = json!(format!(
        "touch '{}'; sleep 1.1; echo old; exit 1",
        file.display()
    ));
    let data = serde_json::to_vec(&value).unwrap();
    m.install(&data, &sha(&data), &[], 0).unwrap();
    assert!(!file.exists());
    let ctx = HookContext::builder()
        .correlation_id("test")
        .repository(Default::default())
        .user("test")
        .hook_point(lore_server::hooks::HookPoint::BranchCreate)
        .build();
    let old = m
        .state
        .lock()
        .unwrap()
        .active
        .as_ref()
        .unwrap()
        ._files
        .0
        .clone();
    let owner = m.clone();
    let running = owner.pre(&ctx);
    tokio::pin!(running);
    tokio::select! {
    _=&mut running=>panic!("old pre exited early"),
    _=tokio::time::timeout(Duration::from_secs(2),async{while !file.exists(){tokio::time::sleep(Duration::from_millis(10)).await}})=>assert!(file.exists())
    }
    let empty = br#"{"format":1,"rules":[]}"#;
    m.install(empty, &sha(empty), &[], 0).unwrap();
    m.pre(&ctx).await.unwrap();
    assert!(old.exists());
    m.install(&data, &sha(&data), &[], 0).unwrap();
    assert!(running.await.unwrap_err().to_string().contains("old"));
    assert!(!old.exists());
    assert!(
        m.state
            .lock()
            .unwrap()
            .active
            .as_ref()
            .unwrap()
            ._files
            .0
            .is_dir()
    );
    drop(m);
    fs::write(root.join("current"), b"partial").unwrap();
    let broken = Managed::open(root, "test", true).unwrap();
    broken.target(None);
    assert!(broken.pre(&ctx).await.is_err());
}

#[cfg(all(test, unix))]
#[test]
fn cache_rejects_links_and_world_writable_directories() {
    use std::os::unix::fs::{PermissionsExt, symlink};
    let dir = tempfile::tempdir().unwrap();
    let real = dir.path().join("real");
    let link = dir.path().join("link");
    directory(&real).unwrap();
    symlink(&real, &link).unwrap();
    assert!(Managed::open(link, "id", true).is_err());
    symlink(dir.path().join("unused"), real.join("current")).unwrap();
    write(&real.join("managed"), b"managed").unwrap();
    let m = Managed::open(real.clone(), "id", true).unwrap();
    assert_eq!(m.report().error_code, "cache");
    fs::set_permissions(&real, fs::Permissions::from_mode(0o777)).unwrap();
    assert!(Managed::open(real, "id", true).is_err());
}

#[cfg(all(test, unix))]
#[tokio::test]
async fn failed_first_pull_and_downgrade_never_open_the_gate() {
    let dir = tempfile::tempdir().unwrap();
    let root = dir.path().join("managed-hooks");
    let data = include_bytes!("../tests/data/managed-v1.json");
    let target = CommandTarget {
        protocol: 1,
        digest: sha(data),
        ..Default::default()
    };
    let m = Managed::open(root.clone(), "id", true).unwrap();
    let epoch = m.target(Some(&target)).unwrap();
    m.finish(epoch, Err("download"));
    assert_eq!(m.report().error_code, "download");
    drop(m);
    let m = Managed::open(root, "id", true).unwrap();
    m.target(None);
    let ctx = HookContext::builder()
        .correlation_id("probe")
        .repository(Default::default())
        .user("alice")
        .hook_point(lore_server::hooks::HookPoint::BranchCreate)
        .build();
    assert!(m.pre(&ctx).await.is_err());
    let epoch = m.target(Some(&target)).unwrap();
    let mut manifest: serde_json::Value = serde_json::from_slice(data).unwrap();
    let mut other = manifest["rules"][0].clone();
    other["id"] = json!("duplicate");
    manifest["rules"].as_array_mut().unwrap().push(other);
    let invalid = serde_json::to_vec(&manifest).unwrap();
    assert!(m.install(&invalid, &sha(&invalid), &[], epoch).is_err());
    assert!(m.pre(&ctx).await.is_err());
    m.install(data, &target.digest, &[], epoch).unwrap();
    m.finish(epoch, Ok(()));
    m.pre(&ctx).await.unwrap();
}
