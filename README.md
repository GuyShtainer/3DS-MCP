# 3DS-MCP

*Formerly L3DSMCP; renamed on 2026-10-19.*

An [MCP](https://modelcontextprotocol.io) server that lets an AI assistant such as Claude test **your own homebrew** on a
real Nintendo 3DS over your home Wi-Fi. The assistant can see the screens, press buttons, install your app and read
results back, so that hardware testing does not have to be done round by round by hand.

**Requires a console that already runs [Luma3DS](https://github.com/LumaTeam/Luma3DS). This project does not install,
provide, or explain how to obtain custom firmware.**

**Contains no Nintendo code, keys, or firmware. It performs no decryption and bypasses no protection. It only uses
services the console's custom firmware already exposes.** Some of those services are added by this project's own,
optional, modified build of Luma3DS's Rosalina menu ([rosalina-mcp/](rosalina-mcp/)).

Version 0.1.0 (source only, no prebuilt files). Early software, built for one person's consoles first.

## What works on a real console

Measured on a New 3DS XL, a New 3DS and an Old 3DS running Luma3DS v13.4, **with the optional module installed**. Not
every item was tried on every console; [STATUS.md](STATUS.md) has each feature with its console and date:

- button presses, touch and screenshots over Wi-Fi, a live view, and two consoles driven in one call;
- installing your own app over the link, listing titles, restarting the console, updating the module;
- writing a file to the SD card, pairing, test runs with a PASS / FAIL / UNPROVEN verdict;
- attaching the debugger to your own app, reading its threads, registers and a variable.

## What does not work, or is not proven

- **Unexplained crashes:** on 2026-12-30 a New 3DS and an Old 3DS both crashed at the HOME Menu during a session. The
  cause is not known.
- A console also crashed on 2026-12-26 at a second install made while an app that was asking for free memory was open.
  The cure is in the code; it has not been checked on a console.
- Sound capture over Wi-Fi, opening and closing apps over the link, and some debugger steps failed when tried.
- Much of the tool list has only been tested against fake consoles on the computer, swipes, the circle pad and the C-stick
  among it.

## Safety

This drives a real console. Use a console and an SD card you can afford to have go wrong, and back up the card first.

- Luma3DS keeps the last injected input until it receives a neutral one, even over the console's own buttons.
- A Wi-Fi cut while input redirection or the debugger is on may freeze the console; only a power-off frees it.
- **Luma3DS's input redirection and debugger have no authentication:** while they are on, anyone on your network can use
  them. Never turn them on over public Wi-Fi.
- Input is played by a guard process that you run yourself, and only the guard grants control. A person at the guard can
  stop a play at any time; `3ds-mcp stop` aborts it and sends a neutral input.
- Unattended mode, where no person is at the guard, exists and is experimental. It runs only under a rules file that you
  write and install yourself.
- Use it only with software you made or own. The guides on mods, plugins and save data are for titles you own.
- The debugger is for your own apps. Breakpoints in another title are behind a separate switch that is off by default.

No warranty (see [LICENSE](LICENSE)). You use it at your own risk.

## Requirements

- A 3DS-family console that already runs Luma3DS. Only v13.4 is accepted; other versions are refused until tested.
- A DHCP reservation for the console, so its address does not change.
- A Mac on the same network, with Python 3.11 or newer. Linux and Windows hosts have not been tried.
- [Claude Code](https://claude.com/claude-code) 2.1.295 or newer.
- Optional: the module (see [its limits](docs/user/setup.md#the-module): no prebuilt binary, and the build is not yet
  easy to reproduce), [FBI](https://github.com/Steveice10/FBI) and [ftpd](https://github.com/mtheall/ftpd) on the
  console, devkitPro to build the test app.

## Install

Not on PyPI. From a clone:

```sh
git clone https://github.com/GuyShtainer/3DS-MCP.git
cd 3DS-MCP
python3 -m venv .venv
.venv/bin/pip install -e .
```

The commands below are `.venv/bin/3ds-mcp ...`.

## Setup

1. `.venv/bin/3ds-mcp setup --host <console ip>` writes `~/.config/3ds-mcp/console.toml`.
2. `.venv/bin/3ds-mcp setup --claude-code` shows a Claude Code hook and adds it to `~/.claude/settings.json` after you
   type `y`. Without the hook, every console call is refused.
3. Give the server a calibration file. An empty one means the default timings, with every optional part off:

   ```sh
   mkdir -p ~/.local/state/3ds-mcp
   touch ~/.local/state/3ds-mcp/calibration.toml
   ```

   With the defaults, reading an app's memory is refused; see [calibration](docs/user/setup.md#calibration).
4. Register the server in Claude Code, at local scope, with the absolute path of the venv's interpreter:

   ```sh
   claude mcp add 3ds-mcp -- /absolute/path/to/3DS-MCP/.venv/bin/python -m threeds_mcp serve
   ```

5. Optional: [install the module](docs/user/setup.md#the-module). Without it, the install, restart, live view and other
   link tools are not there, and the rest has not been re-checked on a console.

## First use

1. On the console, after every boot: open the Rosalina menu (default L+Down+SELECT) → Miscellaneous options → **Start
   InputRedirection**; then Debugger options → **Enable debugger**; close the menu.
2. On the computer, in a terminal of its own: `.venv/bin/3ds-mcp guard`.
3. Ask Claude for the console's status (`n3ds_status`). It shows a 4-letter code. In the guard window press `g`, check
   the code, and grant a time-limited lease.
4. Ask for a screenshot, then a button press.

Every reply starts with OK, REFUSED, FAILED or UNKNOWN. UNKNOWN means the tool cannot tell what the console did: it
stops all input until you have looked at the console and cleared it with `c` in the guard window.

## More

- [Setup reference](docs/user/setup.md), [tools and limits](docs/user/tools.md), [unattended mode](docs/user/unattended.md)
- [Testing your own app](docs/user/kit/README.md), [recipes in CI](docs/user/run.md)
- [Contributing](docs/user/contributing.md)

## Credits

- [Luma3DS](https://github.com/LumaTeam/Luma3DS) by LumaTeam (Aurora Wright, TuxSH and contributors), GPL-3.0-or-later;
  its GDB stub files are MIT or GPL-2.0-or-later. `rosalina-mcp/` is a modified version of its Rosalina module, marked
  as such ([NOTICE](rosalina-mcp/NOTICE.md)).
- [JPEGENC](https://github.com/bitbank2/JPEGENC) by Larry Bank / BitBank Software, Apache-2.0, vendored in
  `rosalina-mcp/src/vendor/` with marked changes.
- [quirc](https://github.com/dlbeer/quirc) by Daniel Beer, ISC, vendored in `testapp/third_party/` for the test app.
- The packer's unpack routines follow `blz.c` by CUE (GPL-3.0-or-later) and Luma3DS's loader (MIT, Yifan Lu, Aurora
  Wright, TuxSH) ([NOTICE](threeds_mcp/rosalina/NOTICE.md)).
- Works with [FBI](https://github.com/Steveice10/FBI) by Steveice10 (MIT), [ftpd](https://github.com/mtheall/ftpd) by
  mtheall (GPL-3.0) and devkitPro's 3dslink. Their code is not in this repository.
- Built on the [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) (MIT) and
  [pyelftools](https://github.com/eliben/pyelftools) (public domain), installed as dependencies.
- The console programs are built with [devkitPro](https://devkitpro.org) and
  [libctru](https://github.com/devkitPro/libctru) (zlib licence).
- The `app.rsf` files follow the community's usual packaging template for `makerom`.
- `threeds_mcp/rosalina/repack.py` holds the test key that `makerom` publishes in its source
  ([Project_CTR](https://github.com/3DSGuy/Project_CTR), MIT), used to pack the module ([NOTICE](threeds_mcp/rosalina/NOTICE.md)).
- `kitapp/banner.bnr` was made with bannertool by Steveice10 (MIT; the original page is gone, a copy is
  [here](https://github.com/diasurgical/bannertool)) and contains its banner template ([NOTICE](kitapp/NOTICE.md)).

Protocols are reimplemented independently from the projects' public documentation and source. No code is copied beyond what is listed above; where that changes, the file
carries the upstream notice.

## Licence

Free for everyone. Use it for anything you like, change it any way you like, and share it, changed or not. Copyright (C)
2026 Guy Shtainer. Licensed under the GNU GPL, version 3 or (at your option) any later version (see [LICENSE](LICENSE)),
with no warranty. Using it, or changing it for yourself, asks nothing of you. If you hand out a copy, keep the notices,
mark your changes, and give its source under the same licence. That includes an app build with the test probe
(`debugprobe/`) compiled in; a release build without the probe is not affected. Parts by others keep their own terms
(see Credits).

**Credit is welcome.** If 3DS-MCP helped you build or test something, a line like this in your README or credits would make me
happy. This is a wish, not a condition (the notices of the parts by others must stay):

> Developed with the help of [3DS-MCP](https://github.com/GuyShtainer/3DS-MCP) by Guy Shtainer.

## Legal

This project is not affiliated with, authorized or endorsed by Nintendo, LumaTeam, Anthropic or the authors of any tool
named here. Nintendo 3DS and New Nintendo 3DS are trademarks of Nintendo; they are used only to say what hardware the
software runs on. It is meant for testing and debugging your own homebrew on your own console.
