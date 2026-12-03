// SPDX-License-Identifier: Apache-2.0
//! Foreground recovery view; never invoked by the local socket collector.
use std::fs;
use std::io::{self, Write};
use std::os::unix::process::CommandExt;
use std::path::Path;
use std::process::Command;

const HELPER: &str = "/usr/bin/nasfloe-update-status";
const UNAVAILABLE: &str = r#"{"update_apply":"unavailable","active_slot":"unknown","state":"unverified","reason":"native_observer_unavailable","settings_compatibility":"unknown"}"#;

fn report_without_helper(path: &Path, out: &mut impl Write) -> io::Result<bool> {
    match fs::symlink_metadata(path) {
        Ok(meta) if meta.is_file() => Ok(false),
        Ok(_) => Err(io::Error::other("invalid installed recovery observer")),
        Err(e) if e.kind() == io::ErrorKind::NotFound => {
            writeln!(out, "{UNAVAILABLE}")?;
            Ok(true)
        }
        Err(e) => Err(e),
    }
}

pub fn run(out: &mut impl Write) -> io::Result<()> {
    if report_without_helper(Path::new(HELPER), out)? {
        return Ok(());
    }
    // Exec the OS-installed entry point with a fixed flag only. Its exit
    // status and output pass through, with no buffering or privilege change.
    Err(Command::new(HELPER)
        .arg("--recovery-json")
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
        assert!(report_without_helper(&fixture.0.join("missing"), &mut out).unwrap());
        assert_eq!(String::from_utf8(out).unwrap(), format!("{UNAVAILABLE}\n"));
    }

    #[test]
    fn non_regular_and_dangling_helpers_are_not_reported_as_missing() {
        let fixture = crate::tests::Fixture::new("recovery-invalid");
        let helper = fixture.0.join("helper");
        let mut out = Vec::new();
        symlink(fixture.0.join("missing"), &helper).unwrap();
        assert!(report_without_helper(&helper, &mut out).is_err());
        assert!(report_without_helper(&fixture.0, &mut out).is_err());
        assert!(out.is_empty());
    }
}
