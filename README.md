# L3DSMCP

An [MCP](https://modelcontextprotocol.io) server that lets an AI assistant such as Claude drive a real **New 3DS
running [Luma3DS](https://github.com/LumaTeam/Luma3DS)** over your home Wi-Fi. The goal: move files, install and
launch homebrew, press buttons and touch the screen, read your own app's memory, and take exact screenshots — so a
homebrew developer can hand hardware testing to the assistant instead of doing every round by hand.

"L" is for Luma: the tool builds on what Luma's Rosalina already provides (InputRedirection, the GDB stub and its
file I/O, screenshots), plus [FBI](https://github.com/Steveice10/FBI) and [ftpd](https://github.com/mtheall/ftpd).

## Status

**Planning. Nothing is usable yet.** The project plan is in [docs/PLAN.md](docs/PLAN.md) and goes through two
independent reviews before any code is written; see [STATUS.md](STATUS.md) for what exists today.

## Safety, up front

Remote input on a real console can go wrong in ways an emulator cannot: Luma keeps the last injected input until it
receives a neutral one, even over the console's own buttons, and a Wi-Fi cut while input redirection or the debugger
is on may freeze the console. The plan treats these as design requirements (bounded input calls, a separate guard
process that releases input, a debugger restricted to your own apps, menu steps that check the screen before every
confirm, no POWER button). Until the tool exists and those guards are proven on hardware, do not point anything at a
console you care about.

## Requirements (planned)

- A New 3DS / New 2DS XL with Luma3DS v13.4 or newer, FBI and ftpd.
- A Mac first (macOS camera capture); other platforms later.
- Python 3.11+ with `uv`.

## License

GPLv3 — see [LICENSE](LICENSE).

Not affiliated with or endorsed by Nintendo or the Luma3DS team. Nintendo 3DS is a trademark of Nintendo.
