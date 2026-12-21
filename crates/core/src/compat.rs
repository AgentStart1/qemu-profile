//! Compatibility adapter. Keep the original process verification, ownership,
//! leases and installation receipts authoritative for work and Alpine guests.
use crate::{
    Catalog, Engine, bash,
    catalog::{Live, Phase},
    command,
    profile::Profile,
    python, runtime_dir,
};
use anyhow::{Context, Result, ensure};
use serde_json::json;
use std::{
    collections::BTreeMap,
    io::Write,
    process::{Command, Stdio},
};

pub(crate) fn script(c: &Catalog, name: &str) -> Result<Command> {
    let mut cmd = command(python());
    cmd.args(["-B", "-X", "utf8"])
        .arg(runtime_dir()?.join("scripts").join(name));
    configure(c, &mut cmd);
    Ok(cmd)
}

pub(crate) fn configure(c: &Catalog, cmd: &mut Command) {
    #[cfg(windows)]
    if let Some(dir) = bash().parent() {
        let git = dir.join("../usr/bin");
        let utils = if git.join("dirname.exe").exists() {
            git
        } else {
            dir.to_owned()
        };
        let mut paths = std::env::split_paths(&std::env::var_os("PATH").unwrap_or_default())
            .collect::<Vec<_>>();
        if utils.join("dirname.exe").exists() && !paths.contains(&utils) {
            paths.push(utils);
            if let Ok(path) = std::env::join_paths(paths) {
                cmd.env("PATH", path);
            }
        }
    }
    if let Some(py) = std::env::var_os("QEMU_PROFILE_PYTHON") {
        cmd.env("QEMU_STATE_PYTHON", py);
    }
    cmd.env("QEMU_GUESTS_REGISTRY_DIR", &c.registry)
        .env("QEMU_ALPINE_BASE_DIR", &c.alpine)
        .env("QEMU_BASH_BINARY", bash())
        .env("PYTHONDONTWRITEBYTECODE", "1");
}

pub fn snapshot<'a>(
    catalog: &Catalog,
    profiles: impl Iterator<Item = &'a Profile>,
) -> Result<BTreeMap<String, Live>> {
    let mut results = BTreeMap::new();
    let mut requests = Vec::new();
    for p in profiles.filter(|p| p.engine != Engine::Disk) {
        if p.engine == Engine::Work && !p.home.join("running.json").try_exists()? {
            let retained = ["session.lock", "test-environment.lock", "stop.lock"]
                .iter()
                .any(|n| p.home.join(n).exists())
                || (p.home.is_dir()
                    && std::fs::read_dir(&p.home)?.any(|v| {
                        v.map_or(true, |e| {
                            e.file_name().to_string_lossy().starts_with("stop-")
                        })
                    }));
            let mut live = Live::new(if retained {
                Phase::RecoveryRequired
            } else {
                Phase::Stopped
            });
            live.busy = retained;
            live.dedicated = p.home.join("dedicated.json").exists();
            results.insert(p.id.clone(), live);
        } else {
            requests.push(json!({"id":p.id,"state_dir":p.home,"ssh":p.ssh,"service":p.service,"alpine":p.engine==Engine::Alpine}));
        }
    }
    if !requests.is_empty() {
        let mut child = script(catalog, "profile-bridge.py")?
            .arg("snapshot")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .context("Python 3.10+ is required to check legacy guests")?;
        let bytes = serde_json::to_vec(&requests)?;
        let written = child
            .stdin
            .take()
            .context("Missing adapter pipe")?
            .write_all(&bytes);
        let output = child.wait_with_output()?;
        written?;
        ensure!(output.status.success(), "Guest status adapter failed");
        results.append(&mut serde_json::from_slice(&output.stdout)?);
    }
    Ok(results)
}

pub fn screenshot(c: &Catalog, id: &str) -> Result<Vec<u8>> {
    let output = script(c, "profile-bridge.py")?
        .args(["screen", id])
        .output()?;
    ensure!(
        output.status.success(),
        "Cannot capture a verified guest screen"
    );
    Ok(output.stdout)
}
