# When a tool says no

The kit's reasons, in plain words. A refused answer changed nothing on the console. An unknown answer means the
server cannot tell what happened; it stops until you look and clear it.

| Reason | What it means | What you do |
|---|---|---|
| `kit_absent` | The server has no kit client: no reviewed kit app, or its manifest is not accepted, or the server was not restarted after it. | Do [hand-setup.md](hand-setup.md). |
| `kit_hash_unreviewed` | A kit app `.cia` sent with `n3ds_title_install` is a build the security review has not passed. (An FBI install is never hash-checked by the server: check it yourself, [hand-setup.md](hand-setup.md).) | Install a reviewed build. |
| `kit_refused` | The kit app said no (its own reason is in the answer), or a listed title's `code.ips` was asked for: that is not built. | `n3ds_kit_status` shows what it allows. |
| `kit_no_result` (unknown) | The kit app left no answer. | Read the journal with `n3ds_kit_status` first, then clear the latch. |
| `plugin_loader_off` | The plugin loader is off. | Turn it on in the Rosalina menu by hand, then ask again. |
| `game_patching_off` | Game patching is off. | Turn it on in Luma's settings by hand, then ask again. |
| `mem_no_save_copy` | A `code.ips` run has no save copy of this run. | `n3ds_kit_save` `op="out"` (and `ext_out`), then ask again. |
| `effects_clash` | Another effect is live on this title. | End it with `n3ds_run_end` or its clear tool. |
| `archive_unsure` (unknown) | A cut-off save operation may have left the save half done. | Restore the copy the answer names with `n3ds_kit_save` `op="in"`, then clear the latch. |
| `restore_refused` | The console refused the restore. | Keep the current save, or put the named copy back. |
| `catch_live` | A crash catch is open. | `n3ds_catch_end`, then ask again. |
| `title_faulted` | The title is stopped on a fault. | Read it with `n3ds_catch_log`, then end the catch. |
| `c10_untracked` | The build is not a clean, committed build with a record. | [build-record.md](build-record.md). |
| `c10_scan_hit` | The scan found a reach into system services. | Only you, at the guard window, can say yes. |
| `c10_secure_value` | The build calls the secure-value or secure-save services. | Remove the call and build again; there is no yes. |
| `netloader_absent` | The Homebrew Menu's network loader is not open. | Open it (press Y) and use `route="3dslink"`. |
| `not_built` | That feature is not built yet (route `hbldr`). | Use the route or tool that exists. |
