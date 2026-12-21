//! Explicit compatibility programs. Only Alpine snapshots still use the bridge.
use crate::{Catalog, bash, catalog::Live, command, profile::Profile, python, runtime_dir};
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

pub fn alpine_status(c: &Catalog, p: &Profile) -> Result<Live> {
    let mut child = script(c, "profile-bridge.py")?
        .arg("snapshot")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .context("Alpine status requires Python 3.10+ and the compatibility runtime")?;
    let bytes = serde_json::to_vec(
        &json!([{"id":p.id,"state_dir":p.home,"ssh":p.ssh,"service":p.service,"alpine":true}]),
    )?;
    let written = child
        .stdin
        .take()
        .context("Missing adapter pipe")?
        .write_all(&bytes);
    let output = child.wait_with_output()?;
    written?;
    ensure!(output.status.success(), "Alpine status adapter failed");
    let mut live = serde_json::from_slice::<BTreeMap<String, Live>>(&output.stdout)?
        .remove(&p.id)
        .context("No Alpine status")?;
    if live.state == crate::Phase::Running
        && let Some(port) = p.service
    {
        let health = crate::services::endpoint(port, true);
        live.service_ready = Some(health == crate::Service::Ready);
        live.service_status = Some(health);
    }
    Ok(live)
}
