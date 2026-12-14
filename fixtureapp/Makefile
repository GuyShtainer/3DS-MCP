#---------------------------------------------------------------------------------
# The fixture (K11-FIXTURE): our second test title, with a save, an ExtSaveDataId and one romfs file. It SHARES the test app's
# sources: the ELF is built by ../testapp/Makefile with this file's overrides (own target, own build folder, own id), so there is
# no second copy of the C. Only the packaging differs (app.rsf here: save size, ExtData, RomFs).
# Build the ELF on the PC only (devkitARM); `make cia` packs it with makerom + bannertool (no compiler needed).
#   make elf    -> 0MCPFIX.elf and 0MCPFIX.smdh in this folder (git-ignored)
#   make cia    -> 0MCPFIX.cia (git-ignored)
#---------------------------------------------------------------------------------
TESTAPP          := ../testapp
TARGET           := 0MCPFIX
BUILD_DIR        := build-fixture
APP_TITLE        := 0MCPFIX
APP_PRODUCT_CODE := CTR-P-MCPF
APP_UNIQUE_ID    := 0xF3DE9
APP_EXT_SAVE_ID  := 0xF3DE9
APP_SAVE_SIZE    := 128K
# the test app's own make variables, overridden on its command line (BUILD is a folder name inside ../testapp).
# FIXTURE=1 switches on source/fixture.c, the +fixture id and the sdmc:/3ds-mcp/fixture log folder.
# BUILD_ID=<12 lower-case hex digits> (give the HEAD commit; the PC tree has no git) ties the ELF to a commit.
APP_DESCRIPTION  := 3DS-MCP fixture title
OVERRIDES := FIXTURE=1 TARGET=../fixtureapp/$(TARGET) BUILD=$(BUILD_DIR) APP_TITLE=$(APP_TITLE) APP_PRODUCT_CODE=$(APP_PRODUCT_CODE) \
	APP_UNIQUE_ID=$(APP_UNIQUE_ID) APP_SAVE_SIZE=$(APP_SAVE_SIZE) APP_DESCRIPTION="$(APP_DESCRIPTION)" APP_AUTHOR=3DS-MCP-fixture \
	$(if $(BUILD_ID),BUILD_ID=$(BUILD_ID))

TOOLKIT_BIN := $(firstword $(wildcard $(CURDIR)/../../../tools/bin $(CURDIR)/../../tools/bin $(CURDIR)/../tools/bin))
MAKEROM     ?= $(firstword $(wildcard $(TOOLKIT_BIN)/makerom) makerom)
BANNERTOOL  ?= $(firstword $(wildcard $(TOOLKIT_BIN)/bannertool) bannertool)

.PHONY: elf cia clean

elf:
	$(MAKE) -C $(TESTAPP) 3dsx $(OVERRIDES)

cia: $(TARGET).cia

# the ELF is built on the PC only (devkitARM); a fresh tree gets this message and not "No rule to make target"
$(TARGET).elf $(TARGET).smdh: ; $(error build the ELF on the PC first: make elf)

$(TARGET).cia: $(TARGET).elf $(TARGET).smdh $(BUILD_DIR)/banner.bnr app.rsf $(wildcard romfs/*/*)
	$(MAKEROM) -f cia -o $@ -target t -exefslogo -elf $(TARGET).elf -rsf app.rsf -icon $(TARGET).smdh -banner $(BUILD_DIR)/banner.bnr \
		-DAPP_TITLE="$(APP_TITLE)" -DAPP_PRODUCT_CODE="$(APP_PRODUCT_CODE)" -DAPP_UNIQUE_ID=$(APP_UNIQUE_ID) \
		-DAPP_SYSTEM_MODE=64MB -DAPP_SYSTEM_MODE_EXT=124MB -DAPP_SAVE_SIZE=$(APP_SAVE_SIZE) -DAPP_EXT_SAVE_ID=$(APP_EXT_SAVE_ID)

$(BUILD_DIR)/banner.bnr: $(TESTAPP)/banner.png $(TESTAPP)/banner.wav
	@mkdir -p $(BUILD_DIR)
	$(BANNERTOOL) makebanner -i $(TESTAPP)/banner.png -a $(TESTAPP)/banner.wav -o $@

clean:
	rm -rf $(TARGET).elf $(TARGET).smdh $(TARGET).3dsx $(TARGET).cia $(BUILD_DIR) $(TESTAPP)/$(BUILD_DIR)
