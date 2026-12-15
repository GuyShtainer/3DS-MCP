"""The ``3ds-mcp`` command: ``guard | neutral | stop | serve | setup --host <ip> [--tools core|default|all] | setup --tools <group> |
setup --claude-code | pair <ip> [code] [--replace] | unknowns [--clear] | doctor | init <project> [--dry-run] | calibrate [--results P] [--dry-run] | accept-calibration | hook pretooluse``.

``--host`` before the subcommand overrides ``console.toml`` on any command.
``neutral`` and ``stop`` talk straight to the console over UDP and never queue behind
the guard.
"""

from __future__ import annotations

import argparse
import socket
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import NoReturn

from threeds_mcp import __version__, guardclient
from threeds_mcp.config import (
    ConfigError,
    ConsoleConfig,
    guard_socket_path,
    ir_port,
    read_console_config,
    resolve_host,
    validate_host,
    write_console_config,
)
from threeds_mcp.guard import run_guard
from threeds_mcp.ir import send_neutral_sequence
from threeds_mcp.server.groups import GROUP_NAMES

NEUTRAL_REPEATS = 3
NEUTRAL_GAP_S = 0.02


def send_neutral(host: str, port: int, repeats: int = NEUTRAL_REPEATS) -> int:
    """Send ``repeats`` neutral packets straight over UDP, 20 ms apart, then wait the 50 ms settle (PLAN 4.3); return how
    many were sent."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        return send_neutral_sequence(lambda packet: sock.sendto(packet, (host, port)), repeats=repeats, gap_s=NEUTRAL_GAP_S)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="3ds-mcp", description=__doc__)
    parser.add_argument("--host", help="console IP; overrides console.toml")
    parser.add_argument("--version", action="version", version=f"3ds-mcp {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    guard_parser = sub.add_parser("guard", help="run the guard (foreground TTY; you grant the lease here)")
    guard_parser.add_argument("--phase0", action="store_true",
                              help="Phase 0 sittings only: any local process may play until the first hello")
    sub.add_parser("neutral", help="send three neutral packets straight to the console")
    sub.add_parser("stop", help="abort the guard (if up), then send neutral directly")
    sub.add_parser("serve", help="run the MCP server on stdio (logs go to stderr)")
    unknowns = sub.add_parser("unknowns", help="list unresolved UNKNOWN calls; --clear (terminal only, y/N) resets them")
    unknowns.add_argument("--clear", action="store_true", help="ask y/N on the terminal and clear the list")
    sub.add_parser("accept-calibration",
                   help="show the calibration's changes from the defaults in the guard window; on y, use them")
    calibrate = sub.add_parser("calibrate",
                               help="write calibration.toml from the block in docs/phase0/RESULTS.md (never accepts it)")
    calibrate.add_argument("--results", type=Path, help="RESULTS.md path (default: the repo's docs/phase0/RESULTS.md)")
    calibrate.add_argument("--dry-run", action="store_true", dest="dry_run", help="print the table; write nothing")
    setup = sub.add_parser("setup", help="write console.toml (--host) or the Claude Code hook entry (--claude-code)")
    setup.add_argument("--host", dest="setup_host", help="console IP")
    setup.add_argument("--tools", choices=GROUP_NAMES, dest="setup_tools",
                       help="write the tool group to console.toml (core | default | all; none written = all); "
                            "THREEDS_MCP_TOOLS overrides it")
    setup.add_argument("--claude-code", action="store_true", dest="claude_code",
                       help="print and (on y) merge the sub-agent fence hook into ~/.claude/settings.json")
    hook = sub.add_parser("hook", help="Claude Code hook entry points (stdlib only; reads JSON on stdin)")
    hook.add_argument("event", choices=["pretooluse"])
    pair = sub.add_parser("pair", help="pair this Mac with the console's MCP page: 3ds-mcp pair <console-ip> <code>")
    pair.add_argument("pair_host", metavar="console-ip", help="the console's IP, as the MCP page shows it")
    pair.add_argument("pair_code", metavar="code", nargs="?",
                      help="the 8-character code on the console's screen (asked for on the terminal if left out)")
    pair.add_argument("--replace", action="store_true", help="replace the link key this Mac already holds")
    sub.add_parser("doctor", help="one read-only line per setup check: ok, the fix line, or not checked (never arms, launches or writes; takes no machine lock); exit 1 only when a check names a fix, so exit 0 does not mean ready: \"not checked\" lines are never checked")
    _add_rosalina(sub)
    _add_init(sub)
    from threeds_mcp.runcli.main import add_run  # light: the heavy modules load only when a mode runs

    add_run(sub)
    grants = sub.add_parser("grants", help="the SD folders the AI may write to: `grants list`, `grants revoke <folder>|--all`")
    gsub = grants.add_subparsers(dest="grants_cmd", required=True)
    gsub.add_parser("list", help="show the folders granted on the console (besides /3ds-mcp and /3ds)")
    revoke = gsub.add_parser("revoke", help="take back one folder, or all of them (a human step; the console is asked)")
    revoke.add_argument("folder", nargs="?", help="the folder, for example /data/mine")
    revoke.add_argument("--all", action="store_true", dest="all_folders", help="every granted folder")
    return parser


def _init_usage_error(message: str) -> NoReturn:
    """argparse's error for `init`: one `init: usage:` line on stderr, exit 2 (plan 5)."""
    print(f"init: usage: {message}", file=sys.stderr)
    raise SystemExit(2)


def _add_init(sub: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    """The `init <project>` sub-command: write a manifest and a starter recipe from a project's built files (B1)."""
    init = sub.add_parser("init", help="write a manifest and a starter recipe for a built project into the state folder "
                                       "(never overwrites; no console needed)")
    init.add_argument("project", type=Path, help="the project folder (holds the Makefile and the built .cia or .3dsx)")
    init.add_argument("--name", help="manifest name (default: the folder name, lower-cased)")
    init.add_argument("--kind", choices=["cia", "3dsx", "two-core", "plugin-target"], help="default: read from the build")
    init.add_argument("--cia", type=Path, metavar="F", help="the built .cia (default: <TARGET>.cia)")
    init.add_argument("--3dsx", type=Path, dest="threedsx", metavar="F", help="the built .3dsx (default: <TARGET>.3dsx)")
    init.add_argument("--elf", type=Path, metavar="F", help="the built ELF (default: the build record's, else <TARGET>.elf)")
    init.add_argument("--rsf", type=Path, metavar="F", help="the RSF (default: the Makefile's RSF, else app.rsf)")
    init.add_argument("--makefile", type=Path, metavar="F", help="the Makefile (default: <project>/Makefile)")
    init.add_argument("--target-cia", type=Path, metavar="F", help="plugin target: the .cia of the game or app the plugin runs in")
    init.add_argument("--title-id", metavar="HEX16", help="the 16-digit title id (needed for a .3dsx)")
    init.add_argument("--process-name", metavar="NAME", help="the process name the console lists")
    init.add_argument("--boot-log", metavar="SDPATH", help="an SD path the app writes its build id to at boot")
    init.add_argument("--kill-safe", action="store_true", help="write kill_safe = true (only if a kill loses nothing)")
    init.add_argument("--state-dir", type=Path, metavar="DIR", help="where to write (default: the server's state folder)")
    init.add_argument("--dry-run", action="store_true", dest="dry_run", help="print both files and the check; write nothing")
    init.error = _init_usage_error  # type: ignore[method-assign]  # plan 5: the first stderr line starts `init: usage:`


def _init(args: argparse.Namespace) -> int:
    """Run `init <project>`: no console and no host, so it runs before `resolve_host`."""
    from threeds_mcp.initcmd.model import InitOptions
    from threeds_mcp.initcmd.run import run_init  # late: only this command needs the init package

    opts = InitOptions(args.project, args.name, args.kind, args.cia, args.threedsx, args.elf, args.rsf, args.makefile,
                       args.target_cia, args.title_id, args.process_name, args.boot_log, args.kill_safe, args.state_dir,
                       args.dry_run)
    return run_init(opts, sys.stdout, sys.stderr)


def _add_rosalina(sub: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    """The `rosalina install | check` sub-commands (PLAN section 3.2 of the Rosalina-MCP phase)."""
    from threeds_mcp.rosalina.install import NEXT_STEPS

    rosalina = sub.add_parser("rosalina", help="install the Rosalina-MCP module on the SD card, or check the Luma version")
    rsub = rosalina.add_subparsers(dest="rosalina_cmd", required=True)
    install = rsub.add_parser(
        "install", formatter_class=argparse.RawDescriptionHelpFormatter,
        help="put the module on the SD card (once per build)",
        description="Check the build file, check the card for leftovers, copy to rosalina.cxi.new, read it back,\n"
                    "swap by delete then rename, report the three names, and write the link key if the card has none.\n"
                    "Stops at the first failure with exit code 1.",
        epilog=NEXT_STEPS)
    where = install.add_mutually_exclusive_group(required=True)
    where.add_argument("--sd", metavar="MOUNT", help="where the card is mounted")
    where.add_argument("--ftp", metavar="HOST:PORT", help="the console's ftpd")
    install.add_argument("--keep", action="append", default=[], metavar="NAME",
                         help="let this leftover file pass (repeatable), after reading what it does")
    install.add_argument("--drill", action="store_true",
                         help="install only the NCCX drill file (rosalina-drill.cxi); no key is written")
    install.add_argument("--key-over-ftp", action="store_true",
                         help="with --ftp, also write the link key; this SENDS THE KEY IN CLEAR over the Wi-Fi. "
                              "Without it an --ftp install writes no key (use --sd once)")
    install.add_argument("--set", dest="set_name", metavar="NAME",
                         help="the debug set (or `release`) this sitting wants; reads rosalina-debug-NAME.cxi and its manifest")
    install.add_argument("--build-dir", type=Path, metavar="DIR", help="folder with rosalina.cxi and MANIFEST.json "
                         "(default: rosalina-mcp/out)")
    remove = rsub.add_parser("remove", help="rename the module on the console to rosalina.cxi.off (do this before a "
                                            "Luma update); takes effect at the next boot")
    remove.add_argument("--yes", action="store_true", help="do not ask")
    update = rsub.add_parser("update", help="send a new module build to the console over the link and stage it (a person "
                                            "presses A on the console's page to use it); needs a paired console")
    update.add_argument("--build-dir", type=Path, metavar="DIR", help="folder with rosalina.cxi and MANIFEST.json "
                        "(default: rosalina-mcp/out)")
    update.add_argument("--set", dest="set_name", metavar="NAME", help="the debug set (or `release`) to stage")
    check = rsub.add_parser("check", help="go or no-go for the pinned Luma3DS (console on, debugger on); with a card, "
                                          "also the three-name report")
    cwhere = check.add_mutually_exclusive_group()
    cwhere.add_argument("--sd", metavar="MOUNT", help="where the card is mounted")
    cwhere.add_argument("--ftp", metavar="HOST:PORT", help="the console's ftpd")
    check.add_argument("--set", dest="set_name", metavar="NAME",
                       help="compare the card with this set's own build (needs --sd or --ftp); `release` for the release build")
    check.add_argument("--build-dir", type=Path, metavar="DIR", help="folder with the MANIFEST.json to compare the "
                       "card's rosalina.cxi with (default: rosalina-mcp/out)")


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point; returns the process exit code."""
    parser = _build_parser()
    args, extra = parser.parse_known_args(argv)
    if extra:  # argparse reports leftovers from the root parser, so `init.error` never sees them
        message = f"unrecognized arguments: {' '.join(extra)}"
        if args.command == "init":
            _init_usage_error(message)
        parser.error(message)
    if args.command == "hook":
        from threeds_mcp.fence.hook import main as hook_main  # late: keeps the hook fast

        return hook_main()
    if args.command == "rosalina":
        return _rosalina(args)
    if args.command == "pair":
        return _pair(args)
    if args.command == "grants":
        return _grants(args)
    if args.command == "doctor":
        return _doctor(args)
    if args.command == "init":
        return _init(args)
    if args.command == "run":  # before resolve_host: the emulator and report modes need no console and no config
        from threeds_mcp.runcli.main import run_main

        return run_main(args)
    if args.command == "setup" and args.claude_code:
        from threeds_mcp.fence.setup import run_setup

        return run_setup(home=Path.home(), out=sys.stdout, is_tty=sys.stdin.isatty(), ask=input)
    if args.command == "setup" and not (args.setup_host or args.host or args.setup_tools):
        print("3ds-mcp: setup needs --host <ip>, --tools <group> or --claude-code", file=sys.stderr)
        return 2
    if args.command == "unknowns":
        from threeds_mcp.config import state_dir
        from threeds_mcp.run.unknowns import run_unknowns

        return run_unknowns(state_dir(), clear=args.clear, out=sys.stdout, stdin_tty=sys.stdin.isatty(),
                            stdout_tty=sys.stdout.isatty(), ask=input)
    if args.command == "accept-calibration":
        import anyio

        from threeds_mcp.calibration import load_calibration
        from threeds_mcp.config import state_dir
        from threeds_mcp.server.calaccept import confirm_and_record  # late: only this command needs the guard client

        return anyio.run(confirm_and_record, load_calibration(), state_dir(), sys.stdout)
    if args.command == "calibrate":
        from threeds_mcp.calibrate import run_calibrate

        return run_calibrate(args.results, args.dry_run, sys.stdout, sys.stderr)
    if args.command == "serve":
        from threeds_mcp.server.app import serve  # late: the SDK is heavy and only `serve` needs it

        return serve()
    try:
        if args.command == "setup":
            given = args.setup_host or args.host
            if given:
                host = validate_host(given)
                try:
                    old = read_console_config()
                except ConfigError:
                    old = ConsoleConfig(host)
            else:  # `setup --tools <group>` alone: change the key, keep the host (and every other key) of the existing file
                old = read_console_config()
                host = old.host
            tools = args.setup_tools if args.setup_tools is not None else old.tools  # the key is written only when asked for
            path = write_console_config(
                ConsoleConfig(host, old.combo, old.denylist, old.read_paths, old.put_sources, tools))
            print(f"wrote {path}")
            return 0
        host = resolve_host(args.host)
        port = ir_port(host)
        if args.command == "neutral":
            count = send_neutral(host, port)
            print(f"sent {count} neutral packets to {host}:{port}")
            return 0
        if args.command == "stop":
            return _stop(host, port)
        return run_guard(host, port, Path(guard_socket_path()), phase0=args.phase0)
    except ConfigError as exc:
        print(f"3ds-mcp: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"3ds-mcp: {exc}", file=sys.stderr)
        return 1


def _pair(args: argparse.Namespace) -> int:
    """Run `pair <console-ip> [code]`: the key and the address go to the server's config folder."""
    import getpass

    from threeds_mcp.config import read_rosalina_key, rosalina_key_path, store_rosalina_key
    from threeds_mcp.link.pairing import run_pair, write_key_atomic

    try:
        host = validate_host(args.pair_host)
    except ConfigError as exc:
        print(f"3ds-mcp: {exc}", file=sys.stderr)
        return 2
    code = args.pair_code
    if code is None:
        code = getpass.getpass("pairing code: ") if sys.stdin.isatty() else sys.stdin.readline()

    def save_host(address: str) -> None:
        try:
            old = read_console_config()
        except ConfigError:
            old = ConsoleConfig(address)
        write_console_config(ConsoleConfig(address, old.combo, old.denylist, old.read_paths, old.put_sources, old.tools))

    return run_pair(
        host, code, sys.stdout, sys.stderr, replace=args.replace, read_key=read_rosalina_key,
        store_key=store_rosalina_key, save_host=save_host,
        replace_key=lambda key: write_key_atomic(rosalina_key_path(), key),
    )


def _doctor(args: argparse.Namespace) -> int:
    """`doctor`: read the setup once, print one line per check; exit 1 when any check names a fix."""
    from threeds_mcp import doctor

    results = doctor.run_checks(doctor.gather(args.host))
    for result in results:
        print(result.line())
    return doctor.exit_code(results)


def _grants(args: argparse.Namespace) -> int:
    """`grants list` and `grants revoke <folder>|--all`: both send to the console over the link (a human step)."""
    from threeds_mcp.files.grants import cli_grants
    from threeds_mcp.server import latchfiles

    if args.grants_cmd == "revoke" and args.all_folders == (args.folder is not None):
        print("3ds-mcp: give a folder, or --all (not both, not neither)", file=sys.stderr)
        return 2
    code, text = cli_grants(args.grants_cmd, getattr(args, "folder", None), all_folders=getattr(args, "all_folders", False))
    print(text, file=sys.stderr if code else sys.stdout)
    if code == 3:  # UNKNOWN latches the server too; the guard loads this record at its start
        try:
            latchfiles.write_pending("grants revoke: unsettled", console_id=latchfiles.ONE_CONSOLE_ID)
        except OSError:
            print("the latch record could not be written; latch the server by hand.", file=sys.stderr)
    return code


def _rosalina(args: argparse.Namespace) -> int:
    """Run `rosalina install`, `check`, `update` or `remove`."""
    if args.rosalina_cmd == "install":
        from threeds_mcp.rosalina.install import run_install

        return run_install(args, sys.stdout, sys.stderr)
    if args.rosalina_cmd == "remove":
        from threeds_mcp.config import read_rosalina_key
        from threeds_mcp.link.client import LinkTarget
        from threeds_mcp.rosalina.remove import run_remove

        try:
            key = read_rosalina_key()
            target = None if key is None else LinkTarget(resolve_host(args.host), key)
        except ConfigError as exc:
            print(f"3ds-mcp: {exc}", file=sys.stderr)
            return 2
        return run_remove(sys.stdout, sys.stderr, target=target, assume_yes=args.yes, is_tty=sys.stdin.isatty())
    if args.rosalina_cmd == "update":
        from threeds_mcp.config import read_rosalina_key
        from threeds_mcp.link.client import LinkTarget
        from threeds_mcp.rosalina.update import run_update

        try:
            key = read_rosalina_key()
            target = None if key is None else LinkTarget(resolve_host(args.host), key)
        except ConfigError as exc:
            print(f"3ds-mcp: {exc}", file=sys.stderr)
            return 2
        return run_update(sys.stdout, sys.stderr, target=target, build_dir=args.build_dir, set_name=args.set_name)
    from threeds_mcp.rosalina.check import run_check

    if getattr(args, "set_name", None) and args.sd is None and args.ftp is None:
        print("3ds-mcp: rosalina check: --set needs a card to compare: pass --sd or --ftp", file=sys.stderr)
        return 2
    try:
        host: str | None = resolve_host(args.host)
    except ConfigError:
        host = None
    return run_check(args, sys.stdout, sys.stderr, host)


def _stop(host: str, port: int) -> int:
    reply = guardclient.abort()
    if reply.get("ok"):
        print("guard aborted")
    else:
        print("guard not reachable; sending neutral directly")
    count = send_neutral(host, port)
    print(f"sent {count} neutral packets to {host}:{port}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
