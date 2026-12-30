# Old 3DS notes

The server and the Rosalina-MCP add-on are made for the New 3DS and New 2DS XL first. On an Old 3DS:

- The add-on runs: button presses, screenshots, the live view and installing an app worked on one Old 3DS in December
  2026 ([STATUS](../../../STATUS.md)). The rest has not been tried there.
- The processor runs at 268 MHz, with no extra cache, no core 2 or core 3 (it has two cores, the New 3DS four), and about half the memory.
- Treat an Old 3DS run as best effort. A test that passes there helps; a test that fails there blocks nothing.

If your app should also run on an Old 3DS, build the `.3dsx` or `.cia` without the New-3DS-only settings (the 804 MHz
and the second core in `app.rsf`) and test it by hand on that console.
