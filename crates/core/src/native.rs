//! Generic x86_64 guests use a private overlay and a per-launch monitor.
//! A launch is published while the CPU is paused, before the first instruction.
use crate::{
    catalog::{Live, Phase},
    command, private_dir,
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

#[cfg(windows)]
fn birth(pid: u32) -> Result<Option<u64>> {
    use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
    use windows_sys::Win32::{
        Foundation::{ERROR_INVALID_PARAMETER, FILETIME, WAIT_OBJECT_0, WAIT_TIMEOUT},
        System::Threading::{
            GetProcessTimes, OpenProcess, PROCESS_QUERY_LIMITED_INFORMATION, PROCESS_SYNCHRONIZE,
            WaitForSingleObject,
        },
    };
    // SAFETY: OpenProcess returns an owned handle or null. The handle stays
    // live through both calls, with distinct writable FILETIME outputs.
    unsafe {
        let raw = OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_SYNCHRONIZE,
            0,
            pid,
        );
        if raw.is_null() {
            let err = std::io::Error::last_os_error();
            if err.raw_os_error() == Some(ERROR_INVALID_PARAMETER as i32) {
                return Ok(None);
            }
            return Err(err.into());
        }
        let handle = OwnedHandle::from_raw_handle(raw);
        match WaitForSingleObject(handle.as_raw_handle(), 0) {
            WAIT_OBJECT_0 => return Ok(None),
            WAIT_TIMEOUT => {}
            _ => return Err(std::io::Error::last_os_error().into()),
        }
        let mut start = FILETIME::default();
        if GetProcessTimes(
            handle.as_raw_handle(),
            &mut start,
            &mut FILETIME::default(),
            &mut FILETIME::default(),
            &mut FILETIME::default(),
        ) == 0
        {
            return Err(std::io::Error::last_os_error().into());
        }
        Ok(Some(
            (u64::from(start.dwHighDateTime) << 32) | u64::from(start.dwLowDateTime),
        ))
    }
}

#[cfg(target_os = "linux")]
fn birth(pid: u32) -> Result<Option<u64>> {
    let text = match fs::read_to_string(format!("/proc/{pid}/stat")) {
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        value => value?,
    };
    let fields = text
        .rsplit_once(')')
        .context("Invalid process stat")?
        .1
        .split_whitespace()
        .collect::<Vec<_>>();
    if fields.first() == Some(&"Z") {
        return Ok(None);
    }
    Ok(Some(
        fields.get(19).context("Missing process start")?.parse()?,
    ))
}

#[cfg(not(any(windows, target_os = "linux")))]
fn birth(_: u32) -> Result<Option<u64>> {
    bail!("Only Windows and Linux are supported")
}

fn record(p: &Profile) -> PathBuf {
    p.home.join("launch.json")
}

fn channel(p: &Profile, id: &str) -> Result<PathBuf> {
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
    let q = Qmp::connect(&channel(p, &r.id)?, r.pid, &r.id)?;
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

fn disk(p: &Profile, d: &Value) -> Result<PathBuf> {
    let disk = p.home.join("disk.qcow2");
    if disk.try_exists()? {
        ensure!(disk.symlink_metadata()?.is_file(), "Invalid instance disk");
        return Ok(disk);
    }
    let mut cmd = command("qemu-img");
    cmd.args(["create", "-q", "-f", "qcow2"]);
    let temp = tempfile::Builder::new()
        .prefix("disk-")
        .tempfile_in(&p.home)?
        .into_temp_path();
    if let Some(base) = d["disk_image"].as_str() {
        ensure!(Path::new(base).is_file(), "Backing image unavailable");
        cmd.args([
            "-F",
            d["format"].as_str().context("Missing disk format")?,
            "-b",
            base,
        ])
        .arg(&temp);
    } else {
        cmd.arg(&temp)
            .arg(p.disk_size.as_ref().context("Missing disk size")?);
    }
    ensure!(
        cmd.output()
            .context("qemu-img unavailable")?
            .status
            .success(),
        "Could not create the overlay. Check the image format and available disk space"
    );
    temp.persist_noclobber(&disk)?;
    Ok(disk)
}

fn escaped(path: &Path) -> Result<String> {
    Ok(path
        .to_str()
        .context("Expected UTF-8 path")?
        .replace(',', ",,"))
}

pub fn start(p: &Profile, d: &Value) -> Result<()> {
    ensure!(status(p)?.state == Phase::Stopped, "Guest is not stopped");
    let id = Uuid::new_v4().to_string();
    let socket = channel(p, &id)?;
    private_dir(&p.home)?;
    private_dir(socket.parent().context("No socket directory")?)?;
    let mut cmd = command("qemu-system-x86_64");
    cmd.args([
        "-S",
        "-uuid",
        &id,
        "-name",
        &p.name,
        "-accel",
        p.accelerator.as_deref().context("No accelerator")?,
        "-smp",
        &p.cpus.to_string(),
        "-m",
        &p.memory.to_string(),
        "-display",
        "none",
        "-monitor",
        "none",
        "-serial",
        "none",
        "-nic",
        "user,model=e1000",
        "-qmp",
        &format!("unix:{},server=on,wait=off", escaped(&socket)?),
    ]);
    if let Some(iso) = d["installer_iso"].as_str() {
        ensure!(Path::new(iso).is_file(), "Boot ISO unavailable");
        cmd.args([
            "-drive",
            &format!(
                "file={},media=cdrom,format=raw,readonly=on",
                escaped(Path::new(iso))?
            ),
            "-boot",
            "order=c,once=d",
        ]);
    }
    let image = disk(p, d)?;
    cmd.args([
        "-drive",
        &format!("file={},format=qcow2,if=ide", escaped(&image)?),
    ]);
    let log = File::options()
        .append(true)
        .create(true)
        .open(p.home.join("qemu.log"))?;
    cmd.stdin(Stdio::null())
        .stdout(log.try_clone()?)
        .stderr(log);
    #[cfg(windows)]
    {
        use std::os::windows::io::AsRawHandle;
        use std::os::windows::process::CommandExt;
        use windows_sys::Win32::Foundation::{
            HANDLE_FLAG_INHERIT, INVALID_HANDLE_VALUE, SetHandleInformation,
        };
        // A supervisor may have launched the CLI with inheritable pipes.
        // Redirecting the child stdio alone leaves those other handles open
        // in QEMU and prevents the supervisor from observing EOF.
        for raw in [
            std::io::stdin().as_raw_handle(),
            std::io::stdout().as_raw_handle(),
            std::io::stderr().as_raw_handle(),
        ] {
            if raw.is_null() || raw == INVALID_HANDLE_VALUE {
                continue;
            }
            // SAFETY: the streams retain ownership. Only the inheritance flag changes.
            unsafe {
                SetHandleInformation(raw, HANDLE_FLAG_INHERIT, 0);
            }
        }
        cmd.creation_flags(0x00000008 | 0x00000200); // detached, own process group
    }
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        cmd.process_group(0);
    }
    let pending = p.home.join("starting");
    publish(&pending, id.as_bytes(), false)?;
    let mut child = match cmd.spawn() {
        Ok(child) => child,
        Err(error) => {
            fs::remove_file(pending)?;
            return Err(error).context("Cannot launch qemu-system-x86_64");
        }
    };
    let result = (|| -> Result<()> {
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
        Ok(())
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
    let dir = tempfile::Builder::new()
        .prefix("screen-")
        .tempdir_in(&p.home)?;
    let image = dir.path().join("frame.png");
    q.execute("screendump", json!({"filename":image,"format":"png"}))?;
    ensure!(
        birth(r.pid)? == Some(r.created),
        "Guest exited during capture"
    );
    let info = image.symlink_metadata()?;
    ensure!(
        info.is_file() && info.len() <= 8 * 1024 * 1024,
        "Invalid or oversized screenshot"
    );
    Ok(fs::read(image)?)
}
