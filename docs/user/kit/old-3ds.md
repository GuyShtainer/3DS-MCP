# Old 3DS notes

The server and the Rosalina-MCP add-on target the New 3DS and New 2DS XL. On an Old 3DS:

- The add-on stays inert: no pairing, no kit, no help from the console side.
- The processor runs at 268 MHz, with no extra cache, no core 2 or core 3 (it has two cores, the New 3DS four), and about half the memory.
- Treat an Old 3DS run as best effort. A test that passes there helps; a test that fails there blocks nothing.

If your app should also run on an Old 3DS, build the `.3dsx` or `.cia` without the New-3DS-only settings (the 804 MHz
and the second core in `app.rsf`) and test it by hand on that console.
