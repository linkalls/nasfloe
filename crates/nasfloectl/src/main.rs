// SPDX-License-Identifier: Apache-2.0
mod firmware;
mod loader_esp;
mod local;
#[cfg(all(target_os = "linux", target_arch = "x86_64"))]
mod nvme_health;
mod protection;
mod raid;
mod raid_watch;
mod recovery;

use std::fs;
use std::io::{self, Write};
use std::path::Path;

#[derive(Debug, PartialEq, Eq)]
struct Device {
    name: String,
    major: u32,
    minor: u32,
    bytes: u64,
    diskseq: u64,
    read_only: bool,
    removable: bool,
    model: Option<String>,
    serial: Option<String>,
    wwid: Option<String>,
    holders: Vec<String>,
}

fn attr(p: &Path) -> io::Result<String> {
    Ok(fs::read_to_string(p)?.trim().to_owned())
}

fn optional(p: &Path, names: &[&str]) -> io::Result<Option<String>> {
    for name in names {
        match attr(&p.join(name)) {
            Ok(v) if !v.is_empty() => return Ok(Some(v)),
            Ok(_) => (),
            Err(e) if e.kind() == io::ErrorKind::NotFound => (),
            Err(e) => return Err(e),
        }
    }
    Ok(None)
}

fn invalid(k: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, format!("invalid {k}"))
}
fn number<T: std::str::FromStr>(v: &str, k: &str) -> io::Result<T> {
    v.parse().map_err(|_| invalid(k))
}
fn flag(p: &Path, k: &str) -> io::Result<bool> {
    match attr(&p.join(k))?.as_str() {
        "0" => Ok(false),
        "1" => Ok(true),
        _ => Err(invalid(k)),
    }
}

fn device(p: &Path, name: String) -> io::Result<Device> {
    // Read identity both before and after the attributes; never use this
    // observational check as authority to open or modify a block device.
    let seq = attr(&p.join("diskseq"))?;
    let dev = attr(&p.join("dev"))?;
    let (major, minor) = dev.split_once(':').ok_or_else(|| invalid("dev"))?;
    let bytes = number::<u64>(&attr(&p.join("size"))?, "size")?
        .checked_mul(512).ok_or_else(|| invalid("size overflow"))?;
    let mut holders = fs::read_dir(p.join("holders"))?.map(|e| {
        e?.file_name().into_string().map_err(|_| invalid("holder name"))
    }).collect::<io::Result<Vec<_>>>()?;
    holders.sort();
    let d = Device {
        name, major: number(major, "major")?, minor: number(minor, "minor")?,
        bytes, diskseq: number(&seq, "diskseq")?, read_only: flag(p, "ro")?,
        removable: flag(p, "removable")?, holders,
        model: optional(p, &["device/model"])?,
        serial: optional(p, &["serial", "device/serial"])?,
        wwid: optional(p, &["wwid", "device/wwid"])?,
    };
    if attr(&p.join("diskseq"))? != seq || attr(&p.join("dev"))? != dev {
        return Err(invalid("device changed during scan"));
    }
    Ok(d)
}

fn inventory(root: &Path) -> io::Result<Vec<Device>> {
    let mut devices = Vec::new();
    for entry in fs::read_dir(root)? {
        let entry = entry?;
        let name = entry.file_name().into_string().map_err(|_| invalid("device name"))?;
        let d = device(&entry.path(), name.clone())
            .map_err(|e| io::Error::new(e.kind(), format!("{name}: {e}")))?;
        devices.push(d);
    }
    devices.sort_by(|a, b| a.name.cmp(&b.name));
    Ok(devices)
}

fn json_string(out: &mut impl Write, v: &str) -> io::Result<()> {
    write!(out, "\"")?;
    for c in v.chars() {
        match c {
            '"' => write!(out, "\\\"")?,
            '\\' => write!(out, "\\\\")?,
            '\u{0000}'..='\u{001F}' => write!(out, "\\u{:04x}", c as u32)?,
            _ => write!(out, "{c}")?,
        }
    }
    write!(out, "\"")
}

fn render(out: &mut impl Write, devices: &[Device]) -> io::Result<()> {
    write!(out, "{{\"schema\":1,\"read_only_api\":true,\"devices\":[")?;
    for (i, d) in devices.iter().enumerate() {
        if i > 0 { write!(out, ",")?; }
        write!(out, "{{\"name\":")?;
        json_string(out, &d.name)?;
        write!(out, ",\"major\":{},\"minor\":{},\"capacity_bytes\":{},\"diskseq\":{},\"kernel_read_only\":{},\"removable\":{}",
            d.major, d.minor, d.bytes, d.diskseq, d.read_only, d.removable)?;
        for (key, v) in [("model", &d.model), ("serial", &d.serial), ("wwid", &d.wwid)] {
            write!(out, ",\"{key}\":")?;
            if let Some(s) = v { json_string(out, s)?; } else { write!(out, "null")?; }
        }
        write!(out, ",\"holders\":[")?;
        for (n, holder) in d.holders.iter().enumerate() {
            if n > 0 { write!(out, ",")?; }
            json_string(out, holder)?;
        }
        write!(out, "]}}")?;
    }
    writeln!(out, "]}}")
}

fn collect(kind: local::Report, out: &mut impl Write) -> io::Result<()> {
    match kind {
        local::Report::Disks => inventory(Path::new("/sys/block")).and_then(|d| render(out, &d)),
        local::Report::Protection => protection::run(out),
        local::Report::Raid => raid::run(Path::new("/sys/block"), out),
    }
}

fn main() {
    let args = std::env::args_os().skip(1).collect::<Vec<_>>();
    let mut out = io::stdout().lock();
    let watch_args = match args.as_slice() {
        [cmd, flag, name, elapsed] if cmd == "raid-watch" && flag == "--json" =>
            Some((name.to_str().unwrap_or_else(|| usage()), elapsed.to_str().unwrap_or_else(|| usage()))),
        _ => None,
    };
    let result = if let Some((name, elapsed)) = watch_args {
        raid_watch::run(Path::new("/sys/block"), name, elapsed, &mut out)
    } else if args == ["serve-local"] {
        local::serve(collect)
    } else if args == ["protection", "--console"] {
        protection::console(&mut out)
    } else if args == ["firmware-boot", "--json"] {
        firmware::run(&mut out)
    } else if args == ["recovery", "--json"] {
        recovery::run(&mut out, recovery::Mode::Summary)
    } else if args == ["recovery", "--booted-proof", "--json"] {
        recovery::run(&mut out, recovery::Mode::BootedProof)
    } else if args == ["loader-esp", "--json"] {
        loader_esp::run(&mut out)
    } else if let [cmd, flag, id, seq] = args.as_slice() {
        match (cmd.to_str(), flag.to_str(), id.to_str(), seq.to_str()) {
            #[cfg(all(target_os = "linux", target_arch = "x86_64"))]
            (Some("nvme-health"), Some("--json"), Some(name), Some(serial)) =>
                nvme_health::run(name, serial, &mut out),
            (Some("install-preview"), Some("--json"), Some(id), Some(seq)) =>
                protection::preview(&mut out, id, seq),
            _ => usage(),
        }
    } else {
        let (kind, via_local) = match args.as_slice() {
            [cmd, flag] if flag == "--json" => (cmd, false),
            [cmd, flag, transport] if flag == "--json" && transport == "--local" => (cmd, true),
            _ => usage(),
        };
        let kind = match kind.to_str() {
            Some("disks") => local::Report::Disks,
            Some("protection") => local::Report::Protection,
            Some("raid") => local::Report::Raid,
            _ => usage(),
        };
        if via_local {
            local::request(kind, &mut out)
        } else {
            collect(kind, &mut out)
        }
    };
    if let Err(e) = result {
        eprintln!("Storage report unavailable: {e}");
        std::process::exit(1);
    }
}

fn usage() -> ! {
    eprintln!("Usage: nasfloectl <disks|protection|raid> --json [--local] | nasfloectl protection --console | nasfloectl firmware-boot --json | nasfloectl loader-esp --json | nasfloectl recovery [--booted-proof] --json | nasfloectl raid-watch --json <mdN> <seconds> | nasfloectl nvme-health --json <nvmeN> <serial> | nasfloectl serve-local | nasfloectl install-preview --json <major:minor> <diskseq>");
    std::process::exit(2);
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;

    pub(super) struct Fixture(pub(super) PathBuf);
    impl Fixture {
        pub(super) fn new(label: &str) -> Self {
            let p = std::env::temp_dir().join(format!("nasfloe-{}-{label}", std::process::id()));
            fs::create_dir(&p).unwrap();
            Self(p)
        }
        fn add(&self, name: &str, size: &str) -> PathBuf {
            let p = self.0.join(name);
            fs::create_dir_all(p.join("holders")).unwrap();
            fs::create_dir(p.join("device")).unwrap();
            for (k, v) in [("size", size), ("dev", "252:0\n"), ("diskseq", "4\n"),
                ("ro", "0\n"), ("removable", "0\n"), ("serial", "fixture\n")] {
                fs::write(p.join(k), v).unwrap();
            }
            p
        }
    }
    impl Drop for Fixture {
        fn drop(&mut self) { let _ = fs::remove_dir_all(&self.0); }
    }

    #[test]
    fn reports_sorted_whole_devices_and_active_holders() {
        let f = Fixture::new("inventory");
        let b = f.add("vdb", "1024");
        f.add("vda", "128");
        fs::create_dir(b.join("holders/md0")).unwrap();
        let found = inventory(&f.0).unwrap();
        assert_eq!(found[0].name, "vda");
        assert_eq!(found[1].bytes, 524288);
        assert_eq!(found[1].holders, ["md0"]);
        assert_eq!(found[1].serial.as_deref(), Some("fixture"));
        assert_eq!(found[1].wwid, None);
    }

    #[test]
    fn unknown_or_malformed_kernel_state_is_not_silently_dropped() {
        let f = Fixture::new("bad");
        let a = f.add("vda", "18446744073709551615");
        assert!(inventory(&f.0).unwrap_err().to_string().contains("overflow"));
        fs::write(a.join("size"), "1").unwrap();
        fs::remove_file(a.join("diskseq")).unwrap();
        assert_eq!(inventory(&f.0).unwrap_err().kind(), io::ErrorKind::NotFound);
    }

    #[test]
    fn json_escapes_quotes_controls_and_backslashes() {
        let mut b = Vec::new();
        json_string(&mut b, "a\"b\\c\n台").unwrap();
        assert_eq!(String::from_utf8(b).unwrap(), r#""a\"b\\c\u000a台""#);
    }
}
