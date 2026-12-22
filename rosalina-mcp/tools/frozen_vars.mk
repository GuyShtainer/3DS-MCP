# SPDX-License-Identifier: GPL-3.0-or-later
# Read by build.sh through `make -f Makefile -f frozen_vars.mk frozen-vars`: prints the variables tools/frozen_key.py needs.
# CFLAGS is a simple variable that was read before INCLUDE existed, so INCLUDE is printed apart and the tool joins them.
frozen-vars:
	@printf 'CURDIR=%s\nDEVKITPRO=%s\nCFLAGS=%s\nINCLUDE=%s\n' '$(CURDIR)' '$(DEVKITPRO)' '$(CFLAGS)' '$(INCLUDE)'
