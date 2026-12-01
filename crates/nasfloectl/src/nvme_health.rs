// SPDX-License-Identifier: Apache-2.0
use std::ffi::{c_int, c_ulong};
use std::fs::{self, File, Metadata, OpenOptions};
use std::io::{self, Read, Write};
use std::os::fd::AsRawFd;
use std::os::unix::fs::{FileTypeExt, MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};

const LOG_BYTES: usize = 512;
const TIMEOUT_MS: u32 = 2_000;
const O_PATH: i32 = 0o10000000;
const O_NOFOLLOW: i32 = 0o400000;
const NVME_IOCTL_ADMIN_CMD: c_ulong = 0xc048_4e41; // Linux x86-64 _IOWR('N', 0x41, ...).

#[repr(C)]
#[derive(Default)]
struct AdminCommand {
    opcode: u8,
    flags: u8,
    reserved: u16,
    nsid: u32,
    cdw2: u32,
    cdw3: u32,
    metadata: u64,
    addr: u64,
    metadata_len: u32,
    data_len: u32,
    cdw10: u32,
    cdw11: u32,
    cdw12: u32,
    cdw13: u32,
    cdw14: u32,
    cdw15: u32,
    timeout_ms: u32,
    result: u32,
}

const _: [(); 72] = [(); std::mem::size_of::<AdminCommand>()];

extern "C" {
    fn ioctl(fd: c_int, request: c_ulong, ...) -> c_int;
}

fn health_command(log: &mut [u8; LOG_BYTES]) -> AdminCommand {
    AdminCommand {
        opcode: 0x02,   // Get Log Page
        nsid: u32::MAX, // Subsystem-wide log
        addr: log.as_mut_ptr() as u64,
        data_len: LOG_BYTES as u32,
        // NUMDL = 127, RAE = 1 (retain asynchronous events), LID = 0x02.
        cdw10: ((LOG_BYTES as u32 / 4 - 1) << 16) | (1 << 15) | 0x02,
        timeout_ms: TIMEOUT_MS,
        ..AdminCommand::default()
    }
}

fn get_health_log(controller: &File) -> io::Result<[u8; LOG_BYTES]> {
    let mut log = [0; LOG_BYTES];
    let mut cmd = health_command(&mut log);
    // SAFETY: the command has the Linux UAPI layout, and both buffers live
    // for the synchronous ioctl. The caller has verified the controller fd.
    let status = unsafe {
        ioctl(
            controller.as_raw_fd(),
            NVME_IOCTL_ADMIN_CMD,
            &mut cmd as *mut AdminCommand,
        )
    };
    match status {
        0 => Ok(log),
        n if n < 0 => Err(io::Error::last_os_error()),
        n => Err(io::Error::other(format!(
            "NVMe Get Log Page status 0x{n:x}"
        ))),
    }
}

#[derive(Debug, PartialEq, Eq)]
struct Health {
    critical_warning: u8,
    composite_temperature_kelvin: u16,
    available_spare_percent: u8,
    available_spare_threshold_percent: u8,
    percentage_used: u8,
    power_on_hours: u128,
    unsafe_shutdowns: u128,
    media_errors: u128,
    error_log_entries: u128,
}

fn parse_health(log: &[u8]) -> io::Result<Health> {
    let log: &[u8; LOG_BYTES] = log
        .try_into()
        .map_err(|_| super::invalid("NVMe log length"))?;
    if log[3] > 100 || log[4] > 100 {
        return Err(super::invalid("NVMe spare percentage"));
    }
    let counter = |offset| u128::from_le_bytes(log[offset..offset + 16].try_into().unwrap());
    Ok(Health {
        critical_warning: log[0],
        composite_temperature_kelvin: u16::from_le_bytes([log[1], log[2]]),
        available_spare_percent: log[3],
        available_spare_threshold_percent: log[4],
        percentage_used: log[5],
        power_on_hours: counter(128),
        unsafe_shutdowns: counter(144),
        media_errors: counter(160),
        error_log_entries: counter(176),
    })
}

fn valid_controller_name(name: &str) -> bool {
    name.strip_prefix("nvme")
        .and_then(|index| index.parse::<u32>().ok().map(|number| (index, number)))
        .is_some_and(|(index, number)| index == number.to_string())
}

fn valid_serial(serial: &str) -> bool {
    !serial.is_empty()
        && serial.len() <= 20
        && serial == serial.trim_matches(' ')
        && serial.bytes().all(|byte| (b' '..=b'~').contains(&byte))
}

fn read_attr(directory: &Path, name: &str) -> io::Result<String> {
    // Attribute contents are small kernel values. Strip only the sysfs
    // newline and NVMe's ASCII space padding.
    let mut value = String::new();
    File::open(directory.join(name))?
        .take(65)
        .read_to_string(&mut value)?;
    if value.len() > 64 || !value.ends_with('\n') {
        return Err(super::invalid("NVMe sysfs attribute"));
    }
    value.pop();
    Ok(value.trim_matches(' ').to_owned())
}

#[derive(Debug, PartialEq, Eq)]
struct Controller {
    major: u32,
    minor: u32,
    serial: String,
}

impl Controller {
    fn read(directory: &Path, expected_serial: &str) -> io::Result<Self> {
        if read_attr(directory, "transport")? != "pcie" || read_attr(directory, "state")? != "live"
        {
            return Err(super::invalid("expected a live PCIe NVMe controller"));
        }
        let serial = read_attr(directory, "serial")?;
        if serial != expected_serial {
            return Err(super::invalid("NVMe controller serial mismatch"));
        }
        let dev = read_attr(directory, "dev")?;
        let (major, minor) = dev
            .split_once(':')
            .ok_or_else(|| super::invalid("NVMe sysfs dev"))?;
        Ok(Self {
            major: super::number(major, "NVMe major")?,
            minor: super::number(minor, "NVMe minor")?,
            serial,
        })
    }

    fn check_node(&self, meta: &Metadata) -> io::Result<()> {
        let rdev = meta.rdev();
        // Linux dev_t encoding, including the extended major and minor bits.
        let major = ((rdev >> 8) & 0xfff) | ((rdev >> 32) & 0xffff_f000);
        let minor = (rdev & 0xff) | ((rdev >> 12) & 0xffff_ff00);
        if !meta.file_type().is_char_device()
            || (major, minor) != (self.major.into(), self.minor.into())
        {
            return Err(super::invalid("NVMe controller character node identity"));
        }
        Ok(())
    }

    fn open_node(&self, path: &Path) -> io::Result<File> {
        // O_PATH pins the inode without opening a driver. Reopen the checked
        // inode read-only via procfs so a path replacement cannot redirect it.
        let node = OpenOptions::new()
            .read(true)
            .custom_flags(O_PATH | O_NOFOLLOW)
            .open(path)?;
        self.check_node(&node.metadata()?)?;
        let controller = File::open(fd_path(&node))?;
        self.check_node(&controller.metadata()?)?;
        Ok(controller)
    }
}

fn fd_path(file: &File) -> PathBuf {
    Path::new("/proc/self/fd").join(file.as_raw_fd().to_string())
}

fn verify_controller(path: &Path, pinned: &File, identity: &Controller) -> io::Result<()> {
    let a = pinned.metadata()?;
    let b = fs::metadata(path)?;
    if (a.dev(), a.ino()) != (b.dev(), b.ino())
        || Controller::read(&fd_path(pinned), &identity.serial)? != *identity
    {
        return Err(super::invalid("NVMe controller changed during observation"));
    }
    Ok(())
}

fn render(
    out: &mut impl Write,
    name: &str,
    controller: &Controller,
    health: &Health,
) -> io::Result<()> {
    write!(out, "{{\"schema\":1,\"read_only_api\":true,\"mutations_authorized\":false,\"scope\":\"nvm_subsystem\",\"controller\":{{\"name\":")?;
    super::json_string(out, name)?;
    write!(
        out,
        ",\"major\":{},\"minor\":{},\"serial\":",
        controller.major, controller.minor
    )?;
    super::json_string(out, &controller.serial)?;
    write!(
        out,
        "}},\"smart\":{{\"critical_warning\":{},\"composite_temperature_kelvin\":",
        health.critical_warning
    )?;
    match health.composite_temperature_kelvin {
        0 => write!(out, "null")?,
        kelvin => write!(out, "{kelvin}")?,
    }
    writeln!(
        out,
        concat!(
            ",\"available_spare_percent\":{},\"available_spare_threshold_percent\":{},",
            "\"percentage_used\":{},\"power_on_hours\":\"{}\",\"unsafe_shutdowns\":\"{}\",",
            "\"media_errors\":\"{}\",\"error_log_entries\":\"{}\"}}}}"
        ),
        health.available_spare_percent,
        health.available_spare_threshold_percent,
        health.percentage_used,
        health.power_on_hours,
        health.unsafe_shutdowns,
        health.media_errors,
        health.error_log_entries
    )
}

pub(super) fn run(name: &str, serial: &str, out: &mut impl Write) -> io::Result<()> {
    if !valid_controller_name(name) || !valid_serial(serial) {
        return Err(super::invalid(
            "expected nvmeN and an exact, unpadded NVMe serial",
        ));
    }
    let sysfs = Path::new("/sys/class/nvme").join(name);
    let pinned = File::open(&sysfs)?;
    let identity = Controller::read(&fd_path(&pinned), serial)?;
    let controller = identity.open_node(&Path::new("/dev").join(name))?;
    verify_controller(&sysfs, &pinned, &identity)?;
    let log = get_health_log(&controller)?;
    verify_controller(&sysfs, &pinned, &identity)?;
    render(out, name, &identity, &parse_health(&log)?)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::tests::Fixture;

    #[test]
    fn fixed_request_matches_linux_and_nvme_layout() {
        let mut log = [0; LOG_BYTES];
        let cmd = health_command(&mut log);
        assert_eq!(std::mem::offset_of!(AdminCommand, addr), 24);
        assert_eq!(std::mem::offset_of!(AdminCommand, cdw10), 40);
        assert_eq!(std::mem::offset_of!(AdminCommand, timeout_ms), 64);
        assert_eq!(cmd.opcode, 2);
        assert_eq!(cmd.nsid, 0xffff_ffff);
        assert_eq!(cmd.addr, log.as_mut_ptr() as u64);
        assert_eq!(cmd.data_len, 512);
        assert_eq!(cmd.cdw10, 0x007f_8002);
        assert_eq!(
            [cmd.cdw11, cmd.cdw12, cmd.cdw13, cmd.cdw14, cmd.cdw15],
            [0; 5]
        );
        assert_eq!(cmd.timeout_ms, 2_000);
    }

    #[test]
    fn parses_little_endian_temperature_and_full_width_counters() {
        let mut log = [0; LOG_BYTES];
        log[..6].copy_from_slice(&[0x81, 0x2c, 1, 99, 10, 125]);
        log[128..144].copy_from_slice(&(1_u128 << 96).to_le_bytes());
        log[144..160].copy_from_slice(&3_u128.to_le_bytes());
        log[160..176].copy_from_slice(&u128::MAX.to_le_bytes());
        log[176..192].copy_from_slice(&5_u128.to_le_bytes());
        assert_eq!(
            parse_health(&log).unwrap(),
            Health {
                critical_warning: 0x81,
                composite_temperature_kelvin: 300,
                available_spare_percent: 99,
                available_spare_threshold_percent: 10,
                percentage_used: 125,
                power_on_hours: 1 << 96,
                unsafe_shutdowns: 3,
                media_errors: u128::MAX,
                error_log_entries: 5,
            }
        );
        assert!(parse_health(&log[..511]).is_err());
        assert!(parse_health(&[0; 513]).is_err());
        log[4] = 101;
        assert!(parse_health(&log).is_err());
    }

    #[test]
    fn rejects_wrong_controller_identity_and_non_device_paths() {
        for name in [
            "nvme",
            "nvme00",
            "nvme+1",
            "nvme0n1",
            "nvme0/nvme1",
            "/dev/nvme0",
            "nvme4294967296",
        ] {
            assert!(!valid_controller_name(name), "{name}");
        }
        assert!(valid_controller_name("nvme0"));
        assert!(valid_serial("QEMU Example"));
        for serial in [
            "",
            " padded",
            "padded ",
            "bad\nserial",
            "abcdefghijklmnopqrstu",
        ] {
            assert!(!valid_serial(serial), "{serial:?}");
        }

        let f = Fixture::new("nvme-identity");
        for (key, value) in [
            ("dev", "241:0\n"),
            ("serial", "TEST  \n"),
            ("transport", "pcie\n"),
            ("state", "live\n"),
        ] {
            fs::write(f.0.join(key), value).unwrap();
        }
        let pinned = File::open(&f.0).unwrap();
        let identity = Controller::read(&f.0, "TEST").unwrap();
        verify_controller(&f.0, &pinned, &identity).unwrap();
        assert!(Controller::read(&f.0, "OTHER").is_err());

        let another = f.0.join("replacement");
        fs::create_dir(&another).unwrap();
        for key in ["dev", "serial", "transport", "state"] {
            fs::copy(f.0.join(key), another.join(key)).unwrap();
        }
        assert_eq!(Controller::read(&another, "TEST").unwrap(), identity);
        assert!(verify_controller(&another, &pinned, &identity).is_err());

        let path = f.0.join("nvme0");
        fs::write(&path, "").unwrap();
        assert!(identity.open_node(&path).is_err());
        let alias = f.0.join("alias");
        std::os::unix::fs::symlink(&path, &alias).unwrap();
        assert!(identity.open_node(&alias).is_err());

        fs::write(f.0.join("dev"), "241:1\n").unwrap();
        assert!(verify_controller(&f.0, &pinned, &identity).is_err());
        fs::write(f.0.join("state"), "resetting\n").unwrap();
        assert!(Controller::read(&f.0, "TEST").is_err());
        fs::write(f.0.join("state"), "live\n").unwrap();
        fs::write(f.0.join("transport"), "tcp\n").unwrap();
        assert!(Controller::read(&f.0, "TEST").is_err());
    }

    #[test]
    fn renders_decimal_counter_strings_and_missing_temperature() {
        let mut log = [0; LOG_BYTES];
        log[160..176].copy_from_slice(&u128::MAX.to_le_bytes());
        let controller = Controller {
            major: 241,
            minor: 0,
            serial: "A\"B".into(),
        };
        let mut out = Vec::new();
        render(&mut out, "nvme0", &controller, &parse_health(&log).unwrap()).unwrap();
        let json = String::from_utf8(out).unwrap();
        assert!(json.contains(r#""serial":"A\"B""#));
        assert!(json.contains(r#""composite_temperature_kelvin":null"#));
        assert!(json.contains(r#""media_errors":"340282366920938463463374607431768211455""#));
    }
}
