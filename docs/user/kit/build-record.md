# The build record

The server accepts a build only if a record of that build sits at the root of the project's `repo` folder (the
`repo` key of its manifest). The record is `build-record.json`:

```json
{"commit": "<40 hex>", "dirty": false, "build_id": "<id>", "sha256": "<file hash>", "elf": "<elf path>", "elf_sha256": "<elf hash>"}
```

Keep it out of git (add `build-record.json` to `.gitignore`). A tree with untracked files, or a build id you
overrode by hand, counts as dirty and the server refuses it with `c10_untracked`.

## The Makefile lines

Write the record as the last step of the target that builds your file. The test app's Makefile has a working
`build-record` target (`testapp/Makefile`, target `build-record`); copy its shape, with your own file names:

```make
build-record: $(TARGET).3dsx
	@root=$$(git rev-parse --show-toplevel) && commit=$$(git rev-parse HEAD) && \
	if [ -n "$$(git status --porcelain --untracked-files=all -- .)" ] || [ -n "$(BUILD_ID)" ]; then dirty=true; else dirty=false; fi && \
	id=$$(sed -n 's/.*g_build_id\[64\] = "\([^"]*\)".*/\1/p' build/build_id.c) && \
	sha=$$(shasum -a 256 $(TARGET).3dsx | cut -d' ' -f1) && \
	elf=$$(python3 -c 'import os,sys; print(os.path.relpath(sys.argv[1], sys.argv[2]))' $(TARGET).elf "$$root") && \
	elfsha=$$(shasum -a 256 $(TARGET).elf | cut -d' ' -f1) && \
	printf '{"commit": "%s", "dirty": %s, "build_id": "%s", "sha256": "%s", "elf": "%s", "elf_sha256": "%s"}\n' \
	  "$$commit" "$$dirty" "$$id" "$$sha" "$$elf" "$$elfsha" > "$$root/build-record.json"
```

The record says `"dirty": true` when the tree has changed or untracked files, or when you set `BUILD_ID` by hand on the
`make` line (the record then holds the id the compiler wrote into `build/build_id.c`, the one the ELF carries, not your
override); the server refuses a dirty build. `build/build_id.c` is the generated source that defines `g_build_id`:
change the path if your build writes it elsewhere.
`elf` is the ELF's path from the repo root. A `.cia` project uses the same shape with the SHA-256 of the `.cia`: write
the record after the `.cia` is packed. There is one record: the last file recorded is the one the server accepts.
This repo's test app does it with the pack-testapp-cia script in the tools folder.

Check it without building: `make -n build-record` prints the commands and runs none of them.

If you set `BUILD_ID` by hand, it must be exactly 12 lower-case hex digits: the test app's Makefile stops with
"BUILD_ID must be exactly 12 lower-case hex digits" otherwise (`testapp/Makefile`, near the `BUILD_ID` override). Your own
Makefile needs that check only if you copy the override.

The build id is also what your app should show: write it into a global text called `g_build_id` (a 64-character
array) so the server can read it back and prove the console runs your build. Where the id comes from (a date plus the
short commit, for example) is your choice; use the same value in the record and in the app.

The record must name the commit that holds the code you built, and that commit must be on a branch. The server
checks with git (`git cat-file -e` and `git branch --contains`).
