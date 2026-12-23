# Notices (Rosalina-MCP)

This file is completed in slice M10 (PLAN section 7.4). Lines so far:

- **JPEGENC**: bitbank2/JPEGENC, Apache License 2.0. Copyright as found upstream: `LICENSE` says "Copyright 2020 BitBank Software, Inc."; the source headers say 2021 (`SPDX-FileCopyrightText: 2021 Larry Bank`, "Copyright (c) 2021 BitBank Software, Inc."). Vendored in `src/vendor/jpegenc/` with four marked local changes (SZ-3; pinned commit, file list and the
  changes in `VENDOR.txt`, licence text in `LICENSE`); used through `src/core/jpeg.c`. https://github.com/bitbank2/JPEGENC
- **Luma3DS menu page left out (auto-update builds)**: a build that holds the auto-update switch also holds `MCP_NO_CHEATS`, which leaves out one page of Luma3DS's own Rosalina main menu (the third row) and the calls that fed it, through `patches/P15-cheats-out.patch`. Luma3DS's source (`source/menus/cheats.c`) stays unchanged beside it; the linker drops the unused code. Luma3DS is GPLv3; this patch is under the same licence.
