// SPDX-License-Identifier: Apache-2.0
//! Observations only. Never opens /dev or writes an MD attribute.
use crate::{attr, invalid, json_string, number};
use std::fs;
use std::io::{self, Write};
use std::path::Path;

#[derive(Debug, PartialEq, Eq)]
struct Raid1 {
    state: String,
    expected: u32,
    missing: u32,
    action: String,
    progress: Progress,
}

#[derive(Debug, PartialEq, Eq)]
enum Progress {
    Unavailable,
    Delayed,
    Sectors(u64, u64),
}

fn progress(value: &str) -> io::Result<Progress> {
    match value {
        "none" => Ok(Progress::Unavailable),
        "delayed" => Ok(Progress::Delayed),
        _ => {
            let (done, total) = value.split_once('/').ok_or_else(|| invalid("sync_completed"))?;
            let done = number(done.trim(), "completed sectors")?;
            let total = number(total.trim(), "total sectors")?;
            if total == 0 || done > total {
                return Err(invalid("sync progress range"));
            }
            Ok(Progress::Sectors(done, total))
        }
    }
}

fn raid1(dir: &Path) -> io::Result<Raid1> {
    let identity = || -> io::Result<_> {
        Ok((attr(&dir.join("array_state"))?, attr(&dir.join("raid_disks"))?,
            attr(&dir.join("degraded"))?, attr(&dir.join("sync_action"))?))
    };
    let before = identity()?;
    let p = progress(&attr(&dir.join("sync_completed"))?)?;
    if before != identity()? {
        return Err(invalid("RAID1 state changed during scan"));
    }
    let (state, expected, missing, action) = before;
    let expected = number(&expected, "raid_disks")?;
    let missing = number(&missing, "degraded")?;
    if state.is_empty() || action.is_empty() || expected == 0 || missing > expected {
        return Err(invalid("RAID1 state"));
    }
    if action == "idle" && p != Progress::Unavailable {
        return Err(invalid("RAID1 sync changed during scan"));
    }
    Ok(Raid1 { state, expected, missing, action, progress: p })
}

pub(crate) fn run(root: &Path, out: &mut impl Write) -> io::Result<()> {
    let mut entries = fs::read_dir(root)?.collect::<io::Result<Vec<_>>>()?;
    entries.sort_by_key(|e| e.file_name());
    let mut reports = Vec::new();
    for entry in entries {
        let block = entry.path();
        let dir = block.join("md");
        match fs::metadata(&dir) {
            Ok(m) if m.is_dir() => (),
            Ok(_) => return Err(invalid("MD directory")),
            Err(e) if e.kind() == io::ErrorKind::NotFound => continue,
            Err(e) => return Err(e),
        }
        let name = entry.file_name().into_string().map_err(|_| invalid("MD name"))?;
        let seq = number::<u64>(&attr(&block.join("diskseq"))?, "diskseq")?;
        let level = attr(&dir.join("level"))?;
        let report = if level == "raid1" { Some(raid1(&dir)?) } else { None };
        if attr(&dir.join("level"))? != level
            || number::<u64>(&attr(&block.join("diskseq"))?, "diskseq")? != seq {
            return Err(invalid("MD identity changed during scan"));
        }
        reports.push((name, seq, level, report));
    }
    write!(out, "{{\"schema\":1,\"read_only_api\":true,\"arrays\":[")?;
    for (i, (name, seq, level, report)) in reports.iter().enumerate() {
        if i > 0 { write!(out, ",")?; }
        write!(out, "{{\"name\":")?;
        json_string(out, name)?;
        write!(out, ",\"diskseq\":{seq},\"level\":")?;
        json_string(out, level)?;
        write!(out, ",\"raid1\":")?;
        if let Some(r) = report {
            write!(out, "{{\"state\":")?;
            json_string(out, &r.state)?;
            write!(out, ",\"expected_members\":{},\"missing_members\":{},\"sync_action\":", r.expected, r.missing)?;
            json_string(out, &r.action)?;
            write!(out, ",\"sync_progress\":")?;
            match r.progress {
                Progress::Unavailable => write!(out, "null")?,
                Progress::Delayed => write!(out, "{{\"status\":\"delayed\"}}")?,
                Progress::Sectors(done, total) => write!(out,
                    "{{\"status\":\"measuring\",\"completed_sectors\":{done},\"total_sectors\":{total}}}")?,
            }
            write!(out, "}}")?;
        } else { write!(out, "null")?; }
        write!(out, "}}")?;
    }
    writeln!(out, "]}}")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn understands_kernel_pending_and_numeric_progress() {
        assert_eq!(progress("none").unwrap(), Progress::Unavailable);
        assert_eq!(progress("delayed").unwrap(), Progress::Delayed);
        assert_eq!(progress("8192 / 129024").unwrap(), Progress::Sectors(8192, 129024));
        for malformed in ["10 / 9", "0 / 0", "2%", "one / 3", "1 / 2 / 3"] {
            assert!(progress(malformed).is_err(), "{malformed}");
        }
    }
    #[test]
    fn unsupported_level_is_reported_and_broken_raid1_never_emits_partial_json() {
        let root = std::env::temp_dir().join(format!("nasfloe-raid-{}", std::process::id()));
        fs::create_dir(&root).unwrap();
        struct Cleanup(std::path::PathBuf);
        impl Drop for Cleanup {
            fn drop(&mut self) { let _ = fs::remove_dir_all(&self.0); }
        }
        let _cleanup = Cleanup(root.clone());
        let md = root.join("md4/md");
        fs::create_dir_all(&md).unwrap();
        fs::write(root.join("md4/diskseq"), "99").unwrap();
        fs::write(md.join("level"), "raid0").unwrap();
        let mut out = Vec::new();
        run(&root, &mut out).unwrap();
        let report = String::from_utf8(out).unwrap();
        assert!(report.contains(r#""level":"raid0","raid1":null"#));
        for (key, value) in [("level", "raid1"), ("array_state", "active"),
            ("raid_disks", "2"), ("degraded", "3"), ("sync_action", "idle"),
            ("sync_completed", "none")] {
            fs::write(md.join(key), value).unwrap();
        }
        let mut out = Vec::new();
        assert!(run(&root, &mut out).is_err());
        assert!(out.is_empty());
    }

}
