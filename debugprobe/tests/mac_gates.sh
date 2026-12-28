#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-or-later
# [Mac] gates of lane D (plan v3 section 9): needs devkitARM. Cross-compiles core/ and ctr/ with -Werror and checks
# the disassembly. Run from anywhere:
#   DEVKITPRO=/opt/devkitpro DEVKITARM=$DEVKITPRO/devkitARM sh debugprobe/tests/mac_gates.sh
# A cloud session without devkitARM can smoke-test the script itself with a generic toolchain and real libctru headers:
#   CC_ARM=arm-none-eabi-gcc OBJDUMP_ARM=arm-none-eabi-objdump NM_ARM=arm-none-eabi-nm \
#   LIBCTRU_INC=<libctru>/libctru/include EXTRA_ARCH=-mfpu=vfp sh debugprobe/tests/mac_gates.sh
# (that proves the checks run, not that devkitARM's compiler agrees: only the devkitARM run closes the [Mac] gate).
set -eu

HERE=$(cd "$(dirname "$0")" && pwd)
DP=$(cd "$HERE/.." && pwd)
if [ -n "${CC_ARM:-}" ]; then
	CC=$CC_ARM; OBJDUMP=${OBJDUMP_ARM:-objdump}; NM=${NM_ARM:-nm}
else
	: "${DEVKITARM:?set DEVKITARM (and DEVKITPRO)}"
	CC=$DEVKITARM/bin/arm-none-eabi-gcc; OBJDUMP=$DEVKITARM/bin/arm-none-eabi-objdump; NM=$DEVKITARM/bin/arm-none-eabi-nm
fi
LIBCTRU_INC=${LIBCTRU_INC:-${DEVKITPRO:-/opt/devkitpro}/libctru/include}
ARCH="-march=armv6k -mtune=mpcore -mfloat-abi=hard -mtp=soft ${EXTRA_ARCH:-}"
OUT=${TMPDIR:-/tmp}/mcpprobe_mac_gates.$$
mkdir -p "$OUT"
trap 'rm -rf "$OUT"' EXIT
fail=0
say() { printf '%s\n' "$*"; }
bad() { say "FAIL: $*"; fail=1; }

say "== compiler"
"$CC" --version | head -1
DEFS=$("$CC" $ARCH -dM -E -x c /dev/null)
say "$DEFS" | grep -E '__thumb__' && bad "__thumb__ is defined: the probe must be built in ARM state"
say "$DEFS" | grep -E '__ARM_FEATURE_LDREX|__GCC_HAVE_SYNC_COMPARE_AND_SWAP_8' || bad "no LDREX / CAS_8 feature macros"

say "== cross-compile core/ and ctr/ with -Werror (the test app's flags)"
for f in "$DP"/core/*.c "$DP"/ctr/*.c; do
	b=$(basename "$f" .c)
	if "$CC" -std=gnu17 $ARCH -g -O2 -Wall -Wextra -Werror -mword-relocations -ffunction-sections -D__3DS__ \
		-DTHREEDS_MCP_PROBE -I"$LIBCTRU_INC" -I"$DP/include" -I"$DP/core" -I"$DP/ctr" -c "$f" -o "$OUT/$b.o"; then
		say "ok   $b"
	else
		bad "$b does not compile"
	fi
done
[ "$fail" -eq 0 ] || exit 1

say "== the senses (ABI 1.5): switch 0 has no wrap and needs no __real_ symbol; switch 1 compiles with -Werror and has the four"
sense_syms() { "$NM" "$1" | grep -E ' __(wrap|real)_(PTMU_GetShellState|aptHook|aptUnhook|aptMainLoop)$' | awk '{print $NF}' | sort; }
n=$(sense_syms "$OUT/mcpprobe_sense_ctr.o" | wc -l | tr -d ' ')
[ "$n" -eq 0 ] && say "ok   switch 0: none" || bad "switch 0 names $n wrap or __real_ symbols"
for f in "$DP/ctr/mcpprobe_sense_ctr.c" "$DP/ctr/mcpprobe_ctr.c"; do
	b=$(basename "$f" .c)
	"$CC" -std=gnu17 $ARCH -g -O2 -Wall -Wextra -Werror -mword-relocations -ffunction-sections -D__3DS__ -DMCPPROBE_SENSES=1 \
		-DTHREEDS_MCP_PROBE -I"$LIBCTRU_INC" -I"$DP/include" -I"$DP/core" -I"$DP/ctr" -c "$f" -o "$OUT/senses1_$b.o" || bad "$b does not compile with MCPPROBE_SENSES=1"
done
n=$(sense_syms "$OUT/senses1_mcpprobe_sense_ctr.o" | wc -l | tr -d ' ')
[ "$n" -eq 8 ] && say "ok   switch 1: four __wrap_ and four __real_" || bad "switch 1 names $n of the 8 wrap and __real_ symbols"

say "== the microphone feed (ABI 1.6): switch 0 has no wrap and needs no __real_ symbol; switch 1 compiles with -Werror and has the seven"
mic_syms() { "$NM" "$1" | grep -E ' __(wrap|real)_(micInit|micExit|MICU_StartSampling|MICU_StopSampling|MICU_IsSampling|MICU_AdjustSampling|micGetLastSampleOffset)$' | awk '{print $NF}' | sort; }
n=$(mic_syms "$OUT/mcpprobe_feed_ctr.o" | wc -l | tr -d ' ')
[ "$n" -eq 0 ] && say "ok   switch 0: none" || bad "switch 0 names $n wrap or __real_ symbols"
"$CC" -std=gnu17 $ARCH -g -O2 -Wall -Wextra -Werror -mword-relocations -ffunction-sections -D__3DS__ -DMCPPROBE_MIC_FEED_BYTES=131072 \
	-DTHREEDS_MCP_PROBE -I"$LIBCTRU_INC" -I"$DP/include" -I"$DP/core" -I"$DP/ctr" -c "$DP/ctr/mcpprobe_feed_ctr.c" -o "$OUT/micfeed_ctr.o" || bad "mcpprobe_feed_ctr does not compile with the feed on"
n=$(mic_syms "$OUT/micfeed_ctr.o" | wc -l | tr -d ' ')
[ "$n" -eq 14 ] && say "ok   switch 1: seven __wrap_ and seven __real_" || bad "switch 1 names $n of the 14 wrap and __real_ symbols"

say "== the camera feed (ABI 1.7): switch 0 has no wrap and needs no __real_ symbol; switch 1 compiles with -Werror and has the ten"
cam_syms() { "$NM" "$1" | grep -E ' __(wrap|real)_CAMU_(StartCapture|StopCapture|IsBusy|ClearBuffer|SetReceiving|IsFinishedReceiving|SetOutputFormat|SetSize|SetDetailSize|Activate)$' | awk '{print $NF}' | sort; }
for o in "$OUT/mcpprobe_feed_ctr.o" "$OUT/micfeed_ctr.o"; do
	n=$(cam_syms "$o" | wc -l | tr -d ' ')
	[ "$n" -eq 0 ] && say "ok   switch 0: none" || bad "switch 0 names $n wrap or __real_ symbols in $(basename "$o")"
done
for mic in 0 131072; do
	"$CC" -std=gnu17 $ARCH -g -O2 -Wall -Wextra -Werror -mword-relocations -ffunction-sections -D__3DS__ -DMCPPROBE_CAM_FEED_BYTES=192064 -DMCPPROBE_MIC_FEED_BYTES=$mic \
		-DTHREEDS_MCP_PROBE -I"$LIBCTRU_INC" -I"$DP/include" -I"$DP/core" -I"$DP/ctr" -c "$DP/ctr/mcpprobe_feed_ctr.c" -o "$OUT/camfeed_ctr.o" || bad "mcpprobe_feed_ctr does not compile with the camera on (mic $mic)"
	n=$(cam_syms "$OUT/camfeed_ctr.o" | wc -l | tr -d ' ')
	[ "$n" -eq 20 ] && say "ok   switch 1 (mic $mic): ten __wrap_ and ten __real_" || bad "switch 1 names $n of the 20 wrap and __real_ symbols"
done

say "== no 64-bit atomic or sync library call, no unresolved libgcc atomic"
if "$NM" -u "$OUT"/mcpprobe_*.o | grep -E '__(atomic|sync)_'; then bad "atomic library calls: ldrexd/strexd were not inlined"; else say "ok   none"; fi

say "== ldrexd / strexd present in the core (the u64 counters; FC (b))"
n_l=$("$OBJDUMP" -d "$OUT/mcpprobe_core.o" | grep -c 'ldrexd' || true)
n_s=$("$OBJDUMP" -d "$OUT/mcpprobe_core.o" | grep -c 'strexd' || true)
say "ldrexd=$n_l strexd=$n_s"
[ "$n_l" -ge 1 ] && [ "$n_s" -ge 1 ] || bad "no ldrexd/strexd in mcpprobe_core.o"

say "== the two explicit barriers of busy / in_flight (M1): the CP15 write, once in each function"
BARRIER='mcr[[:space:]]+(p)?15, 0, r[0-9]+, (c|cr)?7, (c|cr)?10, \{?5\}?'
count_in() { # function, object
	"$OBJDUMP" -d "$2" | awk -v fn="<$1>:" '$0 ~ fn {on=1; next} /^[0-9a-f]+ </ {on=0} on' | grep -cE "$BARRIER" || true
}
for fn in fs_enter mcpprobe_core_busy; do
	n=$(count_in "$fn" "$OUT/mcpprobe_core.o")
	say "$fn: $n barrier(s)"
	[ "$n" -eq 1 ] || bad "$fn should hold exactly one barrier (mcr p15, 0, rX, c7, c10, 5)"
done

say "== the ring reader's fence (m5): the data copy is ordered before the second head read"
# two acquire loads of head (one barrier each on ARMv6K) + the explicit acquire fence between the copy and h2
n=$(count_in mcpprobe_ring_snapshot "$OUT/mcpprobe_ring.o")
say "mcpprobe_ring_snapshot: $n barrier(s)"
[ "$n" -ge 3 ] || bad "mcpprobe_ring_snapshot should hold at least 3 barriers (h1 acquire, the fence, h2 acquire)"

say "== the override seqlock fences (S2): a barrier after the odd write and before the even one, one per acquire on the reader"
for pair in "mcpprobe_ovr_apply:2" "mcpprobe_ovr_clear:3" "snap:2"; do
	fn=${pair%%:*}; want=${pair##*:}
	n=$(count_in "$fn" "$OUT/mcpprobe_override.o")
	say "$fn: $n barrier(s)"
	[ "$n" -ge "$want" ] || bad "$fn should hold at least $want barriers (the S2 fences)"
done

say "== the mailbox symbol: an object in .bss, 8-byte aligned"
"$CC" -std=gnu17 $ARCH -O2 -D__3DS__ -DTHREEDS_MCP_PROBE -I"$LIBCTRU_INC" -I"$DP/include" -I"$DP/core" -I"$DP/ctr" -c "$DP/ctr/mcpprobe_ctr.c" -o "$OUT/ctr.o"
addr=$("$NM" -S "$OUT/ctr.o" | grep -E ' [bB] mcpprobe_mailbox$' | awk '{print $1}')
[ -n "$addr" ] || bad "mcpprobe_mailbox is not a .bss object"
[ -z "$addr" ] || [ $(( 0x$addr % 8 )) -eq 0 ] || bad "mcpprobe_mailbox is not 8-byte aligned (offset 0x$addr in .bss)"
"$OBJDUMP" -h "$OUT/ctr.o" | grep -E '\.bss' | head -3

[ "$fail" -eq 0 ] && say "mac_gates: OK" || { say "mac_gates: FAILED"; exit 1; }
