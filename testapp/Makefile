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

#---------------------------------------------------------------------------------
# Phase 3 builds. MCPPROBE and FSMATRIX are each unset (the default) or exactly 1. Anything else is refused: `ifdef`
# would treat MCPPROBE=0 as set, and a value must never reach a shell (the id below is the only thing that does, and it
# is validated separately). They exclude each other (MCPPROBE=1 already contains the matrix).
#   release          : -D'MCPPROBE(...)=' -D'MCPPROBE_DECL(...)=' and nothing else: no probe header, no include path
#                      into debugprobe/, no probe source, no extra source dir. Single quotes survive make and are
#                      removed by bash. The -D's sit before CXXFLAGS := $(CFLAGS) copies them.
#   FSMATRIX=1       : the matrix-only build (PM0 in the first Phase 0 sitting, plan Q4; it needs no debugprobe and no
#                      Phase 3 gate). The same two release -D's, plus fsmatrix/core + fsmatrix/ctr as sources; main.c
#                      alone force-includes fsmatrix/ctr/testapp_fsmatrix.h (rule below), which turns its hooks on and
#                      makes every hook but the matrix an empty inline. Id suffix +fsmatrix, written like +probe.
#   MCPPROBE=1       : -DTHREEDS_MCP_PROBE, mcpprobe.h force-included (absolute $(TOPDIR) path: in the inner make
#                      CURDIR is build/), the probe's two source dirs (relative: VPATH and INCLUDE are
#                      $(CURDIR)/<dir>) and this app's PM0 matrix + glue (fsmatrix/probe). main.c additionally
#                      force-includes the glue header (rule below). Probe files are named mcpprobe_*; this app's debug
#                      files fsmatrix_* / testapp_probe.* (duplicate guard below, because notdir flattens every object
#                      into build/).
# make does not track flags: switching mode in one tree is caught by the stamp in $(BUILD) (rule below), but a change
# of any other flag (DEBUGPROBE, a -D override) is not, so `make clean` is the rule; CI and
# debugprobe/tools/release_compare.py run `make clean` before every build anyway.
#---------------------------------------------------------------------------------
ifneq ($(MCPPROBE),)
ifneq ($(MCPPROBE),1)
$(error MCPPROBE must be unset or exactly 1)
endif
endif
ifneq ($(FSMATRIX),)
ifneq ($(FSMATRIX),1)
$(error FSMATRIX must be unset or exactly 1)
endif
endif
ifneq ($(KITCMDS),)
ifneq ($(KITCMDS),1)
$(error KITCMDS must be unset or exactly 1)
endif
endif
ifneq ($(FIXTURE),)
ifneq ($(FIXTURE),1)
$(error FIXTURE must be unset or exactly 1)
endif
ifneq ($(MCPPROBE)$(FSMATRIX)$(KITCMDS),)
$(error FIXTURE=1 excludes MCPPROBE, FSMATRIX and KITCMDS: the fixture title carries none of them)
endif
endif
# B5 N5: NETFIX=1 builds the netfix title (netfixapp/Makefile sets it), the one build with sockets. It is its own title, so it
# carries none of the other builds' extras.
ifneq ($(NETFIX),)
ifneq ($(NETFIX),1)
$(error NETFIX must be unset or exactly 1)
endif
ifneq ($(MCPPROBE)$(FSMATRIX)$(KITCMDS)$(FIXTURE),)
$(error NETFIX=1 excludes MCPPROBE, FSMATRIX, KITCMDS and FIXTURE: the netfix title carries none of them)
endif
endif
ifeq ($(KITCMDS)$(FSMATRIX),11)
$(error KITCMDS=1 and FSMATRIX=1 exclude each other)
endif
# KIT-PLAN section 2.0: the kit's test commands (source/kitrun.c, core/kitcmd.c). MCPPROBE=1 implies KITCMDS=1. The
# release test app (neither switch) stays unchanged: main.c's KITCMD(...) hooks expand to nothing and both files are
# left out of the build. The kit build's id ends in +kit, so it never shares an id with a release build.
ifeq ($(MCPPROBE),1)
KITCMDS := 1
endif

ifeq ($(MCPPROBE)$(FSMATRIX),11)
$(error FSMATRIX=1 and MCPPROBE=1 exclude each other: MCPPROBE=1 already contains the matrix)
endif

ifeq ($(MCPPROBE),1)
DEBUGPROBE	?=	../debugprobe
# DEBUGPROBE reaches CFLAGS and the recipes' quoted lines: only [A-Za-z0-9_./-] and no `$` (checked on the raw text
# first, then character by character on the expanded one)
ifneq ($(findstring $$,$(value DEBUGPROBE)),)
$(error DEBUGPROBE must use only the characters A-Z a-z 0-9 _ . / -)
endif
dp_chars := a b c d e f g h i j k l m n o p q r s t u v w x y z A B C D E F G H I J K L M N O P Q R S T U V W X Y Z 0 1 2 3 4 5 6 7 8 9 _ . / -
dp_rest := $(DEBUGPROBE)
$(foreach c,$(dp_chars),$(eval dp_rest := $$(subst $(c),,$$(dp_rest))))
ifneq ($(strip $(dp_rest)),)
$(error DEBUGPROBE must use only the characters A-Z a-z 0-9 _ . / -)
endif
ifneq ($(words $(DEBUGPROBE)),1)
$(error DEBUGPROBE must use only the characters A-Z a-z 0-9 _ . / -)
endif
ifeq ($(wildcard $(TOPDIR)/$(DEBUGPROBE)/include/mcpprobe.h),)
$(error MCPPROBE=1 needs $(DEBUGPROBE)/include/mcpprobe.h next to this Makefile (set DEBUGPROBE=<relative path to debugprobe>))
endif
PROBE_MODE	:=	probe
# the probe build's id is "<id>+probe" for BOTH symbols (a probe ELF can never share an id with a release one);
# mcpprobe_build_id is written by the $(BUILD) recipe below, not carried in a -D (the id exists only in that shell)
BID_SUFFIX	:=	+probe
BID_EXTRA	=	printf 'const char mcpprobe_build_id[] = "%s";\n' "$$id" >> $@/build_id.c.new;
# NH-A3: the kit build alone asks for the microphone and camera services (app-kit.rsf)
RSF		:=	app-kit.rsf
SOURCES		+=	fsmatrix/core fsmatrix/ctr fsmatrix/probe $(DEBUGPROBE)/core $(DEBUGPROBE)/ctr
INCLUDES	+=	fsmatrix/core fsmatrix/ctr fsmatrix/probe $(DEBUGPROBE)/include
# NH-A3: the QR reader of "qr=1" (NOTICE.md)
SOURCES		+=	third_party/quirc
INCLUDES	+=	third_party/quirc
# B2: the stdout/stderr tee to the debugger (debugprobe/ctr/mcpprobe_stdout.c) is OFF in the test app (0): its screen is a printf console
# drawn every frame. `make MCPPROBE=1 MCPPROBE_STDOUT=1` turns it on for a hardware check of the forwarding tee.
MCPPROBE_STDOUT	?=	0
ifneq ($(filter-out 0 1,$(MCPPROBE_STDOUT)),)
$(error MCPPROBE_STDOUT must be 0 or 1)
endif
CFLAGS		+=	-DMCPPROBE_STDOUT=$(MCPPROBE_STDOUT)
# NOHANDS-PLAN A1 and A2: the lid, sleep and headset the app sees, a microphone fed from a file (131072 bytes hold 4 s) and
# a camera fed from one (192064 bytes hold a 400x240 RGB565 frame)
CFLAGS		+=	-DMCPPROBE_SENSES=1 -DMCPPROBE_MIC_FEED_BYTES=131072 -DMCPPROBE_CAM_FEED_BYTES=192064
CFLAGS		+=	-DTHREEDS_MCP_PROBE -include $(TOPDIR)/$(DEBUGPROBE)/include/mcpprobe.h
endif

ifeq ($(FSMATRIX),1)
PROBE_MODE	:=	fsmatrix
# the id is "<id>+fsmatrix": an ELF with the matrix can never share an id with a release one, and the install proof
# (boot.txt's build id against the ELF's g_build_id) stays one symbol
BID_SUFFIX	:=	+fsmatrix
BID_EXTRA	:=
SOURCES		+=	fsmatrix/core fsmatrix/ctr
INCLUDES	+=	fsmatrix/core fsmatrix/ctr
CFLAGS		+=	-D'MCPPROBE(...)=' -D'MCPPROBE_DECL(...)='
endif

ifeq ($(MCPPROBE)$(FSMATRIX),)
PROBE_MODE	:=	release
BID_SUFFIX	:=
BID_EXTRA	:=
CFLAGS		+=	-D'MCPPROBE(...)=' -D'MCPPROBE_DECL(...)='
endif

ifeq ($(KITCMDS),1)
CFLAGS		+=	-DTHREEDS_KITCMDS -include $(TOPDIR)/source/kitrun.h
ifeq ($(MCPPROBE)$(FSMATRIX),)
PROBE_MODE	:=	kit
BID_SUFFIX	:=	+kit
endif
else
CFLAGS		+=	-D'KITCMD(...)='
endif

# K11-FIXTURE-FIX: FIXTURE=1 builds the fixture title 0MCPFIX (fixtureapp/Makefile sets it): source/fixture.c is compiled and
# force-included through fixture.h, MCP_FIXTURE moves every SD log path to sdmc:/3ds-mcp/fixture (source/appident.h) and the id
# ends in +fixture. The release test app (FIXTURE unset) leaves fixture.c out and defines FIXTURE(...) as nothing.
ifeq ($(FIXTURE),1)
CFLAGS		+=	-DMCP_FIXTURE -include $(TOPDIR)/source/fixture.h
PROBE_MODE	:=	fixture
BID_SUFFIX	:=	+fixture
else
CFLAGS		+=	-D'FIXTURE(...)='
endif

# B5 N5: NETFIX=1 builds the netfix title 0MCPNET (netfixapp/Makefile sets it): source/netfix.c is compiled, MCP_NETFIX moves every
# SD log path to sdmc:/3ds-mcp/netfix (source/appident.h) and the id ends in +netfix. netfix.c hooks the main loop by wrapping
# aptMainLoop at link time, so main.c is unchanged. The release test app (NETFIX unset) leaves netfix.c and core/netcfg.c out.
ifeq ($(NETFIX),1)
CFLAGS		+=	-DMCP_NETFIX
PROBE_MODE	:=	netfix
BID_SUFFIX	:=	+netfix
endif

CXXFLAGS	:= $(CFLAGS) -fno-rtti -fno-exceptions -std=gnu++11

ASFLAGS	:=	-g $(ARCH)
LDFLAGS	=	-specs=3dsx.specs -g $(ARCH) -Wl,-Map,$(notdir $*.map)
ifeq ($(NETFIX),1)
LDFLAGS	+=	-Wl,--wrap=aptMainLoop
endif
ifeq ($(MCPPROBE),1)
# K9b: the input / time overrides (debugprobe/ctr/mcpprobe_override_ctr.c). Every flag needs its __wrap_ definition.
LDFLAGS	+=	$(foreach s,hidScanInput hidKeysHeld hidKeysDown hidKeysUp hidTouchRead hidCircleRead hidAccelRead \
		hidGyroRead HIDUSER_GetSoundVolume CFGU_GetSystemLanguage CFGU_SecureInfoGetRegion osGetTime time,-Wl,--wrap=$(s))
# NOHANDS-PLAN A1 (debugprobe/ctr/mcpprobe_sense_ctr.c) and A2 (debugprobe/ctr/mcpprobe_feed_ctr.c)
LDFLAGS	+=	$(foreach s,PTMU_GetShellState aptHook aptUnhook aptMainLoop,-Wl,--wrap=$(s))
LDFLAGS	+=	$(foreach s,micInit micExit MICU_StartSampling MICU_StopSampling MICU_IsSampling MICU_AdjustSampling \
		micGetLastSampleOffset,-Wl,--wrap=$(s))
LDFLAGS	+=	$(foreach s,camInit camExit CAMU_StartCapture CAMU_StopCapture CAMU_IsBusy CAMU_ClearBuffer CAMU_SetReceiving \
		CAMU_IsFinishedReceiving CAMU_SetOutputFormat CAMU_SetSize CAMU_SetDetailSize CAMU_Activate,-Wl,--wrap=$(s))
endif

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
ifneq ($(KITCMDS),1)
CFILES		:=	$(filter-out kitrun.c kitcmd.c,$(CFILES))
endif
# NH-A3: the microphone meter ("mic=1") and the QR reader ("qr=1") are in the probe build alone
ifneq ($(MCPPROBE),1)
CFILES		:=	$(filter-out kitlevel.c kitmic.c kitgray.c kitqr.c,$(CFILES))
endif
ifneq ($(FIXTURE),1)
CFILES		:=	$(filter-out fixture.c,$(CFILES))
endif
ifneq ($(NETFIX),1)
CFILES		:=	$(filter-out netfix.c netcfg.c,$(CFILES))
endif
ifneq ($(words $(CFILES)),$(words $(sort $(CFILES))))
$(error duplicate C source basename in SOURCES: objects are flattened into $(BUILD)/)
endif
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

.PHONY: $(BUILD) clean all cia 3dsx build-record

all: $(BUILD)

# the .3dsx of the test app (KIT-PLAN section 2.0: `make 3dsx KITCMDS=1`)
3dsx: $(BUILD)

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
	@if [ -f $@/.mode ] && [ "$$(cat $@/.mode)" != "$(PROBE_MODE)" ]; then \
	  echo "build mode changed ($$(cat $@/.mode) -> $(PROBE_MODE)): removing stale objects and outputs"; \
	  rm -f $@/*.o $@/*.d $@/*.map $(OUTPUT).elf $(OUTPUT).3dsx $(OUTPUT).cia; fi; \
	echo "$(PROBE_MODE)" > $@/.mode
	@if [ -n "$(BUILD_ID)" ]; then id="$(BUILD_ID)"; \
	else if h=$$(git -C $(CURDIR) rev-parse --short HEAD 2>/dev/null); then \
	  if git -C $(CURDIR) diff --quiet HEAD 2>/dev/null; then \
	    id="$$h-$$(TZ=UTC git -C $(CURDIR) log -1 --format=%cd --date=format-local:%Y%m%dT%H%M%SZ)"; \
	  else id="$$h+dirty-$$(date -u +%Y%m%dT%H%M%SZ)"; fi; \
	else id="nogit-$$(date -u +%Y%m%dT%H%M%SZ)"; fi; fi; \
	id="$$id$(BID_SUFFIX)"; \
	printf 'const char g_build_id[64] = "%s";\n' "$$id" > $@/build_id.c.new; \
	$(BID_EXTRA) \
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

# KIT-PLAN R10.1: write build-record.json at the repo root (git-ignored): the commit, whether tracked files were dirty, the ELF's
# build id (the g_build_id text in build/build_id.c), the SHA-256 of the .3dsx, the ELF's path and the ELF's own
# SHA-256 (elf_sha256, which the debugger's vetted view requires). Untracked files and a BUILD_ID override count as dirty.
# n3ds_3dsx_run reads it.
# Run it right after `make`.
build-record: 3dsx
	@root=$$(git -C $(CURDIR) rev-parse --show-toplevel) && \
	commit=$$(git -C $(CURDIR) rev-parse HEAD) && \
	if [ -n "$$(git -C $(CURDIR) status --porcelain --untracked-files=all -- .)" ] || [ -n "$(BUILD_ID)" ]; then dirty=true; else dirty=false; fi && \
	id=$$(sed -n 's/.*g_build_id\[64\] = "\([^"]*\)".*/\1/p' $(BUILD)/build_id.c) && \
	sha=$$(shasum -a 256 $(OUTPUT).3dsx | cut -d' ' -f1) && \
	elf=$$(python3 -c 'import os,sys; print(os.path.relpath(sys.argv[1], sys.argv[2]).replace(os.sep, chr(47)))' $(OUTPUT).elf "$$root") && \
	elfsha=$$(shasum -a 256 $(OUTPUT).elf | cut -d' ' -f1) && \
	printf '{"commit": "%s", "dirty": %s, "build_id": "%s", "sha256": "%s", "elf": "%s", "elf_sha256": "%s"}\n' "$$commit" "$$dirty" "$$id" "$$sha" "$$elf" "$$elfsha" > "$$root/build-record.json" && \
	echo wrote ... build-record.json

clean:
	@echo clean ...
	@rm -fr $(BUILD) $(TARGET).3dsx $(OUTPUT).smdh $(TARGET).elf $(TARGET).cia

else

DEPENDS	:=	$(OFILES:.o=.d)

# keep g_frame and g_ms in definition order, so they stay adjacent (one 8-byte read)
main.o: CFLAGS += -fno-toplevel-reorder
ifeq ($(MCPPROBE),1)
# the debug hooks in main.c call this glue; main.c itself never includes it, so release has no trace of it
main.o: CFLAGS += -include $(TOPDIR)/fsmatrix/probe/testapp_probe.h
# vendored, unchanged: its warnings stay warnings
quirc.o decode.o identify.o version_db.o: CFLAGS += -Wno-error
endif
ifeq ($(FSMATRIX),1)
# the matrix-only build: the same hooks, resolved to the matrix and empty inlines (see the header)
main.o: CFLAGS += -include $(TOPDIR)/fsmatrix/ctr/testapp_fsmatrix.h
endif

$(OUTPUT).3dsx	:	$(OUTPUT).elf $(_3DSXDEPS)
$(OFILES_SOURCES) : $(HFILES_BIN)
$(OUTPUT).elf	:	$(OFILES)

%.bin.o	%_bin.h :	%.bin
	@echo $(notdir $<)
	@$(bin2o)

-include $(DEPENDS)

endif
