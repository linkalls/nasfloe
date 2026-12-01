// SPDX-License-Identifier: Apache-2.0
//! Foreground observation of an active RAID1 array. No device opens or mutations.
use crate::{attr, invalid, json_string, number};
use std::ffi::{c_int, c_short, c_ulong};
use std::fs::File;
use std::io::{self, Read, Seek, SeekFrom, Write};
use std::os::fd::AsRawFd;
use std::path::Path;
use std::time::{Duration, Instant};

const POLLPRI: c_short = 0x002;
const POLLERR: c_short = 0x008;
const POLLHUP: c_short = 0x010;
const POLLNVAL: c_short = 0x020;

#[repr(C)]
struct PollFd {
    fd: c_int,
    events: c_short,
    revents: c_short,
}

extern "C" {
    fn poll(fds: *mut PollFd, count: c_ulong, timeout: c_int) -> c_int;
}

#[derive(Debug, PartialEq, Eq)]
struct Membership {
    expected: u32,
    missing: u32,
    action: String,
}

fn membership(block: &Path, seq: u64) -> io::Result<Membership> {
    let check = || -> io::Result<()> {
        let md = block.join("md");
        if number::<u64>(&attr(&block.join("diskseq"))?, "diskseq")? != seq ||
            attr(&md.join("level"))? != "raid1" ||
            matches!(attr(&md.join("array_state"))?.as_str(), "inactive" | "clear" | "suspended")
        { return Err(invalid("active RAID1 identity changed")); }
        Ok(())
    };
    let state = || -> io::Result<Membership> {
        let md = block.join("md");
        let expected = number(&attr(&md.join("raid_disks"))?, "raid_disks")?;
        let missing = number(&attr(&md.join("degraded"))?, "degraded")?;
        let action = attr(&md.join("sync_action"))?;
        if expected == 0 || missing > expected || action.is_empty() {
            return Err(invalid("RAID1 membership"));
        }
        Ok(Membership { expected, missing, action })
    };
    check()?;
    let result = state()?;
    if result != state()? {
        return Err(io::Error::new(io::ErrorKind::WouldBlock, "RAID1 membership is changing"));
    }
    check()?;
    Ok(result)
}

fn event(previous: &Membership, now: &Membership) -> &'static str {
    if now.expected != previous.expected {
        "membership_changed"
    } else if now.missing > previous.missing {
        "member_loss"
    } else if now.missing == 0 && now.action == "idle" &&
        (previous.missing > 0 || previous.action == "recover") {
        "membership_restored"
    } else if now.action == "recover" && previous.action != "recover" {
        "rebuild_started"
    } else {
        "membership_changed"
    }
}

fn emit(out: &mut impl Write, name: &str, seq: u64, event: &str, trigger: &str, state: Option<&Membership>) -> io::Result<()> {
    write!(out, "{{\"schema\":1,\"read_only_api\":true,\"mutations_authorized\":false,\"event\":\"{event}\",\"trigger\":\"{trigger}\",\"name\":")?;
    json_string(out, name)?;
    write!(out, ",\"diskseq\":{seq},\"membership\":")?;
    if let Some(m) = state {
        write!(out, "{{\"expected_members\":{},\"missing_members\":{},\"sync_action\":", m.expected, m.missing)?;
        json_string(out, &m.action)?;
        write!(out, "}}")?;
    } else {
        write!(out, "null")?;
    }
    writeln!(out, "}}")?;
    out.flush()
}

// Read from offset zero to acknowledge a kernfs notification. Payload
// is sampled separately with repeated consistency and identity checks.
fn acknowledge(files: &mut [File; 2]) -> io::Result<()> {
    let mut buffer = [0u8; 64];
    for f in files {
        f.seek(SeekFrom::Start(0))?;
        if f.read(&mut buffer)? == 0 { return Err(invalid("empty RAID1 event attribute")); }
    }
    Ok(())
}

pub fn run(root: &Path, name: &str, seconds: &str, out: &mut impl Write) -> io::Result<()> {
    if name.len() > 12 || !name.strip_prefix("md").is_some_and(|v|
        !v.is_empty() && v.bytes().all(|b| b.is_ascii_digit())) {
        return Err(invalid("kernel MD name"));
    }
    let seconds: u64 = number(seconds, "watch duration")?;
    if !(1..=3600).contains(&seconds) { return Err(invalid("watch duration (1–3600 seconds)")); }
    let block = root.join(name);
    let seq = number(&attr(&block.join("diskseq"))?, "diskseq")?;
    let md = block.join("md");
    if attr(&md.join("level"))? != "raid1" { return Err(invalid("RAID1 level")); }
    let mut files = [File::open(md.join("degraded"))?, File::open(md.join("sync_action"))?];
    acknowledge(&mut files)?;
    let mut current = membership(&block, seq)?;
    emit(out, name, seq, if current.missing > 0 { "initial_degraded" } else { "initial" }, "startup", Some(&current))?;

    let deadline = Instant::now() + Duration::from_secs(seconds);
    while Instant::now() < deadline {
        let ms = deadline.saturating_duration_since(Instant::now()).as_millis().clamp(1, 1000) as c_int;
        let mut fds = files.each_ref().map(|f| PollFd { fd: f.as_raw_fd(), events: POLLPRI, revents: 0 });
        let rc = unsafe { poll(fds.as_mut_ptr(), fds.len() as c_ulong, ms) };
        if rc < 0 {
            let err = io::Error::last_os_error();
            if err.kind() == io::ErrorKind::Interrupted { continue; }
            return Err(err);
        }
        let notified = fds.iter().any(|f| f.revents & (POLLPRI | POLLERR) != 0);
        let trigger = if notified { "kernel" } else { "rescan" };
        let sample = (|| {
            if fds.iter().any(|f| f.revents & (POLLHUP | POLLNVAL) != 0) {
                return Err(invalid("RAID1 event descriptor disappeared"));
            }
            if notified {
                acknowledge(&mut files)?;
            }
            membership(&block, seq)
        })();
        match sample {
            Ok(now) if now != current => {
                emit(out, name, seq, event(&current, &now), trigger, Some(&now))?;
                current = now;
            }
            Ok(_) => (),
            Err(e) if e.kind() == io::ErrorKind::WouldBlock => (),
            Err(e) => {
                emit(out, name, seq, "observation_lost", trigger, None)?;
                return Err(e);
            }
        }
    }
    emit(out, name, seq, "watch_expired", "timeout", None)
}

#[cfg(test)]
#[test]
fn loss_and_recovery_classification() {
    let row = |missing, action: &str| Membership { expected: 2, missing, action: action.into() };
    assert_eq!(event(&row(0, "idle"), &row(1, "idle")), "member_loss");
    assert_eq!(event(&row(1, "idle"), &row(1, "recover")), "rebuild_started");
    assert_eq!(event(&row(1, "recover"), &row(0, "recover")), "membership_changed");
    assert_eq!(event(&row(0, "recover"), &row(0, "idle")), "membership_restored");
    assert_eq!(event(&row(1, "idle"), &row(0, "idle")), "membership_restored");
    assert_eq!(event(&row(0, "check"), &row(0, "idle")), "membership_changed");
}
