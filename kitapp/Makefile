#---------------------------------------------------------------------------------
# The kit app (K10-2b): an installable .cia (a title that owns no save) that serves one request per launch.
# Pure-C rules and journal are in core/ (host-tested); the console glue is in source/. Four files of the Rosalina-MCP fork's
# own core (crc32, lists, numtext, sha256) are compiled from their path, never copied (KIT-PLAN 2.K10).
# Build on the PC only (devkitARM r68-1 + libctru 2.7.1); makerom is found on PATH or in tools/bin.
#---------------------------------------------------------------------------------
.SUFFIXES:

ifeq ($(strip $(DEVKITARM)),)
$(error "Please set DEVKITARM in your environment. export DEVKITARM=<path to>devkitARM")
endif

TOPDIR ?= $(CURDIR)

include $(DEVKITARM)/3ds_rules

TARGET		:=	mcpkit
BUILD		:=	build
SOURCES		:=	source core
FORK		:=	../rosalina-mcp/src/core
FORKFILES	:=	crc32.c lists.c numtext.c sha256.c
DATA		:=
INCLUDES	:=	source core $(FORK)

APP_TITLE       := 3DS-MCP kit
APP_DESCRIPTION := 3DS-MCP kit app
APP_AUTHOR      := 3DS-MCP

TOOLKIT_BIN      := $(firstword $(wildcard $(CURDIR)/../../tools/bin $(CURDIR)/../tools/bin $(CURDIR)/../../../tools/bin))
MAKEROM          ?= $(firstword $(wildcard $(TOOLKIT_BIN)/makerom) makerom)

RSF              := app.rsf
BANNER           := banner.bnr

APP_PRODUCT_CODE    := CTR-P-MCPK
APP_UNIQUE_ID       := 0xF3DE8
APP_SYSTEM_MODE     := 64MB
APP_SYSTEM_MODE_EXT := 124MB
APP_SAVE_SIZE       := 0K

ARCH	:=	-march=armv6k -mtune=mpcore -mfloat-abi=hard -mtp=soft

CFLAGS	:=	-g -Wall -Wextra -Werror -O2 -mword-relocations \
			-ffunction-sections \
			$(ARCH)

CFLAGS	+=	$(INCLUDE) -D__3DS__

ASFLAGS	:=	-g $(ARCH)
LDFLAGS	=	-specs=3dsx.specs -g $(ARCH) -Wl,-Map,$(notdir $*.map)

LIBS	:= -lctru -lm

LIBDIRS	:= $(CTRULIB) $(PORTLIBS)

ifneq ($(BUILD),$(notdir $(CURDIR)))

export OUTPUT	:=	$(CURDIR)/$(TARGET)
export TOPDIR	:=	$(CURDIR)

export VPATH	:=	$(foreach dir,$(SOURCES),$(CURDIR)/$(dir)) $(CURDIR)/$(FORK) $(CURDIR)/$(BUILD)

export DEPSDIR	:=	$(CURDIR)/$(BUILD)

CFILES		:=	$(filter-out test_%.c,$(foreach dir,$(SOURCES),$(notdir $(wildcard $(dir)/*.c)))) $(FORKFILES)
ifneq ($(words $(CFILES)),$(words $(sort $(CFILES))))
$(error duplicate C source basename: objects are flattened into $(BUILD)/)
endif
export LD	:=	$(CC)

export OFILES	:=	$(CFILES:.c=.o)

export INCLUDE	:=	$(foreach dir,$(INCLUDES),-I$(CURDIR)/$(dir)) \
			$(foreach dir,$(LIBDIRS),-I$(dir)/include) \
			-I$(CURDIR)/$(BUILD)

export LIBPATHS	:=	$(foreach dir,$(LIBDIRS),-L$(dir)/lib)

export _3DSXDEPS	:=	$(OUTPUT).smdh
export APP_ICON		:=	$(TOPDIR)/icon.png
export _3DSXFLAGS	+=	--smdh=$(CURDIR)/$(TARGET).smdh

.PHONY: $(BUILD) clean all cia 3dsx

all: $(BUILD)

3dsx: $(BUILD)

$(BUILD):
	@mkdir -p $@
	@$(MAKE) --no-print-directory -C $(BUILD) -f $(CURDIR)/Makefile

cia: $(OUTPUT).cia

$(OUTPUT).cia: $(BUILD)
	@$(MAKEROM) -f cia -o $(OUTPUT).cia -target t -exefslogo \
		-elf $(OUTPUT).elf -rsf $(RSF) -icon $(OUTPUT).smdh -banner $(BANNER) \
		-DAPP_TITLE="$(APP_TITLE)" \
		-DAPP_PRODUCT_CODE="$(APP_PRODUCT_CODE)" \
		-DAPP_UNIQUE_ID=$(APP_UNIQUE_ID) \
		-DAPP_SYSTEM_MODE=$(APP_SYSTEM_MODE) \
		-DAPP_SYSTEM_MODE_EXT=$(APP_SYSTEM_MODE_EXT) \
		-DAPP_SAVE_SIZE=$(APP_SAVE_SIZE)
	@echo built ... $(notdir $(OUTPUT).cia)

clean:
	@echo clean ...
	@rm -fr $(BUILD) $(TARGET).3dsx $(OUTPUT).smdh $(TARGET).elf $(TARGET).cia

else

DEPENDS	:=	$(OFILES:.o=.d)

$(OUTPUT).3dsx	:	$(OUTPUT).elf $(_3DSXDEPS)
$(OFILES)	:	$(HFILES_BIN)
$(OUTPUT).elf	:	$(OFILES)

-include $(DEPENDS)

endif
