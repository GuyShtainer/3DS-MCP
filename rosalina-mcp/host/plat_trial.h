/* SPDX-License-Identifier: GPL-3.0-or-later
 * Host side of the TrialFs_* functions of src/core/trial.h (AU2a A2-1): the card is plat_mem, so a host test of the command layer
 * runs the real trial.c. Counters for what the tests ask: reboots asked, trial-lock takes, a hook called inside the first hash.
 * test_trial.c keeps its own counting adapter and does not link this file.
 */
#ifndef MCP_HOST_PLAT_TRIAL_H
#define MCP_HOST_PLAT_TRIAL_H

#include <stdint.h>

void plat_trial_reset(void);          /* counters 0, hook off, reboot answers 1 */
int plat_trial_reboots(void);         /* TrialFs_Reboot calls since reset */
void plat_trial_set_reboot(int ret);  /* what TrialFs_Reboot answers (1 taken, 0 not taken) */
long plat_trial_lock_takes(void);     /* TrialFs_Lock calls since reset */
int plat_trial_lock_held(void);       /* 1 while the trial lock is held */
int plat_trial_marker_drops(void);
void plat_trial_refuse_writes(int on); /* 1: TrialFs_Write fails, renames still work; reset clears it */
/* cb(arg) runs once, inside the n-th TrialFs_Hash from now (n = 1: the next), with the trial lock held and the plat lock free. */
void plat_trial_on_hash(int n, void (*cb)(void *), void *arg);

#endif
