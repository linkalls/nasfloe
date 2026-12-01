# Third-party components

Apache-2.0 covers this project's original code, not the bundled Linux kernel,
BusyBox, mdadm, e2fsprogs, acl, attr, libarchive, musl, Rust standard
library, GRUB or other
third-party code. Their
upstream licenses and accompanying notices apply. The Buildroot archive is
not vendored in this repo.

Before redistributing any image, run `./scripts/build-image.sh legal-info`.
Review the manifests, upstream license texts, corresponding source and
Buildroot output warnings. Include any necessary patches, build scripts and
source material not gathered by legal-info. Do not publish an OS binary
until this review is complete. Do not imply that a default Buildroot
legal-info tree automatically fulfills every component's obligations.
