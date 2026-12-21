//! Generic x86_64 guests use a private overlay and a per-launch monitor.
//! A launch is published while the CPU is paused, before the first instruction.
use crate::{
    catalog::{Live, Phase},
    command,
    platform::birth,
    private_dir,
    profile::Profile,
    publish,
    qmp::Qmp,
    read_text,
};
use anyhow::{Context, Result, bail, ensure};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    fs::{self, File},
    path::{Path, PathBuf},
    process::Stdio,
    thread,
    time::{Duration, Instant},
};
use uuid::Uuid;

#[derive(Serialize, Deserialize)]
struct Launch {
    id: String,
    pid: u32,
    created: u64,
    shutting_down: bool,
}

fn record(p: &Profile) -> PathBuf {
    p.home.join("launch.json")
}

pub(crate) fn channel(p: &Profile, id: &str) -> Result<PathBuf> {
    let uuid = Uuid::parse_str(id)?;
    let path = p
        .home
        .parent()
        .context("Missing storage root")?
        .join(".qmp")
        .join(format!("{:032x}", uuid.as_u128()));
    ensure!(
        path.as_os_str().len() < 108,
        "Use a shorter QEMU_PROFILE_HOME for local QMP"
    );
    Ok(path)
}

fn current(p: &Profile) -> Result<Option<Launch>> {
    let path = record(p);
    if !path.try_exists()? {
        return Ok(None);
    }
    let launch: Launch = serde_json::from_str(&read_text(&path)?)?;
    ensure!(
        launch.pid > 0 && launch.created > 0,
        "Invalid launch record"
    );
    if birth(launch.pid)? != Some(launch.created) {
        return Ok(None);
    }
    Ok(Some(launch))
}

fn monitor(p: &Profile, r: &Launch) -> Result<Qmp> {
    let q = Qmp::verified(
        &channel(p, &r.id)?,
        r.pid,
        || {
            ensure!(birth(r.pid)? == Some(r.created), "QEMU process changed");
            Ok(())
        },
        Some(&r.id),
    )?;
    ensure!(birth(r.pid)? == Some(r.created), "QEMU process changed");
    Ok(q)
}

pub fn status(p: &Profile) -> Result<Live> {
    let Some(r) = current(p)? else {
        return Ok(Live::new(if p.home.join("starting").try_exists()? {
            Phase::RecoveryRequired
        } else {
            Phase::Stopped
        }));
    };
    let state = if r.shutting_down {
        Phase::Stopping
    } else {
        let reply = monitor(p, &r)?.execute("query-status", json!({}))?;
        if reply["running"].as_bool().context("Missing QEMU state")? {
            Phase::Running
        } else {
            Phase::Paused
        }
    };
    let mut live = Live::new(state);
    live.pid = Some(r.pid);
    live.launch = Some(r.id);
    Ok(live)
}

pub fn recover(p: &Profile, d: &Value, expected: Option<&str>) -> Result<()> {
    let path = record(p);
    let pending = p.home.join("starting");
    if !crate::lease::exists(&path)? {
        ensure!(
            expected.is_none() && !crate::lease::exists(&pending)?,
            "Unconfirmed launch. Preserve the starting marker for inspection"
        );
        return Ok(());
    }
    let r: Launch = crate::lease::read(&path)?;
    ensure!(
        r.pid > 0
            && r.created > 0
            && expected.is_none_or(|id| id == r.id)
            && birth(r.pid)? != Some(r.created),
        "Guest is active or launch changed"
    );
    if crate::lease::exists(&pending)? {
        ensure!(read_text(&pending)? == r.id, "Unconfirmed launch marker");
    }
    crate::storage::generic(p, d, false)?;
    crate::endpoint::remove_socket(&channel(p, &r.id)?)?;
    if crate::lease::exists(&pending)? {
        fs::remove_file(pending)?;
    }
    fs::remove_file(path)?;
    Ok(())
}

pub fn start(p: &Profile, d: &Value) -> Result<String> {
    ensure!(status(p)?.state == Phase::Stopped, "Guest is not stopped");
    recover(p, d, None)?;
    let id = Uuid::new_v4().to_string();
    let socket = channel(p, &id)?;
    private_dir(&p.home)?;
    private_dir(socket.parent().context("No socket directory")?)?;
    let plan = crate::Plan::disk(p, d, &id, socket.clone())?;
    plan.preflight()?;
    if let Some(iso) = d["installer_iso"].as_str() {
        crate::platform::plain(Path::new(iso)).context("Boot ISO unavailable")?;
    }
    crate::storage::generic(p, d, true)?;
    let mut cmd = command(&plan.executable);
    cmd.args(plan.args);
    let log = File::options()
        .append(true)
        .create(true)
        .open(p.home.join("qemu.log"))?;
    cmd.stdin(Stdio::null())
        .stdout(log.try_clone()?)
        .stderr(log);
    crate::platform::detach(&mut cmd)?;
    let pending = p.home.join("starting");
    publish(&pending, id.as_bytes(), false)?;
    let mut child = match cmd.spawn() {
        Ok(child) => child,
        Err(error) => {
            fs::remove_file(pending)?;
            return Err(error).context("Cannot launch qemu-system-x86_64");
        }
    };
    let result = (|| -> Result<String> {
        let r = Launch {
            id,
            pid: child.id(),
            created: birth(child.id())?.context("QEMU exited. See qemu.log")?,
            shutting_down: false,
        };
        let end = Instant::now() + Duration::from_secs(12);
        loop {
            ensure!(
                child.try_wait()?.is_none(),
                "QEMU exited during startup. See qemu.log"
            );
            ensure!(Instant::now() < end, "QMP did not appear. See qemu.log");
            if socket.try_exists()? {
                break;
            }
            thread::sleep(Duration::from_millis(35));
        }
        let mut q = monitor(p, &r)?;
        publish(&record(p), &serde_json::to_vec(&r)?, true)?;
        fs::remove_file(&pending)?;
        q.execute("cont", json!({}))?;
        Ok(r.id)
    })();
    if result.is_err() {
        // Still our own child handle. Never signal a PID read from disk.
        if child.try_wait()?.is_none() {
            child.kill()?;
            child.wait()?;
        }
        if pending.try_exists()? {
            fs::remove_file(&pending)?;
        }
    }
    #[cfg(unix)]
    if result.is_ok() {
        // A persistent GUI must reap terminated children. A short-lived CLI
        // transfers them to init when it exits.
        thread::spawn(move || child.wait());
    }
    result
}

pub fn stop(p: &Profile, expected: &str, force: bool, wait: bool) -> Result<()> {
    let mut r = current(p)?.context("No running VM")?;
    ensure!(r.id == expected, "Launch changed before shutdown");
    let mut q = monitor(p, &r)?;
    q.execute(if force { "quit" } else { "system_powerdown" }, json!({}))?;
    r.shutting_down = true;
    publish(&record(p), &serde_json::to_vec(&r)?, true)?;
    if wait || force {
        let end = Instant::now() + Duration::from_secs(if force { 10 } else { 60 });
        while birth(r.pid)? == Some(r.created) {
            if Instant::now() >= end {
                bail!("Shutdown still pending. No automatic force stop was attempted");
            }
            thread::sleep(Duration::from_millis(100));
        }
    }
    Ok(())
}

pub fn screenshot(p: &Profile, expected: Option<&str>) -> Result<Vec<u8>> {
    let r = current(p)?.context("Guest stopped")?;
    ensure!(
        expected.is_none_or(|id| id == r.id),
        "Launch changed during capture"
    );
    let mut q = monitor(p, &r)?;
    capture(&mut q, p, r.pid, r.created)
}

pub(crate) fn capture(q: &mut Qmp, p: &Profile, pid: u32, created: u64) -> Result<Vec<u8>> {
    let dir = tempfile::Builder::new()
        .prefix("screen-")
        .tempdir_in(&p.home)?;
    let image = dir.path().join("frame.png");
    q.execute("screendump", json!({"filename":image,"format":"png"}))?;
    ensure!(birth(pid)? == Some(created), "Guest exited during capture");
    let info = image.symlink_metadata()?;
    ensure!(
        info.is_file() && info.len() <= 8 * 1024 * 1024,
        "Invalid or oversized screenshot"
    );
    Ok(fs::read(image)?)
}
