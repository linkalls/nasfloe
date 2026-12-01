NASFLOECTL_VERSION = 0.1.0
NASFLOECTL_SITE = $(BR2_EXTERNAL_NASFLOE_PATH)/../crates/nasfloectl
NASFLOECTL_SITE_METHOD = local
NASFLOECTL_LICENSE = Apache-2.0
NASFLOECTL_LICENSE_FILES = LICENSE
NASFLOECTL_DEPENDENCIES = host-rustc util-linux

define NASFLOECTL_BUILD_CMDS
	$(HOST_DIR)/bin/rustc --edition=2021 --crate-name nasfloectl \
		--target $(RUSTC_TARGET_NAME) -C linker=$(TARGET_CC) \
		-C target-feature=-crt-static -C opt-level=s -C panic=abort -C strip=symbols \
		--remap-path-prefix=$(@D)=/nasfloe $(@D)/src/main.rs \
		-o $(@D)/nasfloectl
endef

define NASFLOECTL_INSTALL_TARGET_CMDS
	$(INSTALL) -D -m 0755 $(@D)/nasfloectl $(TARGET_DIR)/usr/bin/nasfloectl
endef

$(eval $(generic-package))
