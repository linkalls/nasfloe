// SPDX-License-Identifier: Apache-2.0
//! Read-only correlation of a boot loader hint, not boot provenance.

use std::ffi::{c_char, c_int, c_ulong, c_void, CStr};
use std::fs::{self, File, OpenOptions};
use std::io::{self, Write};
use std::os::fd::AsRawFd;
use std::os::unix::fs::{FileTypeExt, MetadataExt, OpenOptionsExt};
use std::path::Path;

const ESP_TYPE: &[u8] = b"c12a7328-f81f-11d2-ba4b-00a0c93ec93b";
const BLKGETDISKSEQ: c_ulong = 0x8008_1280; // Linux x86_64 _IOR(0x12, 128, __u64).
const O_NOFOLLOW: i32 = 0o400000;
const O_NONBLOCK: i32 = 0o4000;

type Handle = *mut c_void;
#[link(name = "blkid")]
extern "C" {
    fn blkid_new_probe() -> Handle;
    fn blkid_free_probe(pr: Handle);
    fn blkid_probe_set_device(pr: Handle, fd: c_int, off: i64, size: i64) -> c_int;
    fn blkid_probe_get_partitions(pr: Handle) -> Handle;
    fn blkid_partlist_get_table(list: Handle) -> Handle;
    fn blkid_parttable_get_type(table: Handle) -> *const c_char;
    fn blkid_partlist_numof_partitions(list: Handle) -> c_int;
    fn blkid_partlist_get_partition(list: Handle, index: c_int) -> Handle;
    fn blkid_partition_get_partno(part: Handle) -> c_int;
    fn blkid_partition_get_uuid(part: Handle) -> *const c_char;
    fn blkid_partition_get_type_string(part: Handle) -> *const c_char;
    fn blkid_partition_get_start(part: Handle) -> i64;
    fn blkid_partition_get_size(part: Handle) -> i64;
}

extern "C" {
    fn ioctl(fd: c_int, request: c_ulong, ...) -> c_int;
}

// libblkid does not own the supplied descriptor. Keeping the borrow in the
// wrapper also keeps the descriptor live until after blkid_free_probe().
struct Probe<'a>(Handle, &'a File);
impl Drop for Probe<'_> {
    fn drop(&mut self) { unsafe { blkid_free_probe(self.0) }; }
}

#[derive(Debug, PartialEq, Eq, PartialOrd, Ord)]
struct Partition {
    number: u32,
    start: u64,
    length: u64,
}

#[derive(Debug, PartialEq, Eq)]
struct Disk {
    name: String,
    major: u32,
    minor: u32,
    diskseq: u64,
    capacity_sectors: u64,
    partitions: Vec<Partition>,
}

fn snapshot(root: &Path) -> io::Result<Vec<Disk>> {
    let mut result = Vec::new();
    for entry in fs::read_dir(root)? {
        let entry = entry?;
        let name = entry.file_name().into_string().map_err(|_| super::invalid("block name"))?;
        let p = entry.path();
        let dev = super::attr(&p.join("dev"))?;
        let (major, minor) = dev.split_once(':').ok_or_else(|| super::invalid("block dev"))?;
        let diskseq = super::attr(&p.join("diskseq"))?;
        let capacity_sectors = super::number(&super::attr(&p.join("size"))?, "block size")?;
        let mut partitions = Vec::new();
        for entry in fs::read_dir(&p)? {
            let dir = entry?.path();
            if !fs::symlink_metadata(&dir)?.is_dir() { continue; }
            let number = match super::attr(&dir.join("partition")) {
                Ok(x) => super::number(&x, "partition number")?,
                Err(e) if e.kind() == io::ErrorKind::NotFound => continue,
                Err(e) => return Err(e),
            };
            let start: u64 = super::number(&super::attr(&dir.join("start"))?, "partition start")?;
            let length: u64 = super::number(&super::attr(&dir.join("size"))?, "partition length")?;
            if number == 0 || start == 0 || length == 0
                || !start.checked_add(length).is_some_and(|end| end <= capacity_sectors)
            { return Err(super::invalid("kernel partition geometry")); }
            partitions.push(Partition { number, start, length });
        }
        partitions.sort();
        if partitions.windows(2).any(|p| p[0].number == p[1].number) {
            return Err(super::invalid("duplicate kernel partition number"));
        }
        if dev != super::attr(&p.join("dev"))? || diskseq != super::attr(&p.join("diskseq"))? {
            return Err(super::invalid("block object changed during scan"));
        }
        result.push(Disk {
            name, major: super::number(major, "block major")?,
            minor: super::number(minor, "block minor")?,
            diskseq: super::number(&diskseq, "disk sequence")?, capacity_sectors, partitions,
        });
    }
    result.sort_by(|a, b| a.name.cmp(&b.name));
    Ok(result)
}

fn disk_identity(fd: &File, dev: &Disk) -> io::Result<()> {
    let meta = fd.metadata()?;
    let rdev = meta.rdev();
    // Linux dev_t encoding. Do not assume major/minor fit in 8 bits.
    let major = ((rdev >> 8) & 0xfff) | ((rdev >> 32) & 0xffff_f000);
    let minor = (rdev & 0xff) | ((rdev >> 12) & 0xffff_ff00);
    if !meta.file_type().is_block_device() ||
        (major, minor) != (u64::from(dev.major), u64::from(dev.minor))
    { return Err(super::invalid("block node identity")); }
    let mut seq = 0u64;
    if unsafe { ioctl(fd.as_raw_fd(), BLKGETDISKSEQ, &mut seq as *mut u64) } != 0 {
        return Err(io::Error::last_os_error());
    }
    if seq != dev.diskseq { return Err(super::invalid("block node changed")); }
    Ok(())
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct Match {
    major: u32,
    minor: u32,
    diskseq: u64,
    partition: u32,
    efi_type: bool,
}

fn disk_matches(disk: &Disk, dev_root: &Path, hint: &str) -> io::Result<Vec<Match>> {
    let path = dev_root.join(&disk.name);
    if !fs::symlink_metadata(&path)?.file_type().is_block_device() {
        return Err(super::invalid("expected direct block node"));
    }
    let fd = OpenOptions::new().read(true).custom_flags(O_NOFOLLOW | O_NONBLOCK).open(path)?;
    disk_identity(&fd, disk)?;
    let matches = probe(&fd, disk, hint)?;
    disk_identity(&fd, disk)?;
    Ok(matches)
}

fn probe(fd: &File, disk: &Disk, hint: &str) -> io::Result<Vec<Match>> {
    // All pointers below belong to the probe and are inspected or copied
    // before it is freed. Never call a libblkid accessor with a null handle.
    unsafe {
        let handle = blkid_new_probe();
        if handle.is_null() { return Err(super::invalid("partition probe allocation")); }
        let pr = Probe(handle, fd);
        if blkid_probe_set_device(pr.0, pr.1.as_raw_fd(), 0, 0) != 0 {
            return Err(super::invalid("partition probe descriptor"));
        }
        let list = blkid_probe_get_partitions(pr.0);
        if list.is_null() { return Err(super::invalid("unreadable partition list")); }
        let table = blkid_partlist_get_table(list);
        if table.is_null() { return Err(super::invalid("unreadable partition table")); }
        let kind = blkid_parttable_get_type(table);
        if kind.is_null() || CStr::from_ptr(kind).to_bytes() != b"gpt" {
            return Err(super::invalid("non-GPT partitioned device"));
        }
        let count = blkid_partlist_numof_partitions(list);
        if usize::try_from(count).ok() != Some(disk.partitions.len()) {
            return Err(super::invalid("partition count disagrees with kernel"));
        }
        let mut seen = Vec::new();
        let mut result = Vec::new();
        for i in 0..count {
            let part = blkid_partlist_get_partition(list, i);
            if part.is_null() { return Err(super::invalid("unreadable GPT entry")); }
            let number = u32::try_from(blkid_partition_get_partno(part))
                .map_err(|_| super::invalid("GPT partition number"))?;
            let start = u64::try_from(blkid_partition_get_start(part))
                .map_err(|_| super::invalid("GPT partition start"))?;
            let length = u64::try_from(blkid_partition_get_size(part))
                .map_err(|_| super::invalid("GPT partition length"))?;
            seen.push(Partition { number, start, length });
            let uuid = blkid_partition_get_uuid(part);
            let kind = blkid_partition_get_type_string(part);
            if uuid.is_null() || kind.is_null() { return Err(super::invalid("GPT entry identifiers")); }
            if CStr::from_ptr(uuid).to_bytes().eq_ignore_ascii_case(hint.as_bytes()) {
                result.push(Match {
                    major: disk.major, minor: disk.minor,
                    diskseq: disk.diskseq, partition: number,
                    efi_type: CStr::from_ptr(kind).to_bytes().eq_ignore_ascii_case(ESP_TYPE),
                });
            }
        }
        seen.sort();
        if seen != disk.partitions { return Err(super::invalid("GPT geometry disagrees with kernel")); }
        Ok(result)
    }
}

fn candidates(disks: &[Disk], hint: &str) -> io::Result<Vec<Match>> {
    let mut result = Vec::new();
    for d in disks.iter().filter(|d| !d.partitions.is_empty()) {
        let matches = disk_matches(d, Path::new("/dev"), hint)
            .map_err(|e| io::Error::new(e.kind(), format!("{}: {e}", d.name)))?;
        result.extend(matches);
    }
    Ok(result)
}

fn classify(found: &[Match]) -> (&'static str, Option<&Match>) {
    match found {
        [] => ("no_match", None),
        [m] if m.efi_type => ("unique_visible_esp", Some(m)),
        [_] => ("match_is_not_esp", None),
        _ => ("ambiguous_partition_uuid", None),
    }
}

fn observe() -> (&'static str, Option<Match>) {
    let Ok(hint) = super::firmware::loader_partition_hint() else {
        return ("loader_hint_unavailable", None);
    };
    let root = Path::new("/sys/block");
    let scan = || {
        let before = snapshot(root)?;
        let first = candidates(&before, &hint)?;
        let second = candidates(&before, &hint)?;
        if first != second || before != snapshot(root)? ||
            super::firmware::loader_partition_hint()? != hint {
            return Ok::<_, io::Error>(("observation_changed", None));
        }
        let (status, selected) = classify(&first);
        Ok((status, selected.cloned()))
    };
    scan().unwrap_or_else(|e| {
        eprintln!("Loader ESP scan incomplete: {e}");
        ("scan_incomplete", None)
    })
}

pub fn run(out: &mut impl Write) -> io::Result<()> {
    let (status, candidate) = observe();
    write!(out, "{{\"schema\":1,\"read_only_api\":true,\"boot_media_verified\":false,\"mutations_authorized\":false,\"status\":\"{status}\",\"protected_candidate\":")?;
    if let Some(m) = candidate {
        write!(out, "{{\"major\":{},\"minor\":{},\"diskseq\":{},\"partition\":{}}}", m.major, m.minor, m.diskseq, m.partition)?;
    } else {
        write!(out, "null")?;
    }
    writeln!(out, "}}")
}

#[cfg(test)]
#[test]
fn a_duplicate_is_ambiguous_even_if_only_one_has_esp_type() {
    let a = Match { major: 8, minor: 0, diskseq: 1, partition: 1, efi_type: true };
    let b = Match { major: 8, minor: 16, diskseq: 2, partition: 1, efi_type: false };
    assert_eq!(classify(&[]).0, "no_match");
    assert_eq!(classify(std::slice::from_ref(&a)).0, "unique_visible_esp");
    assert_eq!(classify(std::slice::from_ref(&b)), ("match_is_not_esp", None));
    assert_eq!(classify(&[a, b]), ("ambiguous_partition_uuid", None));
}
