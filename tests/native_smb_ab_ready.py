"""Checks for host-observed readiness on the disposable native A/B fixture."""
from native_smb_ab_trial import LOGIN, PANIC, PRIOR, TRIAL

PROMOTED = b"NASFLOE_NATIVE_HEALTH_PROMOTED"
STOCK = b"NASFLOE_STOCK_OK"
READONLY = b"NASFLOE_STATE_READONLY_OK"
SLOT_B = b"NASFLOE_NATIVE_AB_OK slot=B"


def promoted_entry(uuid_b, state_uuid, release):
    # Only load the exact key; do not interpret a state file as GRUB script.
    return f"""
        unset nasfloe_good
        if load_env -f "${{env_file}}" nasfloe_good; then
            if [ "${{nasfloe_good}}" = "{release}" ]; then
                echo {PROMOTED.decode()}
                if linux ($bootdisk,gpt4)/boot/bzImage console=ttyS0,115200n8 nasfloe_boot=native-disk nasfloe_slot=B root=PARTUUID={uuid_b} rootfstype=ext4 rootflags=noload ro rootwait nasfloe_state={state_uuid}; then
                    boot
                fi
            fi
        fi
"""


def check_missing_state(boot, command, slot, ro_root):
    boot(command, (TRIAL, slot, ro_root, b"NASFLOE_STATE_ABSENT_OK", LOGIN),
         (PROMOTED, PRIOR, PANIC, READONLY, SLOT_B), LOGIN, once=(TRIAL,))
    print("NASFLOE_NATIVE_HEALTH_REJECTED wrong_state", flush=True)


def check_health(boot, command, slot, ro_root, state, release, promoted=False, *, extra=()):
    marker = PROMOTED if promoted else TRIAL
    alternate = TRIAL if promoted else PROMOTED
    version = f"NASFLOE_NATIVE_TEST_RELEASE={release}\r\n".encode()
    return boot(command, (marker, slot, ro_root, READONLY, STOCK, state) + extra + (version, SLOT_B, LOGIN),
         (alternate, PRIOR, PANIC, b"NASFLOE_NATIVE_AB_FAILED", b"NASFLOE_STATE_FAILED",
          b"NASFLOE_STOCK_FAILED"), LOGIN, once=(marker, version))
