//! Private control channel for local QEMU instances. Verify the peer on the
//! connected stream before sending a command, including read-only captures.
use anyhow::{Context, Result, bail, ensure};
use serde_json::{Value, json};
use socket2::{Domain, SockAddr, Socket, Type};
use std::{
    io::{BufRead, BufReader, Write},
    path::Path,
    time::{Duration, Instant},
};

#[cfg(windows)]
fn peer_pid(socket: &Socket) -> Result<u32> {
    use std::{os::windows::io::AsRawSocket, ptr};
    use windows_sys::Win32::Networking::WinSock::{WSAGetLastError, WSAIoctl};
    let (mut pid, mut bytes) = (0u32, 0u32);
    // SAFETY: SIO_AF_UNIX_GETPEERPID (afunix.h) writes one ULONG. The socket
    // stays live and both outputs are valid for this synchronous ioctl.
    unsafe {
        if WSAIoctl(
            socket.as_raw_socket() as usize,
            0x58000100,
            ptr::null(),
            0,
            (&raw mut pid).cast(),
            4,
            &mut bytes,
            ptr::null_mut(),
            None,
        ) != 0
        {
            return Err(std::io::Error::from_raw_os_error(WSAGetLastError()).into());
        }
    }
    // Winsock may leave bytesReturned at zero on success. The kernel PID must also match the launch record below.
    ensure!(pid > 0, "Invalid peer identity");
    Ok(pid)
}

#[cfg(target_os = "linux")]
fn peer_pid(socket: &Socket) -> Result<u32> {
    use std::os::fd::AsRawFd;
    let mut cred = libc::ucred {
        pid: 0,
        uid: 0,
        gid: 0,
    };
    let mut size = std::mem::size_of_val(&cred) as libc::socklen_t;
    // SAFETY: the borrowed descriptor remains open and the buffer is sized for ucred.
    let rc = unsafe {
        libc::getsockopt(
            socket.as_raw_fd(),
            libc::SOL_SOCKET,
            libc::SO_PEERCRED,
            (&raw mut cred).cast(),
            &mut size,
        )
    };
    if rc != 0 {
        return Err(std::io::Error::last_os_error().into());
    }
    ensure!(cred.pid > 0, "Invalid peer identity");
    Ok(cred.pid as u32)
}

#[cfg(not(any(windows, target_os = "linux")))]
fn peer_pid(_: &Socket) -> Result<u32> {
    bail!("Unsupported host for local peer verification")
}

pub struct Qmp {
    socket: BufReader<Socket>,
    deadline: Instant,
    sequence: u64,
}

fn frame<R: BufRead>(reader: &mut R, mut budget: impl FnMut(&R) -> Result<()>) -> Result<Value> {
    let mut bytes = vec![];
    loop {
        budget(reader)?;
        let buf = reader.fill_buf()?;
        ensure!(!buf.is_empty(), "QMP disconnected");
        let end = buf.iter().position(|b| *b == b'\n');
        let count = end.map_or(buf.len(), |i| i + 1);
        ensure!(bytes.len() + count <= 1024 * 1024, "QMP frame too large");
        bytes.extend_from_slice(&buf[..count]);
        reader.consume(count);
        if end.is_some() {
            return Ok(serde_json::from_slice(&bytes)?);
        }
    }
}

impl Qmp {
    pub fn verified(
        path: &Path,
        pid: u32,
        verify: impl FnOnce() -> Result<()>,
        uuid: Option<&str>,
    ) -> Result<Self> {
        let socket = Socket::new(Domain::UNIX, Type::STREAM, None)?;
        socket.connect_timeout(&SockAddr::unix(path)?, Duration::from_millis(600))?;
        ensure!(peer_pid(&socket)? == pid, "QMP peer has changed");
        verify()?;
        socket.set_write_timeout(Some(Duration::from_secs(1)))?;
        let mut qmp = Self {
            socket: BufReader::new(socket),
            sequence: 0,
            deadline: Instant::now() + Duration::from_secs(3),
        };
        ensure!(qmp.read()?.get("QMP").is_some(), "Invalid QMP greeting");
        qmp.execute("qmp_capabilities", json!({}))?;
        let id = qmp.execute("query-uuid", json!({}))?;
        let actual = uuid::Uuid::parse_str(id["UUID"].as_str().context("Missing QMP UUID")?)?;
        if let Some(expected) = uuid {
            ensure!(
                uuid::Uuid::parse_str(expected)? == actual,
                "Different VM UUID"
            );
        }
        Ok(qmp)
    }

    fn read(&mut self) -> Result<Value> {
        let deadline = self.deadline;
        frame(&mut self.socket, |reader| {
            let time = deadline
                .checked_duration_since(Instant::now())
                .context("QMP request timed out")?;
            reader.get_ref().set_read_timeout(Some(time))?;
            Ok(())
        })
    }

    pub fn execute(&mut self, name: &str, args: Value) -> Result<Value> {
        self.sequence += 1;
        let request = json!({"execute":name,"arguments":args,"id":self.sequence});
        writeln!(self.socket.get_mut(), "{request}\r")?;
        loop {
            if let Some(result) = reply(self.read()?, self.sequence, name)? {
                return Ok(result);
            }
        }
    }
}

fn reply(mut value: Value, id: u64, name: &str) -> Result<Option<Value>> {
    if value["event"].is_string() {
        return Ok(None);
    }
    ensure!(
        value["id"].as_u64() == Some(id),
        "Mismatched QMP reply to {name}"
    );
    if value.get("error").is_some() {
        bail!("QMP command {name} was rejected")
    }
    Ok(Some(
        value
            .get_mut("return")
            .map(Value::take)
            .context("Incomplete QMP reply")?,
    ))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn events_do_not_satisfy_pending_requests() {
        assert!(reply(json!({"event":"STOP"}), 2, "quit").unwrap().is_none());
        assert!(reply(json!({"id":1,"return":true}), 2, "quit").is_err());
        assert!(reply(json!({"id":2,"error":{}}), 2, "quit").is_err());
        assert_eq!(
            reply(json!({"id":2,"return":{}}), 2, "quit").unwrap(),
            Some(json!({}))
        );
    }
    #[test]
    fn split_and_adjacent_frames() {
        let mut input = BufReader::with_capacity(
            3,
            b"{\"event\":\"STOP\"}\r\n{\"return\":true}\r\n".as_slice(),
        );
        assert_eq!(frame(&mut input, |_| Ok(())).unwrap()["event"], "STOP");
        assert_eq!(frame(&mut input, |_| Ok(())).unwrap()["return"], true);
    }
    #[test]
    fn rejects_truncated_or_oversized_frames() {
        assert!(frame(&mut &b"{}"[..], |_| Ok(())).is_err());
        assert!(frame(&mut vec![b'a'; 1024 * 1024 + 1].as_slice(), |_| Ok(())).is_err());
    }
}
