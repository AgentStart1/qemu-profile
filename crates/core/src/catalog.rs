use crate::profile::{AlpineNetwork, Profile, digest, identifier, resolve};
use crate::{Document, Engine, compat, lock, native, private_dir, publish, read_text, user_home};
use anyhow::{Context, Result, bail, ensure};
use serde::{Deserialize, Serialize};
use std::{
    collections::{BTreeMap, HashSet},
    env, fs,
    path::{Path, PathBuf},
};

#[derive(Debug, Clone)]
pub struct Catalog {
    pub root: PathBuf,
    pub registry: PathBuf,
    pub alpine: PathBuf,
}

#[derive(Serialize)]
pub struct Dashboard {
    pub machines: Vec<Machine>,
    pub warnings: Vec<String>,
}

#[derive(Debug, Serialize, Deserialize, Clone, Copy, PartialEq, Eq)]
#[serde(rename_all = "kebab-case")]
pub enum Phase {
    Stopped,
    Booting,
    Ready,
    Running,
    Paused,
    Stopping,
    RecoveryRequired,
    RuntimeUncertain,
    Unknown,
}

#[derive(Serialize, Deserialize, Debug)]
#[serde(rename_all = "camelCase")]
pub struct Live {
    pub state: Phase,
    pub pid: Option<u32>,
    pub launch: Option<String>,
    #[serde(default)]
    pub busy: bool,
    #[serde(default)]
    pub dedicated: bool,
    pub ssh_ready: Option<bool>,
    pub service_ready: Option<bool>,
    pub accelerator: Option<String>,
}

impl Live {
    pub fn new(state: Phase) -> Self {
        Self {
            state,
            pid: None,
            launch: None,
            busy: false,
            dedicated: false,
            ssh_ready: None,
            service_ready: None,
            accelerator: None,
        }
    }
}

#[derive(Serialize, Debug)]
#[serde(rename_all = "camelCase")]
pub struct Machine {
    pub id: String,
    pub name: String,
    pub engine: Engine,
    pub os: String,
    pub cpus: u32,
    pub memory: u32,
    pub ssh_port: Option<u16>,
    pub service_port: Option<u16>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub alpine_network: Option<AlpineNetwork>,
    pub qmp_port: Option<u16>,
    pub disk_size: Option<String>,
    pub disk_present: bool,
    pub graphical: bool,
    pub screen_available: bool,
    pub managed: bool,
    pub revision: Option<String>,
    pub warnings: Vec<String>,
    #[serde(flatten)]
    pub live: Live,
}

#[derive(Deserialize)]
struct RegistryRecord {
    id: String,
    name: String,
    os: String,
    graphical: bool,
    memory: u32,
    cpus: u32,
    ssh_port: u16,
    qmp_port: Option<u16>,
    appium_port: Option<u16>,
    state_dir: PathBuf,
    qmp_capture: Option<bool>,
}

pub(crate) struct Entry {
    pub profile: Profile,
    pub document: Option<Document>,
    pub capture: bool,
}

impl Entry {
    fn machine(&self, mut live: Live) -> Machine {
        let p = &self.profile;
        let screen_available = self.capture
            && p.graphical
            && matches!(
                live.state,
                Phase::Ready | Phase::Booting | Phase::Paused | Phase::Running
            )
            && live.pid.is_some();
        if live.accelerator.is_none() {
            live.accelerator = p.accelerator.clone();
        }
        Machine {
            id: p.id.clone(),
            name: p.name.clone(),
            engine: p.engine,
            os: p.os.clone(),
            cpus: p.cpus,
            memory: p.memory,
            ssh_port: p.ssh,
            service_port: p.service,
            // Discovery alone only knows the default ports, not the original profile.
            alpine_network: self
                .document
                .as_ref()
                .and(p.alpine_network.as_ref())
                .cloned(),
            qmp_port: p.qmp,
            disk_size: p.disk_size.clone(),
            disk_present: p.home.join("disk.qcow2").is_file(),
            graphical: p.graphical,
            screen_available,
            managed: self.document.is_some(),
            revision: self.document.as_ref().and_then(|d| d.revision.clone()),
            warnings: p.warnings.clone(),
            live,
        }
    }
}

fn files(dir: &Path) -> Result<Vec<PathBuf>> {
    if !dir.try_exists()? {
        return Ok(Vec::new());
    }
    let mut files = Vec::new();
    for item in fs::read_dir(dir)? {
        let item = item?;
        if item.file_type()?.is_file()
            && matches!(
                item.path().extension().and_then(|s| s.to_str()),
                Some("json" | "profile")
            )
        {
            files.push(item.path());
        }
    }
    files.sort();
    Ok(files)
}

impl Catalog {
    pub fn open() -> Result<Self> {
        let home = user_home()?;
        let dir = |key: &str, default: &str| -> Result<PathBuf> {
            let path = env::var_os(key)
                .map(PathBuf::from)
                .unwrap_or_else(|| home.join(default));
            resolve(
                path.to_str().context("Expected UTF-8 paths")?,
                &env::current_dir()?,
            )
        };
        Ok(Self {
            root: dir("QEMU_PROFILE_HOME", ".qemu-profile")?,
            registry: dir("QEMU_GUESTS_REGISTRY_DIR", ".qemu-guests/registry")?,
            alpine: dir("QEMU_ALPINE_BASE_DIR", ".qemu-alpine-docker")?,
        })
    }

    fn registered(&self, path: &Path) -> Result<Entry> {
        let r: RegistryRecord = serde_json::from_str(&read_text(path)?)?;
        ensure!(
            r.state_dir.is_absolute()
                && r.id == identifier(&r.state_dir)
                && path.file_stem().and_then(|s| s.to_str()) == Some(&r.id),
            "Registry ID mismatch"
        );
        ensure!(
            r.cpus > 0 && r.memory > 0 && r.ssh_port > 0,
            "Invalid registry metadata"
        );
        Ok(Entry {
            document: None,
            capture: r.qmp_capture.unwrap_or(true),
            profile: Profile {
                id: r.id,
                name: r.name,
                os: r.os,
                home: r.state_dir,
                engine: Engine::Work,
                cpus: r.cpus,
                memory: r.memory,
                graphical: r.graphical,
                ssh: Some(r.ssh_port),
                qmp: r.qmp_port,
                service: r.appium_port,
                alpine_network: None,
                disk_size: None,
                accelerator: None,
                warnings: vec![],
            },
        })
    }

    fn managed(&self, path: &Path) -> Result<Entry> {
        let mut doc = Document::load(path)?;
        let profile = self.parse(&doc)?;
        ensure!(
            self.path(&profile) == path,
            "Profile identity changed outside the catalog"
        );
        doc.revision = Some(digest(doc.text()?));
        Ok(Entry {
            profile,
            document: Some(doc),
            capture: true,
        })
    }

    pub(crate) fn path(&self, p: &Profile) -> PathBuf {
        self.root
            .join("profiles")
            .join(&p.id)
            .with_extension(if p.engine == Engine::Alpine {
                "profile"
            } else {
                "json"
            })
    }

    fn entries(&self, warnings: &mut Vec<String>) -> Result<BTreeMap<String, Entry>> {
        let mut map = BTreeMap::new();
        for path in files(&self.registry)? {
            match self.registered(&path) {
                Ok(e) => {
                    map.insert(e.profile.id.clone(), e);
                }
                Err(err) => warnings.push(format!("Invalid registry entry · {err}")),
            }
        }
        for path in files(&self.root.join("profiles"))? {
            match self.managed(&path) {
                Ok(mut e) => {
                    if let Some(old) = map.get(&e.profile.id) {
                        if old.profile.os != e.profile.os
                            || old.profile.graphical != e.profile.graphical
                            || e.profile.engine != Engine::Work
                        {
                            warnings.push(format!(
                                "{} · registration differs from saved profile",
                                old.profile.name
                            ));
                            continue;
                        }
                        e.capture = old.capture;
                    }
                    map.insert(e.profile.id.clone(), e);
                }
                Err(err) => warnings.push(format!(
                    "{} · {err}",
                    path.file_name().unwrap_or_default().to_string_lossy()
                )),
            }
        }
        let default = self.alpine.join("vms/alpine-docker");
        if default.is_dir() && !map.contains_key(&identifier(&default)) {
            let doc = Document {
                engine: Engine::Alpine,
                data: crate::profile::default_alpine()?,
                revision: None,
            };
            let p = self.parse(&doc)?;
            map.insert(
                p.id.clone(),
                Entry {
                    profile: p,
                    document: None,
                    capture: false,
                },
            );
        }
        Ok(map)
    }

    pub(crate) fn reserved_ports(&self) -> Result<HashSet<u16>> {
        Ok(self
            .entries(&mut vec![])?
            .values()
            .flat_map(|v| [v.profile.ssh, v.profile.qmp, v.profile.service])
            .flatten()
            .collect())
    }

    pub(crate) fn find(&self, key: &str) -> Result<Entry> {
        let mut map = self.entries(&mut vec![])?;
        if let Some(entry) = map.remove(key) {
            return Ok(entry);
        }
        let mut matches = map.into_values().filter(|v| v.profile.name == key);
        let e = matches.next().context("No matching machine")?;
        ensure!(
            matches.next().is_none(),
            "Ambiguous name. Use the machine ID"
        );
        Ok(e)
    }

    pub fn document(&self, key: &str) -> Result<Document> {
        self.find(key)?
            .document
            .context("Import the matching profile to manage this machine")
    }

    pub fn list(&self) -> Result<Dashboard> {
        let mut warnings = vec![];
        let map = self.entries(&mut warnings)?;
        let mut states =
            compat::snapshot(self, map.values().map(|e| &e.profile)).unwrap_or_else(|e| {
                warnings.push(format!("Compatibility status unavailable · {e:#}"));
                BTreeMap::new()
            });
        let mut machines = Vec::new();
        for entry in map.into_values() {
            let p = &entry.profile;
            let live = if p.engine == Engine::Disk {
                native::status(p).unwrap_or_else(|e| {
                    warnings.push(format!("{} · {e}", p.name));
                    Live::new(Phase::Unknown)
                })
            } else {
                states
                    .remove(&p.id)
                    .unwrap_or_else(|| Live::new(Phase::Unknown))
            };
            machines.push(entry.machine(live));
        }
        machines.sort_by_cached_key(|m| m.name.to_lowercase());
        Ok(Dashboard { machines, warnings })
    }

    pub fn status(&self, key: &str) -> Result<Machine> {
        let e = self.find(key)?;
        let live = self.live(&e.profile)?;
        Ok(e.machine(live))
    }

    pub(crate) fn live(&self, p: &Profile) -> Result<Live> {
        if p.engine == Engine::Disk {
            native::status(p)
        } else {
            compat::snapshot(self, [p].into_iter())?
                .remove(&p.id)
                .context("No runtime status")
        }
    }

    fn prepare(&self, mut doc: Document, edit: Option<&str>) -> Result<(Document, Profile)> {
        doc.normalize(&self.root.join("profiles"))?;
        let mut p = self.parse(&doc)?;
        let entries = self.entries(&mut vec![])?;
        if let Some(key) = edit {
            ensure!(
                key == p.id,
                "Changing the instance directory requires a new profile"
            );
            let old = entries.get(key).context("Profile no longer exists")?;
            let before = old.document.as_ref().context("Missing original profile")?;
            ensure!(
                before.engine == doc.engine && before.revision == doc.revision,
                "Profile changed. Reopen it before editing"
            );
            ensure!(
                old.profile.os == p.os,
                "Use a new instance for a different OS"
            );
            if p.engine == Engine::Work
                && (p.home.join("disk.qcow2").exists()
                    || self.registry.join(&p.id).with_extension("json").exists())
            {
                ensure!(
                    old.profile.graphical == p.graphical,
                    "Use a new instance for a different display mode"
                );
            }
            if p.engine == Engine::Disk && p.home.join("disk.qcow2").exists() {
                for field in ["disk_image", "format", "disk_size"] {
                    ensure!(
                        before.data[field] == doc.data[field],
                        "Cannot change {field} after creating a disk"
                    );
                }
            }
        } else if let Some(old) = entries.get(&p.id) {
            ensure!(old.document.is_none(), "This VM is already in your library");
            ensure!(
                old.profile.engine == p.engine
                    && old.profile.os == p.os
                    && old.profile.graphical == p.graphical,
                "Existing registration does not match this OS or display mode"
            );
            p.warnings
                .push("将关联已有实例，保留原磁盘和运行状态。".into());
        }
        if !p.home.join("running.json").exists() && p.engine != Engine::Disk {
            for port in [p.ssh, p.qmp, p.service].into_iter().flatten() {
                if std::net::TcpListener::bind(("127.0.0.1", port)).is_err() {
                    p.warnings.push(format!("本机端口 {port} 正在使用。"));
                }
            }
        }
        for entry in entries.values().filter(|v| v.profile.id != p.id) {
            let other = &entry.profile;
            ensure!(
                !p.name.eq_ignore_ascii_case(&other.name),
                "Machine name already exists"
            );
            let ports = [other.ssh, other.qmp, other.service];
            for port in [p.ssh, p.qmp, p.service].into_iter().flatten() {
                if ports.contains(&Some(port)) {
                    p.warnings
                        .push(format!("端口 {port} 也用于 {}。", other.name));
                }
            }
        }
        if p.engine == Engine::Work {
            ensure!(
                !p.home.starts_with(self.root.join("disks"))
                    && !p.home.starts_with(self.root.join("profiles"))
                    && !p.home.starts_with(self.alpine.join("vms")),
                "Reserved instance directory"
            );
        }
        ensure!(
            doc.text()?.len() <= 1024 * 1024,
            "Configuration exceeds 1 MiB"
        );
        Ok((doc, p))
    }

    pub fn preview(&self, doc: Document, edit: Option<&str>) -> Result<Machine> {
        let (doc, p) = self.prepare(doc, edit)?;
        Ok(Entry {
            profile: p,
            document: Some(doc),
            capture: false,
        }
        .machine(Live::new(Phase::Unknown)))
    }

    pub(crate) fn operation_lock(&self, id: &str) -> Result<fs::File> {
        private_dir(&self.root.join("locks"))?;
        lock(&self.root.join("locks").join(id))
    }

    pub fn save(&self, doc: Document, edit: Option<&str>) -> Result<String> {
        private_dir(&self.root)?;
        let _writer = lock(&self.root.join("catalog.lock"))?;
        let (doc, p) = self.prepare(doc, edit)?;
        let _operation = self.operation_lock(&p.id)?;
        if edit.is_some() {
            let live = self.live(&p)?;
            if live.state != Phase::Stopped || live.busy {
                bail!("Stop the VM and release its leases before editing");
            }
        }
        publish(&self.path(&p), doc.text()?.as_bytes(), edit.is_some())?;
        Ok(p.id)
    }
}
