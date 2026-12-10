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
	if [ -n "$$(git status --porcelain --untracked-files=all -- .)" ]; then dirty=true; else dirty=false; fi && \
	sha=$$(shasum -a 256 $(TARGET).3dsx | cut -d' ' -f1) && \
	elf=$$(python3 -c 'import os,sys; print(os.path.relpath(sys.argv[1], sys.argv[2]))' $(TARGET).elf "$$root") && \
	elfsha=$$(shasum -a 256 $(TARGET).elf | cut -d' ' -f1) && \
	printf '{"commit": "%s", "dirty": %s, "build_id": "%s", "sha256": "%s", "elf": "%s", "elf_sha256": "%s"}\n' \
	  "$$commit" "$$dirty" "$(BUILD_ID)" "$$sha" "$$elf" "$$elfsha" > "$$root/build-record.json"
```

The record says `"dirty": true` when the tree has changed or untracked files; the server then refuses the build.
`elf` is the ELF's path from the repo root. A `.cia` project uses the same shape with the file its build makes.

Check it without building: `make -n build-record` prints the commands and runs none of them.

The build id is also what your app should show: write it into a global text called `g_build_id` (a 64-character
array) so the server can read it back and prove the console runs your build. Where the id comes from (a date plus the
short commit, for example) is your choice; use the same value in the record and in the app.

The record must name the commit that holds the code you built, and that commit must be on a branch. The server
checks with git (`git cat-file -e` and `git branch --contains`).
