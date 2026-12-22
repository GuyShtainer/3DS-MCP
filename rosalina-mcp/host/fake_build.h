/* SPDX-License-Identifier: GPL-3.0-or-later
 * AU2b: the build number of the fake console that runs trials is a variable, not a compile-time number (Makefile, fakeconsole_au:
 * -DMCP_BUILD_NUMBER=g_fake_build -include fake_build.h). fakeconsole.c defines it. */
extern unsigned g_fake_build;
