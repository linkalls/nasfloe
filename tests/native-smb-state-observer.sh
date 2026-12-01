#!/bin/sh
# Added only to the test system filesystem, never shipped.
case "${1-}" in start) ;; *) exit 0 ;; esac
set -eu
trap 'echo NASFLOE_STATE_FAILED' EXIT
point=/run/nasfloe-state
if awk -v p="$point" '$5==p {found=1} END {exit !found}' /proc/self/mountinfo; then
    awk -v p="$point" '$5==p {for(i=7;i<NF;i++) if($i=="-" && $(i+1)=="ext4") ext=1;
        n=split($6,opts,","); for(i=1;i<=n;i++) has[opts[i]]=1}
        END {exit !(ext && has["ro"] && has["nosuid"] && has["nodev"] && has["noexec"])}' /proc/self/mountinfo
    if touch "$point/.nasfloe-must-not-write" 2>/dev/null; then exit 1; fi
    echo NASFLOE_STATE_READONLY_OK
else
    echo NASFLOE_STATE_ABSENT_OK
fi
trap - EXIT
