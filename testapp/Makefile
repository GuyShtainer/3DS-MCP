#---------------------------------------------------------------------------------
.SUFFIXES:
#---------------------------------------------------------------------------------

ifeq ($(strip $(DEVKITARM)),)
$(error "Please set DEVKITARM in your environment. export DEVKITARM=<path to>devkitARM")
endif

TOPDIR ?= $(CURDIR)

include $(DEVKITARM)/3ds_rules

#---------------------------------------------------------------------------------
# TARGET   : name of the output (defaults to the project folder name)
# BUILD    : intermediate object directory
# SOURCES  : directories with .c/.cpp/.s source
# INCLUDES : directories with headers
#---------------------------------------------------------------------------------
TARGET		:=	0MCPTEST
BUILD		:=	build
SOURCES		:=	source core
DATA		:=
INCLUDES	:=	include core

APP_TITLE       := 0MCPTEST
APP_DESCRIPTION := 3DS-MCP hardware test app
APP_AUTHOR      := 3DS-MCP

#---------------------------------------------------------------------------------
# CIA packaging. makerom + bannertool live in the toolkit's tools/bin/ (see tools/bin/README.md);
# auto-discovered here whether this project sits under projects/ or at the toolkit root, with a
# fall back to PATH if absent. The New 3DS flags (804MHz / L2 / core 2 access) live in $(RSF).
#---------------------------------------------------------------------------------
TOOLKIT_BIN      := $(firstword $(wildcard $(CURDIR)/../../tools/bin $(CURDIR)/../tools/bin $(CURDIR)/../../../tools/bin))
MAKEROM          ?= $(firstword $(wildcard $(TOOLKIT_BIN)/makerom) makerom)
BANNERTOOL       ?= $(firstword $(wildcard $(TOOLKIT_BIN)/bannertool) bannertool)

RSF              := app.rsf
BANNER_IMAGE     := banner.png
BANNER_AUDIO     := banner.wav

APP_PRODUCT_CODE    := CTR-P-MCPT
APP_UNIQUE_ID       := 0xF3DE7
APP_SYSTEM_MODE     := 64MB
APP_SYSTEM_MODE_EXT := 124MB
APP_SAVE_SIZE       := 0K

#---------------------------------------------------------------------------------
# code generation options (ARM11 / 3DS)
#---------------------------------------------------------------------------------
ARCH	:=	-march=armv6k -mtune=mpcore -mfloat-abi=hard -mtp=soft

CFLAGS	:=	-g -Wall -Wextra -Werror -O2 -mword-relocations \
			-ffunction-sections \
			$(ARCH)

CFLAGS	+=	$(INCLUDE) -D__3DS__

CXXFLAGS	:= $(CFLAGS) -fno-rtti -fno-exceptions -std=gnu++11

ASFLAGS	:=	-g $(ARCH)
LDFLAGS	=	-specs=3dsx.specs -g $(ARCH) -Wl,-Map,$(notdir $*.map)

LIBS	:= -lctru -lm

#---------------------------------------------------------------------------------
# library roots (each must contain include/ and lib/)
#---------------------------------------------------------------------------------
LIBDIRS	:= $(CTRULIB) $(PORTLIBS)

#---------------------------------------------------------------------------------
# no need to edit below this line
#---------------------------------------------------------------------------------
ifneq ($(BUILD),$(notdir $(CURDIR)))

export OUTPUT	:=	$(CURDIR)/$(TARGET)
export TOPDIR	:=	$(CURDIR)

export VPATH	:=	$(foreach dir,$(SOURCES),$(CURDIR)/$(dir)) \
			$(CURDIR)/$(BUILD)

export DEPSDIR	:=	$(CURDIR)/$(BUILD)

CFILES		:=	$(filter-out test_%.c,$(foreach dir,$(SOURCES),$(notdir $(wildcard $(dir)/*.c)))) build_id.c
CPPFILES	:=	$(foreach dir,$(SOURCES),$(notdir $(wildcard $(dir)/*.cpp)))
SFILES		:=	$(foreach dir,$(SOURCES),$(notdir $(wildcard $(dir)/*.s)))
BINFILES	:=	$(foreach dir,$(DATA),$(notdir $(wildcard $(dir)/*.*)))

ifeq ($(strip $(CPPFILES)),)
	export LD	:=	$(CC)
else
	export LD	:=	$(CXX)
endif

export OFILES_SOURCES 	:=	$(CPPFILES:.cpp=.o) $(CFILES:.c=.o) $(SFILES:.s=.o)
export OFILES_BIN	:=	$(addsuffix .o,$(BINFILES))
export OFILES 		:=	$(OFILES_BIN) $(OFILES_SOURCES)
export HFILES_BIN	:=	$(addsuffix .h,$(subst .,_,$(BINFILES)))

export INCLUDE	:=	$(foreach dir,$(INCLUDES),-I$(CURDIR)/$(dir)) \
			$(foreach dir,$(LIBDIRS),-I$(dir)/include) \
			-I$(CURDIR)/$(BUILD)

export LIBPATHS	:=	$(foreach dir,$(LIBDIRS),-L$(dir)/lib)

export _3DSXDEPS	:=	$(if $(NO_SMDH),,$(OUTPUT).smdh)

ifeq ($(strip $(ICON)),)
	icons := $(wildcard *.png)
	ifneq (,$(findstring $(TARGET).png,$(icons)))
		export APP_ICON := $(TOPDIR)/$(TARGET).png
	else
		ifneq (,$(findstring icon.png,$(icons)))
			export APP_ICON := $(TOPDIR)/icon.png
		endif
	endif
else
	export APP_ICON := $(TOPDIR)/$(ICON)
endif

ifeq ($(strip $(NO_SMDH)),)
	export _3DSXFLAGS += --smdh=$(CURDIR)/$(TARGET).smdh
endif

.PHONY: $(BUILD) clean all cia

all: $(BUILD)

# build_id.c carries the build id into the ELF as g_build_id; boot.txt prints it so a probe can match it
# against `nm` of the ELF that built the installed .cia. Clean tree: <git short hash>-<commit time, UTC>,
# stable across `make` and `make cia`. Dirty tree: <hash>+dirty-<now>. No git (rev-parse failed, so no dirty test): nogit-<now>. The file is only
# rewritten when its content changes, so an unchanged id does not relink.
# Override (Phase 2, a second build with a different id for an install test): `make BUILD_ID=<hex>` (or `make cia
# BUILD_ID=<hex>`) uses it verbatim as g_build_id. It must be EXACTLY 12 lower-case hex digits; make checks that
# itself, before any shell sees the value, and stops otherwise. Not set (the default): the git-derived id above.
ifneq ($(BUILD_ID),)
bid_hex := 0 1 2 3 4 5 6 7 8 9 a b c d e f
bid_rest := $(BUILD_ID)
$(foreach c,$(bid_hex),$(eval bid_rest := $$(subst $(c),,$$(bid_rest))))
# one character per word: put a space after every hex digit, then count the words
bid_s := $(BUILD_ID)
$(foreach c,$(bid_hex),$(eval bid_s := $$(subst $(c),$(c) ,$$(bid_s))))
ifneq ($(words $(BUILD_ID)),1)
$(error BUILD_ID must be exactly 12 lower-case hex digits)
endif
ifneq ($(strip $(bid_rest)),)
$(error BUILD_ID must be exactly 12 lower-case hex digits)
endif
ifneq ($(words $(bid_s)),12)
$(error BUILD_ID must be exactly 12 lower-case hex digits)
endif
endif

$(BUILD):
	@mkdir -p $@
	@if [ -n "$(BUILD_ID)" ]; then id="$(BUILD_ID)"; \
	else if h=$$(git -C $(CURDIR) rev-parse --short HEAD 2>/dev/null); then \
	  if git -C $(CURDIR) diff --quiet HEAD 2>/dev/null; then \
	    id="$$h-$$(TZ=UTC git -C $(CURDIR) log -1 --format=%cd --date=format-local:%Y%m%dT%H%M%SZ)"; \
	  else id="$$h+dirty-$$(date -u +%Y%m%dT%H%M%SZ)"; fi; \
	else id="nogit-$$(date -u +%Y%m%dT%H%M%SZ)"; fi; fi; \
	printf 'const char g_build_id[] = "%s";\n' "$$id" > $@/build_id.c.new; \
	if cmp -s $@/build_id.c.new $@/build_id.c; then rm -f $@/build_id.c.new; else mv $@/build_id.c.new $@/build_id.c; fi
	@$(MAKE) --no-print-directory -C $(BUILD) -f $(CURDIR)/Makefile

# Build the installable .cia (depends on the .elf + .smdh produced by $(BUILD)).
cia: $(OUTPUT).cia

$(OUTPUT).cia: $(BUILD) $(BUILD)/banner.bnr
	@$(MAKEROM) -f cia -o $(OUTPUT).cia -target t -exefslogo \
		-elf $(OUTPUT).elf -rsf $(RSF) -icon $(OUTPUT).smdh -banner $(BUILD)/banner.bnr \
		-DAPP_TITLE="$(APP_TITLE)" \
		-DAPP_PRODUCT_CODE="$(APP_PRODUCT_CODE)" \
		-DAPP_UNIQUE_ID=$(APP_UNIQUE_ID) \
		-DAPP_SYSTEM_MODE=$(APP_SYSTEM_MODE) \
		-DAPP_SYSTEM_MODE_EXT=$(APP_SYSTEM_MODE_EXT) \
		-DAPP_SAVE_SIZE=$(APP_SAVE_SIZE)
	@echo built ... $(notdir $(OUTPUT).cia)

$(BUILD)/banner.bnr: $(BANNER_IMAGE) $(BANNER_AUDIO) | $(BUILD)
	@$(BANNERTOOL) makebanner -i $(BANNER_IMAGE) -a $(BANNER_AUDIO) -o $@

clean:
	@echo clean ...
	@rm -fr $(BUILD) $(TARGET).3dsx $(OUTPUT).smdh $(TARGET).elf $(TARGET).cia

else

DEPENDS	:=	$(OFILES:.o=.d)

# keep g_frame and g_ms in definition order, so they stay adjacent (one 8-byte read)
main.o: CFLAGS += -fno-toplevel-reorder

$(OUTPUT).3dsx	:	$(OUTPUT).elf $(_3DSXDEPS)
$(OFILES_SOURCES) : $(HFILES_BIN)
$(OUTPUT).elf	:	$(OFILES)

%.bin.o	%_bin.h :	%.bin
	@echo $(notdir $<)
	@$(bin2o)

-include $(DEPENDS)

endif
