"""The ``3ds-mcp`` command: ``guard | neutral | stop | serve | stress [--folder F] [--steps N] | setup --host <ip> [--tools core|default|all] | setup --tools <group> |
setup --claude-code | pair <ip> [code] [--replace] | unknowns [--clear] | unattended on|off|status|agents|watch | menubar | screens [stop] [--console ID] | guardapp build|open|wait|host | unpark | doctor | init <project> [--dry-run] | calibrate [--results P] [--dry-run] | accept-calibration | hook pretooluse``.

``--host`` before the subcommand overrides ``console.toml`` on any command, but only while at most one console is configured.
``--console <id>`` (MULTI-CONSOLE 2.1) picks one console's files on ``neutral``, ``stop``, ``unknowns``, ``pair``, ``grants`` and
``rosalina install | remove | update | check``; with more than one console configured, ``neutral`` and ``stop`` reach every one,
and the other commands refuse until ``--console`` is given.
``neutral`` and ``stop`` talk straight to the console over UDP and never queue behind
the guard.
"""

from __future__ import annotations

import argparse
import os
import socket
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import NoReturn

from threeds_mcp import __version__, consoles, guardclient
from threeds_mcp.config import (
    ONE_CONSOLE_ID,
    ConfigError,
    ConsoleConfig,
    console_state_dir,
    console_toml_path as config_toml_path,
    guard_socket_path,
    ir_port,
    read_console_config,
    resolve_host,
    state_dir,
    validate_console_id,
    validate_host,
    write_console_config,
)
from threeds_mcp.guard import run_guard
from threeds_mcp.ir import send_neutral_sequence
from threeds_mcp.server.groups import GROUP_NAMES

CONSOLE_HELP = "the console id (n1, n2, o1 ...); needed when more than one console is configured"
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
    guard_parser.add_argument("--unattended", action="store_true",
                              help="run the keeper of the unattended policy; a person does not type this "
                                   "(`3ds-mcp unattended on` is the command for that)")
    for name, text in (("neutral", "send three neutral packets straight to the console (every configured console when "
                                   "there are several and no --console)"),
                       ("stop", "abort the guard (if up), then send neutral directly (every configured console when "
                                "there are several and no --console)")):
        sub.add_parser(name, help=text).add_argument("--console", metavar="ID", help=CONSOLE_HELP)
    sub.add_parser("serve", help="run the MCP server on stdio (logs go to stderr)")
    stress = sub.add_parser("stress", help="the stress runner (a terminal only; Guy starts it): the ramp S1..S6 and the burst")
    stress.add_argument("--folder", default="", help="the granted SD folder for the runner's 1 MB files (none: no put or get part)")
    stress.add_argument("--steps", type=int, default=6, dest="max_steps", help="at most this many ramp steps (1 to 6)")
    stress.add_argument("--step-s", type=float, default=None, dest="step_s", help="seconds per step (the plan's is 300)")
    stress.add_argument("--forget-journal", action="store_true", dest="forget_journal",
                        help="empty the put journal after a typed confirm (a terminal only; the card files stay)")
    policy = sub.add_parser("policy", help="the unattended policy: check a draft, or say what the installed file allows")
    policy_sub = policy.add_subparsers(dest="policy_cmd", required=True)
    policy_sub.add_parser("check", help="judge a draft and print the sudo lines (never runs them)").add_argument("file")
    policy_sub.add_parser("doctor", help="what the installed file allows")
    _add_unattended(sub)
    sub.add_parser("menubar", help="build the menu bar icon of the unattended switch and open it (macOS)")
    screens = sub.add_parser("screens", help="open the window that shows the consoles' screens while a stream runs (macOS)")
    screens.add_argument("action", nargs="?", choices=("start", "stop", "feed"), default="start",
                         help="stop closes it; feed is the process that keeps the window live (start runs it)")
    screens.add_argument("--console", metavar="ID", help="keep only this console's stream on (default: every enabled console)")
    _add_guardapp(sub)
    unpark = sub.add_parser("unpark", help="after you have done a parked console's hand step: remove its park "
                                           "(a terminal only, y/N; never a latch)")
    unpark.add_argument("--console", metavar="ID", help=CONSOLE_HELP)
    unknowns = sub.add_parser("unknowns", help="list unresolved UNKNOWN calls; --clear (terminal only, y/N) resets them")
    unknowns.add_argument("--clear", action="store_true", help="ask y/N on the terminal and clear the list")
    unknowns.add_argument("--console", metavar="ID", help=CONSOLE_HELP)
    accept = sub.add_parser("accept-calibration",
                            help="show the calibration's changes from the defaults in the guard window; on y, use them")
    accept.add_argument("--console", metavar="ID", help=CONSOLE_HELP)
    calibrate = sub.add_parser("calibrate",
                               help="write calibration.toml from the block in docs/phase0/RESULTS.md (never accepts it)")
    calibrate.add_argument("--results", type=Path, help="RESULTS.md path (default: the repo's docs/phase0/RESULTS.md)")
    calibrate.add_argument("--dry-run", action="store_true", dest="dry_run", help="print the table; write nothing")
    setup = sub.add_parser("setup", help="write console.toml (--host) or the Claude Code hook entry (--claude-code)")
    setup.add_argument("--host", dest="setup_host", help="console IP")
    setup.add_argument("--console", metavar="ID", help="write this console's own console.toml (default n1: today's file)")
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
    pair.add_argument("--console", metavar="ID", help="store the key and address under this console id (default n1)")
    sub.add_parser("doctor", help="one read-only line per setup check: ok, the fix line, or not checked (never arms, launches or writes; takes no machine lock); exit 1 only when a check names a fix, so exit 0 does not mean ready: \"not checked\" lines are never checked")
    _add_rosalina(sub)
    _add_init(sub)
    from threeds_mcp.runcli.main import add_run  # light: the heavy modules load only when a mode runs

    add_run(sub)
    maint_parser = sub.add_parser("maint")  # hidden (no help line): the keeper alone starts it
    maint_parser.add_argument("job", choices=["recover", "disarm", "unpark-check"])
    maint_parser.add_argument("--console", metavar="ID")  # required by the job, so that a missing one still gives its line
    maint_parser.add_argument("--neutral", choices=["yes", "no"])
    grants = sub.add_parser("grants", help="the SD folders the AI may write to: `grants list`, `grants revoke <folder>|--all`")
    grants.add_argument("--console", metavar="ID", help=CONSOLE_HELP)
    gsub = grants.add_subparsers(dest="grants_cmd", required=True)
    gsub.add_parser("list", help="show the folders granted on the console (besides /3ds-mcp and /3ds)")
    revoke = gsub.add_parser("revoke", help="take back one folder, or all of them (a human step; the console is asked)")
    revoke.add_argument("folder", nargs="?", help="the folder, for example /data/mine")
    revoke.add_argument("--all", action="store_true", dest="all_folders", help="every granted folder")
    tag = sub.add_parser("ftp-tag", help="with two or more consoles: write this console's card tag over FTP (a terminal only; a "
                         "person says which console answers)")
    tag.add_argument("--console", metavar="ID", help=CONSOLE_HELP)
    return parser


def _add_guardapp(sub: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    guardapp = sub.add_parser("guardapp", help="the guard as a Mac app, instead of the terminal window: build, open, wait")
    gsub = guardapp.add_subparsers(dest="guardapp_cmd", required=True)
    for name, text in (("build", "build the app when its source changed (from the main checkout)"),
                       ("open", "open the built app in the background"),
                       ("wait", "end as soon as the owner did something in the app (Claude runs this)"),
                       ("host", "the app's engine process; only the installed app can start it")):
        gsub.add_parser(name, help=text)


def _guardapp(command: str) -> int:
    """``guardapp``: each word loads only its own module."""
    if command == "wait":
        from threeds_mcp.guardapp import waitcmd

        return waitcmd.main()
    if command == "host":
        from threeds_mcp.guardapp import host

        return host.main()
    from threeds_mcp.guardapp import build

    return build.main(command)


def _add_unattended(sub: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    unattended = sub.add_parser("unattended", help="the keeper of the unattended policy: on, off, status, agents, watch")
    usub = unattended.add_subparsers(dest="unattended_cmd", required=True)
    for name, text in (("on", "start the keeper"), ("off", "stop the keeper")):
        usub.add_parser(name, help=text).add_argument("--by", choices=["menu"], help="used by the menu bar icon only")
    usub.add_parser("status", help="what runs, under which policy and what each console waits for")
    agents = usub.add_parser("agents", help="may agents use the switch? Without a word: show the setting")
    agents.add_argument("setting", nargs="?", choices=["allow", "forbid"], help="a person changes it, never an agent")
    agents.add_argument("--by", choices=["menu"], help="used by the menu bar icon only")
    usub.add_parser("watch", help="the menu's lines, for the menu bar icon")


def _unattended(args: argparse.Namespace) -> int:
    """``unattended``: the switch, its setting, the status and the menu's reader."""
    command = args.unattended_cmd
    if command == "status":
        from threeds_mcp.unattended import controlcmd  # late, here and below: keeps the hook fast

        return controlcmd.status(controlcmd.Parts())
    if command == "watch":
        from threeds_mcp.unattended import watch

        return watch.main()
    from threeds_mcp.unattended import caller, switch

    if command == "agents" and args.setting is None:
        allowed, problem = switch.agents_setting()
        print(f"agents: {'allowed' if allowed else 'forbidden'}{f' ({problem})' if problem else ''}")
        return 0
    turns_on = command == "on" or (command == "agents" and args.setting == "allow")  # what a kept click records
    try:
        asker = caller.who(args.by == "menu")
    except caller.NotTheMenu:
        print("--by menu is for the menu bar icon", file=sys.stderr)
        switch.keep_refused(turns_on, "the program did not take the click as this menu's; run 3ds-mcp menubar")
        return 2
    except caller.CannotSee:
        line = "could not see who asks; click again"
        print(line)
        switch.keep_refused(turns_on, line)
        return 1
    if command == "agents":
        return _set_agents(asker is caller.Caller.AGENT, asker is caller.Caller.MENU, args.setting == "allow")
    try:
        return switch.switch(turns_on, asker, folder=switch.folder_here(), tee=sys.stdout).code
    except Exception as exc:
        if asker is caller.Caller.MENU:  # the icon reads no output and no traceback
            switch.keep_refused(turns_on, f"the switch failed ({type(exc).__name__})")
        raise


def _set_agents(by_agent: bool, by_menu: bool, allowed: bool) -> int:
    """Change the setting for a person: the menu, or someone at a terminal; never an agent."""
    from threeds_mcp.stress.fence import NoTty, require_tty
    from threeds_mcp.unattended import switch

    if by_agent:
        print("an agent may not change this setting: a person does, in the menu bar or at a terminal")
        return 1
    if not by_menu:
        try:
            require_tty(0, 1, isatty=os.isatty)
        except NoTty:
            print("changing this setting needs a terminal: a person does it")
            return 2
    try:
        switch.set_agents(allowed)
    except OSError as exc:
        line = f"the setting could not be written (error {exc.errno})"
        print(line)
        if by_menu:
            switch.keep_refused(allowed, line)
        return 1
    print(f"agents: {'allowed' if allowed else 'forbidden'}")
    return 0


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
    install.add_argument("--console", metavar="ID", help="whose key the Mac stores (default n1: today's files)")
    install.add_argument("--new-key", action="store_true", dest="new_key",
                         help="with --sd and --console: replace the card's key with a fresh one stored under that id (asks "
                              "when the card holds another console's key)")
    install.add_argument("--replace", action="store_true",
                         help="with --new-key: re-key a card for an id that already holds a key (asks you to type the id)")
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
    remove.add_argument("--console", metavar="ID", help=CONSOLE_HELP)
    update = rsub.add_parser("update", help="send a new module build to the console over the link and stage it (a person "
                                            "presses A on the console's page to use it); needs a paired console")
    update.add_argument("--build-dir", type=Path, metavar="DIR", help="folder with rosalina.cxi and MANIFEST.json "
                        "(default: rosalina-mcp/out)")
    update.add_argument("--set", dest="set_name", metavar="NAME", help="the debug set (or `release`) to stage")
    update.add_argument("--console", metavar="ID", help=CONSOLE_HELP)
    ledger_cmd = update.add_mutually_exclusive_group()
    ledger_cmd.add_argument("--record-running", action="store_true",
                            help="after one STATUS read shows the console runs the build of --set NAME, put that build's frozen key on this "
                                 "Mac's update record; a person at a Terminal types the build's first 8 SHA digits. A check against slips, "
                                 "not a lock: the lock is the auto-update switch on the console's MCP page")
    ledger_cmd.add_argument("--clear-stop", action="store_true",
                            help="show why updates are stopped and clear the flag after a person at a Terminal types `clear` (reads no "
                                 "console; not a lock either)")
    ledger_cmd.add_argument("--apply", action="store_true",
                            help="run the whole module update: stage, apply, restart, check, commit and watch, with the console going back "
                                 "by itself when the check fails; a person at a Terminal types the new build's first 8 SHA digits. That "
                                 "check stops accidents, not an agent: the lock is the auto-update switch on the console's MCP page. "
                                 "Close any app first; lid open, on the charger")
    update.add_argument("--sitting", action="store_true",
                        help="with --apply: this is the AU-1 sitting; skips the two counts and marks the ledger rows")
    update.add_argument("--no-commit", action="store_true",
                        help="with --apply --sitting: run the health check but send no commit, so the console goes back by itself")
    ledger_cmd.add_argument("--settle", action="store_true",
                            help="after an update was started: read the console's state once, say whether the new module runs and is kept, "
                                 "went back, or is still waiting, and settle this Mac's update record; needs no typing; it never clears "
                                 "an UNKNOWN latch, and an UNKNOWN end of it writes one (clear it in the guard app, or in `3ds-mcp guard`, press c)")
    check = rsub.add_parser("check", help="go or no-go for the pinned Luma3DS (console on, debugger on); with a card, "
                                          "also the three-name report")
    check.add_argument("--console", metavar="ID", help=CONSOLE_HELP)
    cwhere = check.add_mutually_exclusive_group()
    cwhere.add_argument("--sd", metavar="MOUNT", help="where the card is mounted")
    cwhere.add_argument("--ftp", metavar="HOST:PORT", help="the console's ftpd")
    check.add_argument("--set", dest="set_name", metavar="NAME",
                       help="compare the card with this set's own build (needs --sd or --ftp); `release` for the release build")
    check.add_argument("--build-dir", type=Path, metavar="DIR", help="folder with the MANIFEST.json to compare the "
                       "card's rosalina.cxi with (default: rosalina-mcp/out)")


def _scope(args: argparse.Namespace, *, needs_one: bool = True) -> str | None:
    """The console id the command was told to use, or None for today's single-console behaviour (byte for byte).

    ``--host`` and ``--console`` do not go together, and ``--host`` is accepted only while at most one console is configured
    (S9). With several configured, a command that acts on one console (``needs_one``) refuses until ``--console`` is given:
    there is no default console, because a missing argument must never reach the wrong one. Raises ConfigError (fix line)."""
    console = getattr(args, "console", None)
    if console is not None:
        validate_console_id(console)
        if args.host:
            raise ConfigError("--host and --console do not go together; use --console <id>")
        return console
    configured = len(consoles.configured_ids())
    if args.host and configured > 1:
        raise ConfigError("--host works only with one configured console; use --console <id>")
    if needs_one and configured > 1:
        raise ConfigError("more than one console is configured; give --console <id>")
    return None


def _neutral_each(with_stop: bool) -> int:
    """`neutral` / `stop` with several consoles configured and no ``--console``: reach every configured console that has a
    host, enabled or not, at once, and print one line per id (the id only, never the address). Exit 0 when every console got
    its packets, 1 otherwise."""
    from concurrent.futures import ThreadPoolExecutor

    if with_stop:
        print("guard aborted" if guardclient.abort().get("ok") else "guard not reachable; sending neutral directly")
    ids = consoles.configured_ids()

    def one(console_id: str) -> str | None:
        host = consoles.host_of(console_id)
        if host is None:
            return None
        return f"{send_neutral(host, ir_port(host))}"

    with ThreadPoolExecutor(max_workers=len(ids)) as pool:
        results = list(pool.map(lambda console_id: _try(one, console_id), ids))
    code = 0
    for console_id, (count, problem) in zip(ids, results, strict=True):
        if count is None:
            code = 1
            print(f"{console_id}: nothing sent ({problem or 'its console.toml cannot be read'})")
        else:
            print(f"{console_id}: sent {count} neutral packets")
    return code


def _try(call: "Callable[[str], str | None]", console_id: str) -> tuple[str | None, str]:
    """Run ``call(console_id)``; (result, "") or (None, the error class name) when it raised an OSError."""
    try:
        return call(console_id), ""
    except OSError as exc:
        return None, type(exc).__name__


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
    if args.command == "ftp-tag":
        return _ftp_tag(args)
    if args.command == "doctor":
        return _doctor(args)
    if args.command == "guard" and args.unattended:  # before resolve_host: the keeper reads its consoles itself
        if args.phase0 or args.host:
            parser.error("guard --unattended goes with neither --phase0 nor --host")
        from threeds_mcp.unattended import controlcmd  # late: keeps the hook fast

        return controlcmd.run_unattended(Path(guard_socket_path()))
    if args.command == "unattended":
        return _unattended(args)
    if args.command == "menubar":
        from threeds_mcp.menubar import build

        return build.main()
    if args.command == "screens":
        from threeds_mcp import screenswindow  # late: keeps the hook fast

        return screenswindow.main(args.action, console_id=args.console)
    if args.command == "guardapp":
        return _guardapp(args.guardapp_cmd)
    if args.command == "unpark":
        from threeds_mcp.unattended import controlcmd

        try:
            which = _scope(args) or ONE_CONSOLE_ID
        except ConfigError as exc:
            print(f"3ds-mcp: {exc}", file=sys.stderr)
            return 2
        return controlcmd.unpark(controlcmd.Parts(), which)
    if args.command == "policy":
        from datetime import date

        from threeds_mcp.unattended import policycmd  # late: keeps the hook fast

        if args.policy_cmd == "check":
            return policycmd.check(Path(args.file), today=date.today(), out=sys.stdout)
        return policycmd.doctor(today=date.today(), out=sys.stdout)
    if args.command == "init":
        return _init(args)
    if args.command == "maint":  # before resolve_host: the job reads the console's own files
        from threeds_mcp.unattended import maint  # late: keeps the hook fast

        return maint.run_command(args.console, args.neutral, sys.stdout, job=args.job)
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
        return _unknowns(args)
    if args.command == "accept-calibration":
        import anyio

        from threeds_mcp.calibration import calibration_path, load_calibration
        from threeds_mcp.config import console_state_dir
        from threeds_mcp.server.calaccept import confirm_and_record  # late: only this command needs the guard client

        which = _scope(args) or ONE_CONSOLE_ID  # each console has its own calibration file and acceptance record (S3)
        return anyio.run(confirm_and_record, load_calibration(calibration_path(which)), console_state_dir(which), sys.stdout)
    if args.command == "calibrate":
        from threeds_mcp.calibrate import run_calibrate

        return run_calibrate(args.results, args.dry_run, sys.stdout, sys.stderr)
    if args.command == "stress":
        if args.forget_journal:
            from threeds_mcp.stress.real import main_forget_journal  # late, like main_stress

            return main_forget_journal()
        from threeds_mcp.stress.real import main_stress  # late: the server and the SDK are heavy

        return main_stress(args.folder, max(1, min(args.max_steps, 6)), args.step_s)
    if args.command == "serve":
        from threeds_mcp.server.app import serve  # late: the SDK is heavy and only `serve` needs it

        return serve()
    try:
        if args.command == "setup" and args.console is not None:
            return _setup_console(args)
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
        if args.command in ("neutral", "stop"):
            console_id = _scope(args, needs_one=False)
            if console_id is not None:
                return _neutral_one(console_id, with_stop=args.command == "stop")
            if len(consoles.configured_ids()) > 1:
                return _neutral_each(with_stop=args.command == "stop")
        host = resolve_host(args.host)
        port = ir_port(host)
        if args.command == "neutral":
            count = send_neutral(host, port)
            print(f"sent {count} neutral packets to {host}:{port}")
            return 0
        if args.command == "stop":
            return _stop(host, port)
        return run_guard(host, port, Path(guard_socket_path()), phase0=args.phase0, consoles=_guard_consoles(args))
    except ConfigError as exc:
        print(f"3ds-mcp: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"3ds-mcp: {exc}", file=sys.stderr)
        return 1


def _guard_consoles(args: argparse.Namespace) -> list[tuple[str, str, int, Path]] | None:
    """The consoles the guard serves (protocol 3): every enabled console with a host, each with its own latch folder. None with one
    console or with ``--host`` given: today's one-console guard."""
    ids = [console_id for console_id in consoles.enabled_ids() if consoles.host_of(console_id) is not None]
    if not ids or ids == [ONE_CONSOLE_ID] or getattr(args, "host", None):
        return None
    served = []
    for console_id in ids:
        host = resolve_host(None, console_id)
        served.append((console_id, host, ir_port(host), console_state_dir(console_id)))
    return served


def _neutral_one(console_id: str, *, with_stop: bool) -> int:
    """`neutral` / `stop` with ``--console``: the id's own host; the line names the id, never the address."""
    host = resolve_host(None, console_id)
    if with_stop:
        print("guard aborted" if guardclient.abort(console_id=console_id).get("ok") else "guard not reachable; sending neutral directly")
    print(f"{console_id}: sent {send_neutral(host, ir_port(host))} neutral packets")
    return 0


def _unknowns(args: argparse.Namespace) -> int:
    """`unknowns [--clear] [--console ID]`. With several consoles and no ``--console`` the list shows each id; a clear needs the id."""
    from threeds_mcp.run.unknowns import run_unknowns

    try:
        console_id = _scope(args, needs_one=args.clear)
    except ConfigError as exc:
        print(f"3ds-mcp: {exc}", file=sys.stderr)
        return 2
    ids = [console_id] if console_id is not None else (consoles.configured_ids() if len(consoles.configured_ids()) > 1 else [None])
    code = 0
    for each in ids:
        if each is not None and len(ids) > 1:
            print(f"== {each} ==")
        directory = console_state_dir(each) if each is not None else state_dir()
        code = max(code, run_unknowns(directory, clear=args.clear, out=sys.stdout, stdin_tty=sys.stdin.isatty(),
                                      stdout_tty=sys.stdout.isatty(), ask=input))
    return code


def _setup_console(args: argparse.Namespace) -> int:
    """`setup --console ID --host IP [--tools G]`: write that console's own console.toml (a taken address is refused, ids named)."""
    console_id = validate_console_id(args.console)
    given = args.setup_host or args.host
    try:
        old = read_console_config(console_id=console_id)
    except ConfigError:
        old = None
    if given is None and old is None:
        print("3ds-mcp: setup --console needs --host <ip> for a console that has no console.toml yet", file=sys.stderr)
        return 2
    host = validate_host(given) if given else old.host  # type: ignore[union-attr]
    consoles.check_host_free(console_id, host)
    base = old or ConsoleConfig(host)
    tools = args.setup_tools if args.setup_tools is not None else base.tools
    path = write_console_config(ConsoleConfig(host, base.combo, base.denylist, base.read_paths, base.put_sources, tools),
                                path=config_toml_path(console_id))
    print(f"wrote {path}")
    return 0


def _pair(args: argparse.Namespace) -> int:
    """Run `pair <console-ip> [code]`: the key and the address go to the server's config folder (the console's own folder
    with ``--console``). A taken address or a key another id holds is refused before anything is stored."""
    import getpass

    from threeds_mcp.config import KeyShared, find_key_owner, read_rosalina_key, rosalina_key_path, store_rosalina_key
    from threeds_mcp.link.pairing import run_pair, write_key_atomic

    try:
        scoped = _scope(args)
        console_id = scoped or ONE_CONSOLE_ID
        host = validate_host(args.pair_host)
        if scoped is not None:
            consoles.check_host_free(console_id, host)
    except ConfigError as exc:
        print(f"3ds-mcp: {exc}", file=sys.stderr)
        return 2
    code = args.pair_code
    if code is None:
        code = getpass.getpass("pairing code: ") if sys.stdin.isatty() else sys.stdin.readline()

    def save_host(address: str) -> None:
        try:
            old = read_console_config(console_id=console_id)
        except ConfigError:
            old = ConsoleConfig(address)
        write_console_config(ConsoleConfig(address, old.combo, old.denylist, old.read_paths, old.put_sources, old.tools),
                             path=config_toml_path(console_id) if scoped is not None else None)

    def replace_key(key: bytes) -> None:
        other = find_key_owner(key, excluding=console_id)
        if other is not None:
            raise KeyShared((console_id, other))
        write_key_atomic(rosalina_key_path(console_id), key)

    if scoped is None:  # today's calls, unchanged
        return run_pair(
            host, code, sys.stdout, sys.stderr, replace=args.replace, read_key=read_rosalina_key,
            store_key=store_rosalina_key, save_host=save_host,
            replace_key=lambda key: write_key_atomic(rosalina_key_path(), key),
        )
    return run_pair(
        host, code, sys.stdout, sys.stderr, replace=args.replace, read_key=lambda: read_rosalina_key(console_id),
        store_key=lambda key: store_rosalina_key(key, console_id), save_host=save_host, replace_key=replace_key,
    )


def _doctor(args: argparse.Namespace) -> int:
    """`doctor`: read the setup once, print one line per check; exit 1 when any check names a fix."""
    from threeds_mcp import doctor

    results = doctor.run_checks(doctor.gather(args.host))
    for result in results:
        print(result.line())
    return doctor.exit_code(results)


def _ftp_tag(args: argparse.Namespace, *, isatty: Callable[[int], bool] = os.isatty, ask: Callable[[str], str] = input) -> int:
    """`ftp-tag`: a person says which console answers at the configured address, and its card gets this Mac's tag for it."""
    from threeds_mcp.files import cardtag
    from threeds_mcp.files.ftpconn import Done, FtpConn
    from threeds_mcp.files.ftpls import FTPD_PORT
    from threeds_mcp.stress.fence import NoTty, require_tty

    try:
        require_tty(0, 1, isatty=isatty)
    except NoTty:
        print("3ds-mcp: ftp-tag needs a terminal: a person does it", file=sys.stderr)
        return 2
    try:
        console_id = _scope(args)
        host = resolve_host(args.host, console_id)
    except ConfigError as exc:
        print(f"3ds-mcp: {exc}", file=sys.stderr)
        return 2
    print("Turn ftpd on on that console. Its address is on its screen.")
    if ask("Type the last number of the address shown there: ").strip() != host.rsplit(".", 1)[-1]:
        print("3ds-mcp: that is not the address this console is set up with; nothing was sent", file=sys.stderr)
        return 1
    mine = console_id or ONE_CONSOLE_ID
    opened = FtpConn.open(host, FTPD_PORT, console_id=mine)
    if not isinstance(opened, Done):
        print(f"3ds-mcp: ftpd could not be used: {opened.text}", file=sys.stderr)
        return 1
    others = [console_state_dir(other) for other in consoles.configured_ids() if other != mine]
    try:
        why = cardtag.write_by_person(opened.value, console_state_dir(mine), others)
    finally:
        opened.value.close()
    if why is not None:
        print(f"3ds-mcp: {why}", file=sys.stderr)
        return 1
    print("the card tag is on the card")
    return 0


def _grants(args: argparse.Namespace) -> int:
    """`grants list` and `grants revoke <folder>|--all`: both send to the console over the link (a human step)."""
    from threeds_mcp.files.grants import GrantLog
    from threeds_mcp.link.client import default_link_target

    if args.grants_cmd == "revoke" and args.all_folders == (args.folder is not None):
        print("3ds-mcp: give a folder, or --all (not both, not neither)", file=sys.stderr)
        return 2
    try:
        console_id = _scope(args)
        scoped = {} if console_id is None else {"target": default_link_target(console_id), "log": GrantLog.for_console(console_id)}
    except ConfigError as exc:
        print(f"3ds-mcp: {exc}", file=sys.stderr)
        return 2
    if args.grants_cmd != "revoke":
        return _grants_run(args, scoped, console_id)
    from threeds_mcp.server.consolehold import console_hold

    with console_hold(console_state_dir(console_id or ONE_CONSOLE_ID)) as refusal:  # M3: nothing is sent at a latch or a held console
        if refusal is not None:
            print(f"3ds-mcp: grants revoke: {refusal}", file=sys.stderr)
            return 2
        return _grants_run(args, scoped, console_id)


def _grants_run(args: argparse.Namespace, scoped: dict, console_id: str | None) -> int:
    """Call the grants command and write the pending latch for an UNKNOWN revoke (the caller holds the lock for a revoke)."""
    from threeds_mcp.files.grants import cli_grants
    from threeds_mcp.server import latchfiles

    code, text = cli_grants(args.grants_cmd, getattr(args, "folder", None), all_folders=getattr(args, "all_folders", False),
                            **scoped)
    print(text, file=sys.stderr if code else sys.stdout)
    if code == 3:  # UNKNOWN latches the server too; the guard loads this record at its start
        try:
            latchfiles.write_pending("grants revoke: unsettled", console_state_dir(console_id or latchfiles.ONE_CONSOLE_ID),
                                     console_id=console_id or latchfiles.ONE_CONSOLE_ID)  # R2-S1: the id's own folder
        except OSError:
            print("the latch record could not be written; latch the server by hand.", file=sys.stderr)
    return code


def _rosalina(args: argparse.Namespace) -> int:
    """Run `rosalina install`, `check`, `update` or `remove`."""
    if args.rosalina_cmd == "install":
        from threeds_mcp.rosalina.install import run_install

        try:
            if not args.drill:
                _scope(args)  # several consoles and no --console: a key must never go to a default one
        except ConfigError as exc:
            print(f"3ds-mcp: {exc}", file=sys.stderr)
            return 2
        return run_install(args, sys.stdout, sys.stderr, ask=input, is_tty=sys.stdin.isatty())
    if args.rosalina_cmd == "remove":
        from threeds_mcp.config import read_rosalina_key
        from threeds_mcp.link.client import LinkTarget
        from threeds_mcp.rosalina.remove import run_remove

        try:
            console_id = _scope(args)
            key = read_rosalina_key() if console_id is None else read_rosalina_key(console_id)
            target = None if key is None else LinkTarget(resolve_host(args.host, console_id or ONE_CONSOLE_ID), key)
        except ConfigError as exc:
            print(f"3ds-mcp: {exc}", file=sys.stderr)
            return 2
        return run_remove(sys.stdout, sys.stderr, target=target, assume_yes=args.yes, is_tty=sys.stdin.isatty(),
                          latch_dir=None if console_id is None else console_state_dir(console_id), console_id=console_id)
    if args.rosalina_cmd == "update" and (args.record_running or args.clear_stop or args.settle or args.apply):
        try:
            console_id = _scope(args)
        except ConfigError as exc:
            print(f"3ds-mcp: {exc}", file=sys.stderr)
            return 2
        if args.clear_stop:
            from threeds_mcp.rosalina.updatecmds import run_clear_stop

            return run_clear_stop(sys.stdout, sys.stderr, console_id=console_id, ask=input, is_tty=sys.stdin.isatty())
        from threeds_mcp.config import read_rosalina_key
        from threeds_mcp.link.client import LinkTarget
        from threeds_mcp.rosalina.updatecmds import run_apply, run_record_running, run_settle

        try:
            key = read_rosalina_key() if console_id is None else read_rosalina_key(console_id)
            target = None if key is None else LinkTarget(resolve_host(args.host, console_id or ONE_CONSOLE_ID), key)
        except ConfigError as exc:
            print(f"3ds-mcp: {exc}", file=sys.stderr)
            return 2
        if args.apply:
            return run_apply(sys.stdout, sys.stderr, target=target, set_name=args.set_name, build_dir=args.build_dir,
                             console_id=console_id, sitting=args.sitting, no_commit=args.no_commit, ask=input,
                             is_tty=sys.stdin.isatty())
        if args.settle:
            return run_settle(sys.stdout, sys.stderr, target=target, console_id=console_id, is_tty=sys.stdin.isatty())
        return run_record_running(sys.stdout, sys.stderr, target=target, set_name=args.set_name, build_dir=args.build_dir,
                                  console_id=console_id, ask=input, is_tty=sys.stdin.isatty())
    if args.rosalina_cmd == "update":
        from threeds_mcp.config import read_rosalina_key
        from threeds_mcp.link.client import LinkTarget
        from threeds_mcp.rosalina.update import run_update

        try:
            console_id = _scope(args)
            key = read_rosalina_key() if console_id is None else read_rosalina_key(console_id)
            target = None if key is None else LinkTarget(resolve_host(args.host, console_id or ONE_CONSOLE_ID), key)
        except ConfigError as exc:
            print(f"3ds-mcp: {exc}", file=sys.stderr)
            return 2
        return run_update(sys.stdout, sys.stderr, target=target, build_dir=args.build_dir, set_name=args.set_name,
                          latch_dir=None if console_id is None else console_state_dir(console_id), console_id=console_id)
    from threeds_mcp.rosalina.check import run_check

    if getattr(args, "set_name", None) and args.sd is None and args.ftp is None:
        print("3ds-mcp: rosalina check: --set needs a card to compare: pass --sd or --ftp", file=sys.stderr)
        return 2
    try:
        console_id = _scope(args)
    except ConfigError as exc:
        print(f"3ds-mcp: {exc}", file=sys.stderr)
        return 2
    try:
        host: str | None = resolve_host(args.host, console_id or ONE_CONSOLE_ID)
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
