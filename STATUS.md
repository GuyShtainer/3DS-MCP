# Status

Updated 2026-10-19.

| Area | State |
|---|---|
| Protocol research (InputRedirection, Luma GDB stub, NTR-HR, 3dslink, FBI, ftpd, MCP SDK, camera) | Done, from primary sources: [docs/research/](docs/research/) |
| Project plan | v3, after two reviews (green light): [docs/PLAN.md](docs/PLAN.md) |
| Phase 0 (hardware questions) | Plan v3 after two reviews; the Mac-side tools are built and merged; the two sittings with the console are next: [docs/phase0/PLAN.md](docs/phase0/PLAN.md) |
| Code | Built, tested only against fake console servers on the Mac (300 tests, including an end-to-end rehearsal of both sittings): the test app `0MCPTEST` (`testapp/`), the input guard and CLI (`threeds_mcp/`), the Phase 0 probe scripts and screenshot macro (`probe/`), the public check and CI (`tools/`) |
| Tested on a real console | Nothing yet. The one test console will be a single New 3DS |

What "done" will mean here: a feature counts as working only after it has run against a real New 3DS. Anything only
tested against the fake console servers on a computer is reported as built, not working.
