// SPDX-License-Identifier: Apache-2.0
//! Foreground recovery view; never invoked by the local socket collector.
use std::fs;
use std::io::{self, Write};
use std::os::unix::process::CommandExt;
use std::path::Path;
use std::process::Command;

const HELPER: &str = "/usr/bin/nasfloe-update-status";
const UNAVAILABLE: &str = r#"{"update_apply":"unavailable","active_slot":"unknown","state":"unverified","reason":"native_observer_unavailable","settings_compatibility":"unknown"}"#;

const PROOF_UNAVAILABLE: &str = r#"{"schema":1,"booted_payload":"unverified","boot_attempt":"unverified","update_apply":"unavailable"}"#;

#[derive(Clone, Copy)]
pub enum Mode {
    Summary,
    BootedProof,
}

impl Mode {
    fn helper_flag(self) -> &'static str {
        match self {
            Self::Summary => "--recovery-json",
            Self::BootedProof => "--booted-proof-json",
        }
    }

    fn unavailable(self) -> &'static str {
        match self {
            Self::Summary => UNAVAILABLE,
            Self::BootedProof => PROOF_UNAVAILABLE,
        }
    }
}

fn report_without_helper(path: &Path, mode: Mode, out: &mut impl Write) -> io::Result<bool> {
    match fs::symlink_metadata(path) {
        Ok(meta) if meta.is_file() => Ok(false),
        Ok(_) => Err(io::Error::other("invalid installed recovery observer")),
        Err(e) if e.kind() == io::ErrorKind::NotFound => {
            writeln!(out, "{}", mode.unavailable())?;
            Ok(true)
        }
        Err(e) => Err(e),
    }
}

pub fn run(out: &mut impl Write, mode: Mode) -> io::Result<()> {
    if report_without_helper(Path::new(HELPER), mode, out)? {
        return Ok(());
    }
    // Exec the OS-installed entry point with a fixed flag only. Its exit
    // status and output pass through, with no buffering or privilege change.
    Err(Command::new(HELPER)
        .arg(mode.helper_flag())
        .env_clear()
        .env("PATH", "/usr/sbin:/usr/bin:/sbin:/bin")
        .env("LC_ALL", "C")
        .exec())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;

    #[test]
    fn missing_observer_is_explicitly_unavailable() {
        let fixture = crate::tests::Fixture::new("recovery-missing");
        let mut out = Vec::new();
        assert!(report_without_helper(&fixture.0.join("missing"), Mode::Summary, &mut out).unwrap());
        assert_eq!(String::from_utf8(out).unwrap(), format!("{UNAVAILABLE}\n"));
    }

    #[test]
    fn missing_proof_helper_never_reports_a_verified_attempt_or_update() {
        let fixture = crate::tests::Fixture::new("proof-missing");
        let mut out = Vec::new();
        assert!(report_without_helper(&fixture.0.join("missing"), Mode::BootedProof, &mut out).unwrap());
        assert_eq!(String::from_utf8(out).unwrap(), format!("{PROOF_UNAVAILABLE}\n"));
        assert_eq!(Mode::BootedProof.helper_flag(), "--booted-proof-json");
    }

    #[test]
    fn non_regular_and_dangling_helpers_are_not_reported_as_missing() {
        let fixture = crate::tests::Fixture::new("recovery-invalid");
        let helper = fixture.0.join("helper");
        let mut out = Vec::new();
        symlink(fixture.0.join("missing"), &helper).unwrap();
        for mode in [Mode::Summary, Mode::BootedProof] {
            assert!(report_without_helper(&helper, mode, &mut out).is_err());
            assert!(report_without_helper(&fixture.0, mode, &mut out).is_err());
        }
        assert!(out.is_empty());
    }
}
