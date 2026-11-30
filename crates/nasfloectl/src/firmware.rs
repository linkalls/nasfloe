// SPDX-License-Identifier: Apache-2.0

//! Conservative diagnostics only: BootCurrent names the firmware option, not
//! necessarily the disk containing the running OS (e.g. after chainloading).

use std::fs::{self, File};
use std::io::{self, Read, Write};
use std::path::Path;

const GLOBAL: &str = "8be4df61-93ca-11d2-aa0d-00e098032b8c";
const LIMIT: u64 = 65536;

#[derive(Debug, PartialEq, Eq)]
struct Gpt {
    partition: u32,
    start_lba: u64,
    length_lba: u64,
    guid: String,
}

fn malformed() -> io::Error { super::invalid("UEFI load option") }

fn variable(root: &Path, name: &str) -> io::Result<Vec<u8>> {
    let mut buffer = Vec::new();
    File::open(root.join(format!("{name}-{GLOBAL}")))?
        .take(LIMIT + 1).read_to_end(&mut buffer)?;
    if buffer.len() < 4 || buffer.len() as u64 > LIMIT { return Err(malformed()); }
    Ok(buffer.split_off(4))
}

fn guid(b: &[u8]) -> String {
    format!(
        "{:08x}-{:04x}-{:04x}-{:02x}{:02x}-{:02x}{:02x}{:02x}{:02x}{:02x}{:02x}",
        u32::from_le_bytes(b[0..4].try_into().unwrap()),
        u16::from_le_bytes(b[4..6].try_into().unwrap()),
        u16::from_le_bytes(b[6..8].try_into().unwrap()),
        b[8], b[9], b[10], b[11], b[12], b[13], b[14], b[15],
    )
}

// Only one device path with one unambiguous GPT Hard Drive node supplies a hint.
fn gpt(data: &[u8]) -> io::Result<Option<Gpt>> {
    let length = u16::from_le_bytes(data.get(4..6).ok_or_else(malformed)?
        .try_into().unwrap()) as usize;
    let skip = data[6..].chunks_exact(2).position(|pair| pair == [0, 0])
        .ok_or_else(malformed)?;
    let start = 6 + 2 * (skip + 1);
    let mut path = data.get(start..start + length).ok_or_else(malformed)?;
    if path.is_empty() { return Ok(None); }
    let (mut hint, mut hard_drive_count, mut complex) = (None, 0, false);
    loop {
        let header = path.get(..4).ok_or_else(malformed)?;
        let len = u16::from_le_bytes([header[2], header[3]]) as usize;
        let node = path.get(..len).filter(|n| n.len() >= 4).ok_or_else(malformed)?;
        path = &path[len..];
        match (node[0], node[1]) {
            (0x7f, 0xff) if len == 4 => {
                complex |= !path.is_empty();
                if path.is_empty() { break; }
            }
            (0x7f, 0x01) if len == 4 => complex = true,
            (0x7f, _) => return Err(malformed()),
            (0x04, 0x01) => {
                hard_drive_count += 1;
                if len != 42 { return Err(malformed()); }
                if node[40..42] == [2, 2] {
                    let partition = u32::from_le_bytes(node[4..8].try_into().unwrap());
                    let start_lba = u64::from_le_bytes(node[8..16].try_into().unwrap());
                    let length_lba = u64::from_le_bytes(node[16..24].try_into().unwrap());
                    if partition == 0 || start_lba == 0 || length_lba == 0
                        || start_lba.checked_add(length_lba - 1).is_none()
                        || node[24..40].iter().all(|&x| x == 0)
                    { return Err(malformed()); }
                    hint = Some(Gpt { partition, start_lba, length_lba, guid: guid(&node[24..40]) });
                }
            }
            _ => (),
        }
    }
    Ok(if !complex && hard_drive_count == 1 { hint } else { None })
}

const LOADER_ID: &str = "LoaderDevicePartUUID-4a67b082-0a4c-41cf-b6c7-440b29bb8c4f";

// GRUB BLI's volatile variable is an unauthenticated diagnostic. This reader
// does not match it to any physical or Linux device.
pub fn loader_partition_hint() -> io::Result<String> {
    let mut buffer = Vec::with_capacity(79);
    File::open(Path::new("/sys/firmware/efi/efivars").join(LOADER_ID))?
        .take(79).read_to_end(&mut buffer)?;
    parse_loader_partition(&buffer)
}

fn parse_loader_partition(raw: &[u8]) -> io::Result<String> {
    if raw.len() != 78 || raw[..4] != [6, 0, 0, 0] || raw[76..] != [0, 0] {
        return Err(malformed());
    }
    let mut uuid = String::with_capacity(36);
    for (i, unit) in raw[4..76].chunks_exact(2).enumerate() {
        let c = unit[0];
        if unit[1] != 0 || if matches!(i, 8 | 13 | 18 | 23) { c != b'-' }
                          else { !c.is_ascii_hexdigit() } {
            return Err(malformed());
        }
        uuid.push(c.to_ascii_lowercase() as char);
    }
    if !uuid.bytes().any(|x| x != b'-' && x != b'0') { return Err(malformed()); }
    Ok(uuid)
}

#[cfg(test)]
#[test]
fn loader_partition_string_is_strict_and_bounded() {
    let input = "39175C7F-BA95-448F-AF96-45AB79699F11";
    let raw = [6, 0, 0, 0].into_iter()
        .chain(input.encode_utf16().flat_map(u16::to_le_bytes))
        .chain([0, 0]).collect::<Vec<_>>();
    assert_eq!(parse_loader_partition(&raw).unwrap(), input.to_ascii_lowercase());
    assert!(parse_loader_partition(&raw[..77]).is_err());
    for (offset, value) in [(0, 7), (4, 27), (5, 1), (20, b'1'), (76, 1)] {
        let mut bad = raw.clone();
        bad[offset] = value;
        assert!(parse_loader_partition(&bad).is_err());
    }
    let null = [6, 0, 0, 0].into_iter()
        .chain("00000000-0000-0000-0000-000000000000".encode_utf16().flat_map(u16::to_le_bytes))
        .chain([0, 0]).collect::<Vec<_>>();
    assert!(parse_loader_partition(&null).is_err());
}

pub fn run(out: &mut impl Write) -> io::Result<()> {
    let firmware = Path::new("/sys/firmware/efi");
    let root = firmware.join("efivars");
    let mut entry = None;
    let mut hint = None;
    let status = match fs::metadata(firmware) {
        Err(e) if e.kind() == io::ErrorKind::NotFound => "uefi_not_observed",
        Err(_) => "firmware_unreadable",
        Ok(_) => match variable(&root, "BootCurrent") {
            Ok(current) if current.len() == 2 => {
                let name = format!("Boot{:04X}", u16::from_le_bytes(current[..].try_into().unwrap()));
                match variable(&root, &name) {
                    Ok(option) => match gpt(&option) {
                        Ok(g) if variable(&root, "BootCurrent").ok().as_ref() == Some(&current)
                            && variable(&root, &name).ok().as_ref() == Some(&option) => {
                            entry = Some(name);
                            hint = g;
                            if hint.is_some() { "gpt_partition_hint" } else { "no_unique_gpt_hint" }
                        }
                        Ok(_) => "variables_changed_or_unreadable",
                        Err(_) => "malformed_boot_option",
                    },
                    Err(e) if e.kind() == io::ErrorKind::InvalidData => "malformed_boot_option",
                    Err(_) => "boot_option_unavailable",
                }
            }
            Ok(_) => "malformed_boot_current",
            Err(e) if e.kind() == io::ErrorKind::InvalidData => "malformed_boot_current",
            Err(_) => "boot_current_unavailable",
        },
    };
    write!(out, "{{\"schema\":1,\"read_only_api\":true,\"mutations_authorized\":false,\"boot_media_verified\":false,\"status\":\"{status}\",\"firmware_entry\":")?;
    if let Some(entry) = entry { super::json_string(out, &entry)?; } else { write!(out, "null")?; }
    write!(out, ",\"gpt_partition_hint\":")?;
    if let Some(hint) = hint {
        write!(out, "{{\"partition\":{},\"start_lba\":{},\"length_lba\":{},\"partuuid\":\"{}\"}}",
               hint.partition, hint.start_lba, hint.length_lba, hint.guid)?;
    } else { write!(out, "null")?; }
    writeln!(out, "}}")
}

#[cfg(test)]
mod tests {
    use super::*;
    const END: &[u8] = &[0x7f, 0xff, 4, 0];
    fn hd() -> Vec<u8> {
        let mut hd = vec![4, 1, 42, 0];
        hd.extend(1u32.to_le_bytes());
        hd.extend(2048u64.to_le_bytes());
        hd.extend(131072u64.to_le_bytes());
        hd.extend([0x7f, 0x5c, 0x17, 0x39, 0x95, 0xba, 0x8f, 0x44,
                   0xaf, 0x96, 0x45, 0xab, 0x79, 0x69, 0x9f, 0x11]);
        hd.extend([2, 2]);
        hd
    }
    fn option(path: &[u8]) -> Vec<u8> {
        let mut option = vec![1, 0, 0, 0];
        option.extend((path.len() as u16).to_le_bytes());
        option.extend([b'X', 0, 0, 0]);
        option.extend(path);
        option
    }

    #[test]
    fn decodes_gpt_guid_but_not_multi_instance_or_mbr() {
        let h = hd();
        let actual = gpt(&option(&[&h, END].concat())).unwrap().unwrap();
        assert_eq!(actual.guid, "39175c7f-ba95-448f-af96-45ab79699f11");
        assert_eq!((actual.partition, actual.start_lba, actual.length_lba), (1, 2048, 131072));
        let alternative: &[u8] = &[0x7f, 1, 4, 0];
        assert_eq!(gpt(&option(&[&h, alternative, &h, END].concat())).unwrap(), None);
        assert_eq!(gpt(&option(&[&h, END, &h, END].concat())).unwrap(), None);
        assert_eq!(gpt(&option(&[&h, &h, END].concat())).unwrap(), None);
        let mut mbr = h;
        mbr[40..42].copy_from_slice(&[1, 1]);
        assert_eq!(gpt(&option(&[&mbr, END].concat())).unwrap(), None);
    }

    #[test]
    fn rejects_bad_lengths_missing_end_and_invalid_geometry() {
        let path = [&hd()[..], END].concat();
        let opt = option(&path);
        for i in 0..opt.len() { assert!(gpt(&opt[..i]).is_err(), "prefix {i}"); }
        for broken in [&[4, 1, 0, 0][..], &hd()[..], &[0x7f, 0xff, 5, 0, 0][..]] {
            assert!(gpt(&option(broken)).is_err());
        }
        let mut bad = hd();
        bad[16..24].fill(0);
        assert!(gpt(&option(&[&bad, END].concat())).is_err());
    }
}
