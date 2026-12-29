# Notices (Rosalina-MCP)

- **Luma3DS**: this folder is a modified version of the Rosalina module of Luma3DS v13.4 (commit
  b3282131c4c091cfa9a57d59c1b6fc67f08a3a3f), changed by Guy Shtainer from 2026-11-18 on. Copyright (C) 2016-2023 Aurora
  Wright, TuxSH. GPL-3.0-or-later, with additional terms 7.b and 7.c as stated in its file headers: author notices must be
  preserved, and modified versions must be marked as different from the original. Its `sock_util` and `minisoc` files are
  MIT OR GPL-2.0-or-later. The changes are `patches/` and `src/` (except `src/vendor/`), under GPL-3.0-or-later; the menu
  title says "modified Luma3DS v13.4". Not a LumaTeam product. https://github.com/LumaTeam/Luma3DS
- **JPEGENC**: bitbank2/JPEGENC, Apache License 2.0. Copyright as found upstream: `LICENSE` says "Copyright 2020 BitBank Software, Inc."; the source headers say 2021 (`SPDX-FileCopyrightText: 2021 Larry Bank`, "Copyright (c) 2021 BitBank Software, Inc."). Vendored in `src/vendor/jpegenc/` with four marked local changes (SZ-3; pinned commit, file list and the
  changes in `VENDOR.txt`, licence text in `LICENSE`); used through `src/core/jpeg.c`. https://github.com/bitbank2/JPEGENC
- **Luma3DS menu page left out (auto-update builds)**: a build that holds the auto-update switch also holds `MCP_NO_CHEATS`, which leaves out one page of Luma3DS's own Rosalina main menu (the third row) and the calls that fed it, through `patches/P15-cheats-out.patch`. Luma3DS's source (`source/menus/cheats.c`) stays unchanged beside it; the linker drops the unused code. Luma3DS is GPLv3; this patch is under the same licence.
