// SPDX-License-Identifier: Apache-2.0
//! Local, opt-in observation service. No network listener or storage writes.
use std::fs::{self, DirBuilder, Permissions};
use std::io::{self, Read, Write};
use std::os::fd::AsRawFd;
use std::os::raw::{c_int, c_void};
use std::os::unix::fs::{DirBuilderExt, PermissionsExt};
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::Path;
use std::time::Duration;

const DIR: &str = "/run/nasfloe-local";
const TIMEOUT: Duration = Duration::from_secs(2);
const MAX_RESPONSE: usize = 1024 * 1024;

// Linux asm-generic socket ABI (x86_64 and aarch64). Keep the FFI surface
// limited to credential observation, with no dependency or privilege change.
const SOL_SOCKET: c_int = 1;
const SO_PEERCRED: c_int = 17;

#[repr(C)]
struct Ucred {
    pid: c_int,
    uid: u32,
    gid: u32,
}

extern "C" {
    fn geteuid() -> u32;
    fn getsockopt(fd: c_int, level: c_int, opt: c_int, value: *mut c_void, len: *mut u32) -> c_int;
}

fn effective_uid() -> u32 {
    // SAFETY: geteuid takes no pointers and has no failure mode.
    unsafe { geteuid() }
}

fn peer_uid(stream: &UnixStream) -> io::Result<u32> {
    let mut credentials = Ucred { pid: 0, uid: u32::MAX, gid: u32::MAX };
    let requested = std::mem::size_of::<Ucred>() as u32;
    let mut size = requested;
    // SAFETY: stream keeps the fd alive. The optval points to an initialized,
    // writable repr(C) Linux ucred, with its exact byte length in socklen_t.
    let rc = unsafe {
        getsockopt(stream.as_raw_fd(), SOL_SOCKET, SO_PEERCRED,
                   std::ptr::from_mut(&mut credentials).cast(), &mut size)
    };
    if rc != 0 {
        return Err(io::Error::last_os_error());
    }
    if size != requested || credentials.pid <= 0 || credentials.uid == u32::MAX {
        return Err(io::Error::other("local peer credentials unavailable"));
    }
    Ok(credentials.uid)
}

fn require_root_peer(stream: &UnixStream) -> io::Result<()> {
    if peer_uid(stream)? != 0 {
        return Err(io::Error::new(io::ErrorKind::PermissionDenied, "local peer is not root"));
    }
    Ok(())
}

#[derive(Clone, Copy)]
pub enum Report {
    Disks = 1,
    Protection = 2,
    Raid = 3,
}
impl Report {
    pub fn from_byte(value: u8) -> Option<Self> {
        match value {
            1 => Some(Self::Disks),
            2 => Some(Self::Protection),
            3 => Some(Self::Raid),
            _ => None,
        }
    }
}

fn claim_private_dir(dir: &Path) -> io::Result<()> {
    // Kernel checks directory traversal and socket write permission at connect.
    // Refuse all pre-existing paths, including stale sockets and symlinks.
    DirBuilder::new().mode(0o700).create(dir)
}

fn bind(dir: &Path) -> io::Result<UnixListener> {
    claim_private_dir(dir)?;
    let path = dir.join("observe.sock");
    let listener = UnixListener::bind(&path)?;
    fs::set_permissions(path, Permissions::from_mode(0o600))?;
    Ok(listener)
}

fn attach_timeouts(stream: &UnixStream) -> io::Result<()> {
    stream.set_read_timeout(Some(TIMEOUT))?;
    stream.set_write_timeout(Some(TIMEOUT))
}

fn handle(mut stream: UnixStream, collect: impl FnOnce(Report, &mut Vec<u8>) -> io::Result<()>) -> io::Result<()> {
    attach_timeouts(&stream)?;
    let mut request = [0];
    stream.read_exact(&mut request)?;
    let Some(kind) = Report::from_byte(request[0]) else {
        return stream.write_all(&[1]);
    };
    let mut report = Vec::new();
    if collect(kind, &mut report).is_err() || report.len() > MAX_RESPONSE {
        return stream.write_all(&[2]);
    }
    stream.write_all(&[0])?;
    stream.write_all(&report)
}

pub fn serve(collect: impl Fn(Report, &mut Vec<u8>) -> io::Result<()>) -> io::Result<()> {
    if effective_uid() != 0 {
        return Err(io::Error::new(io::ErrorKind::PermissionDenied, "local service requires root"));
    }
    let listener = bind(Path::new(DIR))?;
    for connection in listener.incoming() {
        let stream = connection?;
        if require_root_peer(&stream).is_err() {
            continue;
        }
        // A stalled, malformed or disconnected client must not stop the server.
        let _ = handle(stream, &collect);
    }
    Ok(())
}

pub fn request(kind: Report, out: &mut impl Write) -> io::Result<()> {
    let stream = UnixStream::connect(Path::new(DIR).join("observe.sock"))?;
    require_root_peer(&stream)?;
    read_report(stream, kind, out)
}

fn read_report(mut stream: UnixStream, kind: Report, out: &mut impl Write) -> io::Result<()> {
    attach_timeouts(&stream)?;
    stream.write_all(&[kind as u8])?;
    let mut status = [0];
    stream.read_exact(&mut status)?;
    if status[0] != 0 {
        return Err(io::Error::other("local report refused or unavailable"));
    }
    let mut response = Vec::new();
    stream.take(MAX_RESPONSE as u64 + 1).read_to_end(&mut response)?;
    if response.len() > MAX_RESPONSE || response.last() != Some(&b'\n') {
        return Err(io::Error::other("local report incomplete or too large"));
    }
    out.write_all(&response)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;

    #[test]
    fn peer_identity_is_read_from_connected_socket() {
        let (a, b) = UnixStream::pair().unwrap();
        assert_eq!(peer_uid(&a).unwrap(), effective_uid());
        assert_eq!(peer_uid(&b).unwrap(), effective_uid());
        assert_eq!(require_root_peer(&a).is_ok(), effective_uid() == 0);
    }

    #[test]
    fn claims_private_directory_and_refuses_existing_paths() {
        let parent = crate::tests::Fixture::new("local-socket");
        let dir = parent.0.join("runtime");
        claim_private_dir(&dir).unwrap();
        assert_eq!(fs::metadata(&dir).unwrap().permissions().mode() & 0o777, 0o700);
        assert!(claim_private_dir(&dir).is_err());
        let link = parent.0.join("link");
        symlink(&dir, &link).unwrap();
        assert!(claim_private_dir(&link).is_err());
    }

    #[test]
    fn valid_request_and_unknown_opcode_are_independent() {
        let (mut bad_client, bad_server) = UnixStream::pair().unwrap();
        bad_client.write_all(&[255]).unwrap();
        handle(bad_server, |_, _| panic!("unknown command reached collector")).unwrap();
        let mut status = [0];
        bad_client.read_exact(&mut status).unwrap();
        assert_eq!(status, [1]);
        let (client, server) = UnixStream::pair().unwrap();
        let worker = std::thread::spawn(move || handle(server, |kind, out| {
            assert!(matches!(kind, Report::Raid));
            writeln!(out, "{{}}")
        }).unwrap());
        let mut out = Vec::new();
        read_report(client, Report::Raid, &mut out).unwrap();
        worker.join().unwrap();
        assert_eq!(out, b"{}\n");
    }

    #[test]
    fn partial_collection_never_reaches_the_client() {
        let (client, server) = UnixStream::pair().unwrap();
        let worker = std::thread::spawn(move || handle(server, |_, out| {
            out.extend_from_slice(b"partial");
            Err(io::Error::other("simulated collector failure"))
        }).unwrap());
        let mut output = Vec::new();
        assert!(read_report(client, Report::Disks, &mut output).is_err());
        worker.join().unwrap();
        assert!(output.is_empty());
    }
}
