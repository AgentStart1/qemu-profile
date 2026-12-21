//! The legacy private AF_UNIX address is shared with independently running guests.
use crate::{lease, platform, private_dir, user_home};
use anyhow::{Context, Result, bail, ensure};
use socket2::{Domain, SockAddr, Socket, Type};
use std::{
    fs,
    path::{Path, PathBuf},
    time::Duration,
};

pub fn path(home: &Path, launch: &str) -> Result<PathBuf> {
    ensure!(lease::valid_hex(launch, 32), "Invalid launch identifier");
    for root in [home.join(".qmp"), user_home()?.join(".qemu-guests/qmp")] {
        let socket = root.join(launch).join("s");
        if socket.to_str().context("Invalid QMP path")?.len() < 108 {
            return Ok(socket);
        }
    }
    bail!("Use a shorter state directory for the private QMP socket")
}

pub fn create(socket: &Path) -> Result<()> {
    let dir = socket.parent().context("Missing QMP directory")?;
    private_dir(dir.parent().context("Missing QMP root")?)?;
    platform::private_new(dir)?;
    check(socket)
}

pub fn check(socket: &Path) -> Result<()> {
    let dir = socket.parent().context("Missing QMP directory")?;
    let meta = dir.symlink_metadata()?;
    ensure!(
        meta.is_dir() && !platform::redirected(&meta) && dunce::canonicalize(dir)? == dir,
        "Invalid QMP directory"
    );
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        // SAFETY: getuid takes no arguments and cannot fail.
        ensure!(
            meta.uid() == unsafe { libc::getuid() } && meta.mode() & 0o077 == 0,
            "QMP directory is not private"
        );
    }
    Ok(())
}

#[cfg(unix)]
fn socket_id(path: &Path) -> Result<(u64, u64)> {
    use std::os::unix::fs::{FileTypeExt, MetadataExt};
    let meta = path.symlink_metadata()?;
    ensure!(
        meta.file_type().is_socket(),
        "Unexpected file at QMP endpoint"
    );
    Ok((meta.dev(), meta.ino()))
}

#[cfg(windows)]
fn socket_id(path: &Path) -> Result<(u64, u64)> {
    use std::os::windows::{fs::OpenOptionsExt, io::AsRawHandle};
    use windows_sys::Win32::Storage::FileSystem::*;
    let file = fs::File::options()
        .access_mode(FILE_READ_ATTRIBUTES)
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT)
        .open(path)?;
    let mut tag = FILE_ATTRIBUTE_TAG_INFO::default();
    let mut info = BY_HANDLE_FILE_INFORMATION::default();
    // SAFETY: both queries use the same open reparse point and fully sized outputs.
    unsafe {
        if GetFileInformationByHandleEx(
            file.as_raw_handle(),
            FileAttributeTagInfo,
            (&raw mut tag).cast(),
            size_of_val(&tag) as u32,
        ) == 0
            || GetFileInformationByHandle(file.as_raw_handle(), &mut info) == 0
        {
            return Err(std::io::Error::last_os_error().into());
        }
    }
    ensure!(
        tag.ReparseTag == 0x80000023,
        "Unexpected file at QMP endpoint"
    );
    Ok((
        info.dwVolumeSerialNumber.into(),
        (u64::from(info.nFileIndexHigh) << 32) | u64::from(info.nFileIndexLow),
    ))
}

/// Only after confirmed process exit. Never unlink a regular file or live socket.
pub fn remove_socket(path: &Path) -> Result<()> {
    if !lease::exists(path)? {
        return Ok(());
    }
    let before = socket_id(path)?;
    let socket = Socket::new(Domain::UNIX, Type::STREAM, None)?;
    match socket.connect_timeout(&SockAddr::unix(path)?, Duration::from_millis(500)) {
        Err(e) if e.kind() == std::io::ErrorKind::ConnectionRefused => {}
        Err(e) if e.kind() == std::io::ErrorKind::NotFound && !lease::exists(path)? => {
            return Ok(());
        }
        Err(e) => return Err(e).context("Cannot verify stale QMP endpoint"),
        Ok(()) => bail!("QMP socket still active"),
    }
    ensure!(socket_id(path)? == before, "QMP endpoint changed");
    Ok(fs::remove_file(path)?)
}

pub fn remove(home: &Path, launch: &str) -> Result<()> {
    let socket = path(home, launch)?;
    let dir = socket.parent().context("Missing QMP directory")?;
    if !lease::exists(dir)? {
        return Ok(());
    }
    check(&socket)?;
    remove_socket(&socket)?;
    Ok(fs::remove_dir(dir)?)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn retains_unexpected_endpoint() {
        let home = tempfile::tempdir().unwrap();
        let launch = lease::token();
        let socket = path(home.path(), &launch).unwrap();
        create(&socket).unwrap();
        fs::write(&socket, b"unrelated").unwrap();
        assert!(remove(home.path(), &launch).is_err());
        assert_eq!(fs::read(&socket).unwrap(), b"unrelated");
        fs::remove_file(&socket).unwrap();
        remove(home.path(), &launch).unwrap();
    }
}
