use super::FileInfo;
use anyhow::{Context, Result};
use std::{
    collections::HashSet,
    fs,
    os::unix::fs::{DirBuilderExt, MetadataExt},
    path::Path,
};

pub fn listeners(pid: u32) -> Result<HashSet<u16>> {
    let mut sockets = HashSet::new();
    for item in fs::read_dir(format!("/proc/{pid}/fd"))? {
        let link = match fs::read_link(item?.path()) {
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => continue,
            other => other?,
        };
        if let Some(s) = link
            .to_str()
            .and_then(|s| s.strip_prefix("socket:["))
            .and_then(|s| s.strip_suffix(']'))
        {
            sockets.insert(s.to_owned());
        }
    }
    let mut ports = HashSet::new();
    for row in fs::read_to_string("/proc/net/tcp")?.lines().skip(1) {
        let parts: Vec<_> = row.split_whitespace().collect();
        if parts.get(3) == Some(&"0A")
            && sockets.contains(*parts.get(9).context("Missing listener inode")?)
            && let Some(port) = parts[1].strip_prefix("0100007F:")
        {
            ports.insert(u16::from_str_radix(port, 16)?);
        }
    }
    Ok(ports)
}

pub fn file_info(path: &Path) -> Result<FileInfo> {
    let m = super::plain(path)?;
    let ns = m
        .modified()?
        .duration_since(std::time::UNIX_EPOCH)?
        .as_nanos()
        .try_into()?;
    Ok(FileInfo {
        fingerprint: [m.dev(), m.ino(), m.len(), ns],
        links: m.nlink(),
    })
}
pub fn private_new(path: &Path) -> Result<()> {
    Ok(fs::DirBuilder::new().mode(0o700).create(path)?)
}
