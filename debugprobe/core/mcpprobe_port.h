/* SPDX-License-Identifier: GPL-3.0-or-later */
/* debugprobe core: the only places the portable core touches the compiler's atomics and barrier.
   Pure C11 + GCC/Clang __atomic builtins; no libctru header. */
#ifndef MCPPROBE_PORT_H
#define MCPPROBE_PORT_H

#include <stdint.h>

#if !defined(__BYTE_ORDER__) || !defined(__ORDER_LITTLE_ENDIAN__) || __BYTE_ORDER__ != __ORDER_LITTLE_ENDIAN__
#error "the mailbox is little-endian (ARM11 and the host tests)"
#endif
#if defined(__arm__) && defined(__thumb__)
#error "debugprobe must be built in ARM state: in Thumb-1 the 64-bit atomics become library calls"
#endif
#if defined(__arm__)
_Static_assert(__atomic_always_lock_free(8, 0), "64-bit atomics must be inline (ldrexd/strexd)");
#endif

/* A full data memory barrier. ARMv6K has no dmb mnemonic: the barrier is the CP15 write (what libctru's __dmb is).
   Used at exactly two sites, so a disassembly check can count them: mcpprobe_core_busy and the in_flight publish. */
#ifndef MCPPROBE_DMB
#if defined(__arm__) && (defined(__ARM_ARCH_6K__) || defined(__ARM_ARCH_6__) || defined(__ARM_ARCH_6ZK__))
#define MCPPROBE_DMB() __asm__ __volatile__("mcr p15, 0, %0, c7, c10, 5" ::"r"(0) : "memory")
#else
#define MCPPROBE_DMB() __atomic_thread_fence(__ATOMIC_SEQ_CST)
#endif
#endif

#define MP_LD(p)       __atomic_load_n((p), __ATOMIC_RELAXED)
#define MP_ST(p, v)    __atomic_store_n((p), (v), __ATOMIC_RELAXED)
#define MP_ADD(p, d)   __atomic_fetch_add((p), (d), __ATOMIC_RELAXED)
#define MP_OR(p, m)    __atomic_fetch_or((p), (m), __ATOMIC_RELAXED)
#define MP_AND(p, m)   __atomic_fetch_and((p), (m), __ATOMIC_RELAXED)
#define MP_LD_ACQ(p)   __atomic_load_n((p), __ATOMIC_ACQUIRE)
#define MP_ST_REL(p, v) __atomic_store_n((p), (v), __ATOMIC_RELEASE)
/* Stores v when *p is *old, and says so; else *old becomes what *p is. */
#define MP_CAS(p, old, v) __atomic_compare_exchange_n((p), (old), (v), 0, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)

/* True while now is before deadline, with 32-bit wrap-around (about 49 days). */
static inline int mcpprobe_before(uint32_t now, uint32_t deadline)
{
	return (int32_t)(deadline - now) > 0;
}

#endif
