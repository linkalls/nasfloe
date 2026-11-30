// SPDX-License-Identifier: Apache-2.0
use super::{attr, invalid, json_string, number};
use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::io::{self, Write};
use std::os::unix::fs::{FileTypeExt, MetadataExt};
use std::path::Path;

type Id = (u32, u32);
type Graph = BTreeMap<Id, Node>;
type Findings = BTreeMap<Id, BTreeSet<&'static str>>;

#[derive(Debug, PartialEq, Eq)]
struct Node {
    name: String,
    backing: BTreeSet<Id>,
    holders: BTreeSet<Id>,
    partition: bool,
    generation: Option<u64>,
    read_only: bool,
}

fn id(s: &str) -> io::Result<Id> {
    let (a, b) = s.split_once(':').ok_or_else(|| invalid("device number"))?;
    Ok((number(a, "major")?, number(b, "minor")?))
}

fn at(path: &Path) -> io::Result<Id> {
    id(&attr(&path.join("dev"))?)
}

fn relatives(path: &Path) -> io::Result<BTreeSet<Id>> {
    fs::read_dir(path)?.map(|e| at(&e?.path())).collect()
}

fn graph(root: &Path) -> io::Result<Graph> {
    let mut g = Graph::new();
    for entry in fs::read_dir(root)? {
        let entry = entry?;
        let name = entry.file_name().into_string().map_err(|_| invalid("block name"))?;
        let p = entry.path().canonicalize()?;
        let dev = at(&p)?;
        let partition = match attr(&p.join("partition")) {
            Ok(value) => {
                if number::<u32>(&value, "partition")? == 0 {
                    return Err(invalid("partition number"));
                }
                true
            }
            Err(e) if e.kind() == io::ErrorKind::NotFound => false,
            Err(e) => return Err(e),
        };
        // Kernel partitions have a parent disk; only whole disks have diskseq.
        let (generation, backing) = if partition {
            let parent = p.parent().ok_or_else(|| invalid("partition parent"))?;
            (None, BTreeSet::from([at(parent)?]))
        } else {
            (Some(number(&attr(&p.join("diskseq"))?, "diskseq")?), relatives(&p.join("slaves"))?)
        };
        let read_only = super::flag(&p, "ro")?;
        let holders = relatives(&p.join("holders"))?;
        if at(&entry.path())? != dev || g.insert(dev, Node {
            name, backing, holders, partition, generation, read_only,
        }).is_some() {
            return Err(invalid("unstable or duplicate block device"));
        }
    }
    for (dev, node) in &g {
        for b in &node.backing {
            let parent = g.get(b).ok_or_else(|| invalid("missing backing device"))?;
            if (node.partition && parent.partition) ||
               (!node.partition && !parent.holders.contains(dev)) {
                return Err(invalid("inconsistent backing link"));
            }
        }
        for h in &node.holders {
            if !g.get(h).is_some_and(|holder| holder.backing.contains(dev)) {
                return Err(invalid("inconsistent holder link"));
            }
        }
    }
    Ok(g)
}

fn mark(g: &Graph, findings: &mut Findings, first: Id, why: &'static str) {
    let mut pending = vec![first];
    while let Some(dev) = pending.pop() {
        if findings.entry(dev).or_default().insert(why) {
            pending.extend(g[&dev].backing.iter().copied());
        }
    }
}

fn flag_existing_partitions(g: &Graph, findings: &mut Findings) {
    for (dev, node) in g {
        if node.partition {
            mark(g, findings, *dev, "existing_partition");
        }
    }
}

fn classify(g: &Graph, mounts: &str) -> io::Result<(Findings, bool, bool)> {
    let mut findings = Findings::new();
    let mut root_seen = false;
    let mut root_block_seen = false;
    let mut unresolved_block_mount = false;
    for line in mounts.lines() {
        let (pre, post) = line.split_once(" - ").ok_or_else(|| invalid("mountinfo separator"))?;
        let fields: Vec<_> = pre.split_ascii_whitespace().collect();
        let fs: Vec<_> = post.split_ascii_whitespace().collect();
        if fields.len() < 6 || fs.len() != 3 {
            return Err(invalid("mountinfo fields"));
        }
        let dev = id(fields[2])?;
        let target = fields[4];
        let root = target == "/";
        root_seen |= root;
        root_block_seen |= root && g.contains_key(&dev);
        // Multi-device Btrfs may have an anonymous device number and arbitrary
        // other members. The read-only report never guesses those members.
        unresolved_block_mount |= fs[0] == "btrfs" ||
            (!g.contains_key(&dev) && (dev.0 != 0 || fs[1].starts_with("/dev/")));
        if g.contains_key(&dev) {
            let why = match target {
                "/" => "mounted_root_backing",
                "/boot" | "/boot/efi" | "/efi" => "mounted_boot_path_backing",
                _ => "mounted_backing",
            };
            mark(g, &mut findings, dev, why);
        }
    }
    if !root_seen { return Err(invalid("mountinfo has no root")); }
    for (dev, node) in g {
        if !node.holders.is_empty() { mark(g, &mut findings, *dev, "active_holder_backing"); }
        if node.read_only { mark(g, &mut findings, *dev, "kernel_read_only"); }
    }
    flag_existing_partitions(g, &mut findings);
    Ok((findings, root_block_seen, unresolved_block_mount))
}

// A swap file's backing can involve multiple devices, and its string path
// may be inaccessible in this namespace. Only resolve direct block swap.
fn classify_swaps(
    g: &Graph,
    swaps: &str,
    resolve: impl Fn(&Path) -> Option<Id>,
) -> io::Result<(BTreeSet<Id>, bool)> {
    let mut lines = swaps.lines();
    if !lines.next().is_some_and(|h| h.split_ascii_whitespace()
        .eq(["Filename", "Type", "Size", "Used", "Priority"])) {
        return Err(invalid("swaps header"));
    }
    let mut active = BTreeSet::new();
    let mut unresolved = false;
    for line in lines {
        let fields: Vec<_> = line.split_ascii_whitespace().collect();
        if fields.len() < 5 {
            return Err(invalid("swaps fields"));
        }
        // Do not interpret kernel-escaped names, names with whitespace, or
        // deleted paths in this observer. They must not imply clearance.
        match fields.as_slice() {
            [path, "partition", _, _, _] if path.starts_with("/dev/") && !path.contains('\\') => {
                match resolve(Path::new(path)).filter(|d| g.contains_key(d)) {
                    Some(dev) => { active.insert(dev); }
                    None => unresolved = true,
                }
            }
            _ => unresolved = true,
        }
    }
    Ok((active, unresolved))
}

fn swap_id(path: &Path) -> Option<Id> {
    let meta = fs::metadata(path).ok()?;
    if !meta.file_type().is_block_device() { return None; }
    let d = meta.rdev();
    // Linux dev_t encoding used by the userspace stat interface.
    Some((
        (((d & 0x0000_0000_000f_ff00) >> 8) | ((d & 0xffff_f000_0000_0000) >> 32)) as u32,
        ((d & 0xff) | ((d & 0x0000_0fff_fff0_0000) >> 12)) as u32,
    ))
}

#[derive(PartialEq, Eq)]
struct Snapshot {
    graph: Graph,
    findings: Findings,
    root_block: bool,
    unresolved_mount: bool,
    unresolved_swap: bool,
}

fn snapshot() -> io::Result<Snapshot> {
    let sys = Path::new("/sys/class/block");
    let proc = "/proc/self/mountinfo";
    let mounts = fs::read_to_string(proc)?;
    let g = graph(sys)?;
    let (mut found, root_block, unresolved) = classify(&g, &mounts)?;
    let swap_snapshot = || classify_swaps(&g, &fs::read_to_string("/proc/swaps")?, swap_id);
    let (swaps, unresolved_swap) = swap_snapshot()?;
    for dev in &swaps { mark(&g, &mut found, *dev, "active_swap_backing"); }
    if mounts != fs::read_to_string(proc)? || g != graph(sys)? || mounts != fs::read_to_string(proc)?
        || (swaps, unresolved_swap) != swap_snapshot()? {
        return Err(invalid("block topology, mounts or swap changed during scan"));
    }
    Ok(Snapshot { graph: g, findings: found, root_block, unresolved_mount: unresolved, unresolved_swap })
}

pub fn run(out: &mut impl Write) -> io::Result<()> {
    let Snapshot { graph: g, findings: found, root_block, unresolved_mount: unresolved, unresolved_swap } = snapshot()?;
    // No firmware provenance, storage signature scan, namespace exclusivity
    // or destructive worker yet. Even an unmarked disk is unassessed.
    write!(out, "{{\"schema\":1,\"read_only_api\":true,\"mutations_authorized\":false,\"boot_media_verified\":false,\"mounted_root_block_observed\":{root_block},\"unresolved_block_mount\":{unresolved},\"unresolved_active_swap\":{unresolved_swap},\"devices\":[")?;
    for (index, (dev, node)) in g.iter().filter(|(_, n)| !n.partition).enumerate() {
        if index > 0 { write!(out, ",")?; }
        write!(out, "{{\"name\":")?;
        json_string(out, &node.name)?;
        write!(out, ",\"major\":{},\"minor\":{},\"diskseq\":{},\"status\":\"{}\",\"reasons\":[",
            dev.0, dev.1, node.generation.ok_or_else(|| invalid("diskseq"))?,
            if found.contains_key(dev) { "protected" } else { "unassessed" })?;
        for (i, reason) in found.get(dev).into_iter().flatten().enumerate() {
            if i > 0 { write!(out, ",")?; }
            json_string(out, reason)?;
        }
        write!(out, "]}}")?;
    }
    writeln!(out, "]}}")
}

// Atomic presentation: an unstable snapshot prints no disk statuses.
pub fn console(out: &mut impl Write) -> io::Result<()> {
    let first = snapshot()?;
    let loader = super::firmware::loader_partition_hint();
    let get_rows = |s: &Snapshot| -> io::Result<Vec<(Id, String, u64)>> {
        let mut rows = Vec::new();
        for (dev, node) in s.graph.iter().filter(|(_, node)| !node.partition) {
            let name = &node.name;
            if ["loop", "ram", "zram"].iter().any(|prefix| name.starts_with(prefix)) { continue; }
            if name.is_empty() || !name.bytes().all(|c| c.is_ascii_alphanumeric() || b"_.-".contains(&c)) {
                return Err(invalid("display device name"));
            }
            if rows.len() == 10 { break; }
            let path = Path::new("/sys/block").join(name);
            let sectors = number::<u64>(&attr(&path.join("size"))?, "capacity")?;
            let sequence = number::<u64>(&attr(&path.join("diskseq"))?, "diskseq")?;
            if at(&path)? != *dev || node.generation != Some(sequence) {
                return Err(invalid("changed disk identity"));
            }
            rows.push((*dev, name.clone(), sectors));
        }
        Ok(rows)
    };
    let rows = get_rows(&first)?;
    let second = snapshot()?;
    if first != second || rows != get_rows(&second)? {
        return Err(invalid("disk state changed during scan"));
    }

    match (loader, super::firmware::loader_partition_hint()) {
        (Ok(before), Ok(after)) if before == after => writeln!(out, "Loader partition ID: {after}")?,
        _ => writeln!(out, "Loader partition ID unavailable or changed.")?,
    }
    writeln!(out, "Boot disk not verified. Partition IDs can be duplicated.\n")?;
    writeln!(out, "{:<16} {:>14}  Observed status", "Device", "Capacity (MiB)")?;
    for (dev, name, sectors) in &rows {
        let reasons = first.findings.get(dev);
        let status = match reasons {
            Some(r) if r.iter().any(|x| x.starts_with("mounted") || *x == "active_swap_backing"
                || *x == "active_holder_backing") => "Protected: in use",
            Some(r) if r.contains("existing_partition") => "Protected: partitions",
            Some(_) => "Protected: read only",
            None => "Unassessed",
        };
        writeln!(out, "{:<16} {:>14}  {status}", name, sectors / 2048)?;
    }
    if rows.is_empty() { writeln!(out, "(No observed whole devices.)")?; }
    if rows.len() == 10 { writeln!(out, "(Showing at most 10 devices.)")?; }
    if first.unresolved_mount || first.unresolved_swap {
        writeln!(out, "Some mounted or swap backing devices could not be resolved.")?;
    }
    writeln!(out, "\nUnassessed does not mean empty or safe to erase.")
}

fn select(s: &Snapshot, dev: Id, seq: u64, disk: &super::Device) -> io::Result<()> {
    let node = s.graph.get(&dev).ok_or_else(|| invalid("unknown disk identity"))?;
    if node.partition || node.generation != Some(seq) || (disk.major, disk.minor) != dev
        || disk.diskseq != seq || node.read_only != disk.read_only || node.name != disk.name
    {
        return Err(invalid("disk identity changed or is not a whole disk"));
    }
    Ok(())
}

// A diagnostic only. No open of /dev, stage, confirmation, or format path.
pub fn preview(out: &mut impl Write, requested: &str, generation: &str) -> io::Result<()> {
    let dev = id(requested)?;
    let seq = number::<u64>(generation, "disk sequence number")?;
    if seq == 0 { return Err(invalid("disk sequence number")); }
    let first = snapshot()?;
    let node = first.graph.get(&dev).filter(|n| !n.partition && n.generation == Some(seq))
        .ok_or_else(|| invalid("unknown or stale whole-disk identity"))?;
    let disk = super::device(&Path::new("/sys/block").join(&node.name), node.name.clone())?;
    select(&first, dev, seq, &disk)?;
    let s = snapshot()?;
    let disk_again = super::device(&Path::new("/sys/block").join(&node.name), node.name.clone())?;
    if first.graph != s.graph || first.findings != s.findings
        || first.root_block != s.root_block || first.unresolved_mount != s.unresolved_mount
        || first.unresolved_swap != s.unresolved_swap || disk != disk_again {
        return Err(invalid("disk state changed during preview"));
    }
    write!(out, "{{\"schema\":1,\"read_only_api\":true,\"install_allowed\":false,\"boot_media_verified\":false,\"signature_scan_performed\":false,\"unresolved_block_mount\":{},\"unresolved_active_swap\":{},\"observed_protection_reasons\":[",
        s.unresolved_mount, s.unresolved_swap)?;
    for (i, reason) in s.findings.get(&dev).into_iter().flatten().enumerate() {
        if i > 0 { write!(out, ",")?; }
        json_string(out, reason)?;
    }
    write!(out, "],\"selection\":")?;
    // Keep the existing inventory format and escaping for device details.
    let mut inventory = Vec::new();
    super::render(&mut inventory, &[disk])?;
    out.write_all(inventory.strip_suffix(b"\n").ok_or_else(|| invalid("preview inventory"))?)?;
    writeln!(out, "}}")
}

#[cfg(test)]
mod tests {
    use super::*;
    fn node(name: &str, backing: &[Id], holders: &[Id], partition: bool) -> Node {
        Node { name: name.into(), backing: backing.iter().copied().collect(),
            holders: holders.iter().copied().collect(), partition,
            generation: (!partition).then_some(1), read_only: false }
    }

    #[test]
    fn follows_partition_md_and_dm_backing_without_tainting_another_disk() {
        let (boot, esp, a, ap, b, md, dm, spare) =
            ((8,0), (8,1), (8,16), (8,17), (8,32), (9,0), (253,0), (8,48));
        let g = Graph::from([
            (boot, node("sda", &[], &[], false)), (esp, node("sda1", &[boot], &[], true)),
            (a, node("sdb", &[], &[], false)), (ap, node("sdb1", &[a], &[md], true)),
            (b, node("sdc", &[], &[md], false)), (md, node("md0", &[ap,b], &[dm], false)),
            (dm, node("dm-0", &[md], &[], false)), (spare, node("sdd", &[], &[], false)),
        ]);
        let (f, root, uncertain) = classify(&g,
            "1 0 253:0 / / ro - ext4 /dev/dm-0 ro\n2 1 8:1 / /boot/efi rw - vfat /dev/sda1 rw").unwrap();
        assert!(root && !uncertain);
        for d in [a,b,md,dm] { assert!(f[&d].contains("mounted_root_backing")); }
        assert!(f[&boot].contains("mounted_boot_path_backing"));
        assert!(f[&boot].contains("existing_partition"));
        assert!(f[&a].contains("existing_partition"));
        assert!(!f[&b].contains("existing_partition"));
        assert!(!f.contains_key(&spare));
    }

    #[test]
    fn anonymous_root_unknown_block_and_btrfs_are_not_resolved_by_guessing() {
        let g = Graph::new();
        let root = "1 0 0:1 / / rw - tmpfs rootfs rw";
        assert!(!classify(&g, root).unwrap().1);
        for mount in [
            "2 1 8:7 / /other rw - ext4 /dev/sda7 rw",
            "2 1 0:3 / /other rw - btrfs /dev/multi rw",
        ] { assert!(classify(&g, &format!("{root}\n{mount}")).unwrap().2); }
        assert!(classify(&g, "").is_err());
        assert!(classify(&g, "1 0 0:1 / / rw - broken").is_err());
    }

    #[test]
    fn detects_block_swap_and_flags_unresolved_without_guessing() {
        let (disk, part) = ((8,0), (8,1));
        let g = Graph::from([
            (disk, node("sda", &[], &[], false)),
            (part, node("sda1", &[disk], &[], true)),
        ]);
        let header = "Filename Type Size Used Priority\n";
        let resolve = |path: &Path| (path == Path::new("/dev/sda1")).then_some(part);
        assert_eq!(classify_swaps(&g, header, resolve).unwrap(), (BTreeSet::new(), false));
        let swap = format!("{header}/dev/sda1 partition 100 0 -2\n");
        let (active, unknown) = classify_swaps(&g, &swap, resolve).unwrap();
        assert!(!unknown);
        let mut f = Findings::new();
        for dev in active { mark(&g, &mut f, dev, "active_swap_backing"); }
        assert!(f[&disk].contains("active_swap_backing"));
        for row in [
            "/dev/absent partition 100 0 -2",
            "/data/swapfile file 100 0 -2",
            "/etc/with spaces file 100 0 -2",
            "/dev/alias\\040path partition 100 0 -2",
        ] {
            let (a, u) = classify_swaps(&g, &format!("{header}{row}\n"), resolve).unwrap();
            assert!(a.is_empty() && u);
        }
        assert!(classify_swaps(&g, "bad header\n", resolve).is_err());
    }
}
