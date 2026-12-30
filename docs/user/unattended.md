# Unattended mode: the switch

Unattended mode is a program on the Mac, the **keeper**, that serves the console while nobody sits at the guard window.
It has a switch: a small icon in the Mac menu bar, the terminal, and one tool for agents.

The keeper is started by launchd. It has run with real consoles (2026-12-29), but its acceptance session has not been
done: treat unattended use as experimental ([STATUS.md](../../STATUS.md)).

`3ds-mcp menubar` builds the icon on your Mac into the Applications folder in your home folder and opens it. It needs
Apple's Command Line Tools (`xcode-select --install`), and you run it from the main checkout, not from a git worktree.
After an update of the program, or when the icon stays a question mark for more than a minute, run `3ds-mcp menubar`
again: it also restarts an icon that is already there. macOS may hide the icon: System Settings, Menu Bar (*unverified*).

| Icon | It means |
|---|---|
| filled controller | on: the keeper runs |
| outline controller | off |
| triangle with "!" | it needs you: open the menu and read the lines |
| three dots | switching |
| question mark | not known |

A filled controller does not say that a console is switched on: the icon cannot see that, and the menu says so
(`Not checked: whether the console is on.`). The tick `Unattended mode` switches. The tick `Agents may use this switch`
is set at first (allowed); untick it and an agent's `on` and `off` are refused. While it is allowed, an agent's `off` is
still refused while something plays, and when the keeper does not answer, so that this is not known. Your own `off`, by
click or command, always goes through: it also ends an `on` that is still starting. `Quit this icon (the keeper goes on)` removes the icon and leaves the keeper as it
is. The icon does not open at login; if you want that, add the app by hand in System Settings, General, Login Items
(*unverified*).

The same by command:

- `3ds-mcp unattended on`, `3ds-mcp unattended off`, `3ds-mcp unattended status`;
- `3ds-mcp unattended agents allow` or `forbid`, typed by a person at a terminal; without a word it shows the setting.

`on` needs your rules file (the unattended policy) first. Check a draft with `3ds-mcp policy check <draft>`, which
prints the commands that install it; [docs/user/unattended-policy.example.toml](unattended-policy.example.toml)
is an example. Install it yourself: an agent never does.

`on` makes a login item of macOS that starts the keeper again after each login. Run `3ds-mcp unattended off` before you
delete or move this folder. If the folder is already gone, take the login item away by hand:
`launchctl bootout gui/$(id -u)/org.threeds-mcp.keeper; rm ~/Library/LaunchAgents/org.threeds-mcp.keeper.plist`
