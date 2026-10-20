# Status

Updated 2026-10-20.

**Built, not proven on hardware.** Everything below was tested only against fake console servers on a computer.

| Area | State |
|---|---|
| Protocol research (InputRedirection, Luma GDB stub, NTR-HR, 3dslink, FBI, ftpd, MCP SDK, camera) | Done, from primary sources: [docs/research/](docs/research/) |
| Project plan | v3, after two reviews: [docs/PLAN.md](docs/PLAN.md) |
| Phase 0 (hardware questions) | Plan v3 after two reviews; the computer-side tools are built; **the two sittings with the console have not happened**, so there is no `RESULTS.md` and no measured calibration: [docs/phase0/PLAN.md](docs/phase0/PLAN.md) |
| Phase 1 (the MCP server) | Plan v3 after two reviews, plus the v3.1 errata at its end: [docs/phase1/PLAN.md](docs/phase1/PLAN.md). **Built and wired:** the gate, the sub-agent fence, the guard with explicit binding and leases, input tools, the fenced GDB client, files over Luma's vFile and ftpd, screenshots through the Rosalina menu, context, manifests and the ELF reader, the run folder with an HMAC-chained transcript, calibration acceptance and `calibrate` (writes the calibration from the Phase 0 results block). One opus review of the integrated server ([SERVER-REVIEW.md](docs/phase1/reviews/SERVER-REVIEW.md), SR-1..SR-7, all fixed). Tested end to end over the MCP SDK's stdio client against loopback fakes (`tests/test_e2e_*.py`); 1655 tests in all. What each fake assumes: [docs/phase1/FAKES.md](docs/phase1/FAKES.md). Wiring choices: [docs/phase1/WIRING-NOTES.md](docs/phase1/WIRING-NOTES.md) |
| Tested on a real console | Nothing yet. The one test console will be a single New 3DS |

Open before the Phase 1 hardware exit (PLAN §7):

- Phase 0's sittings and `RESULTS.md`, which give the calibration file and turn flags on. Until then the server has
  no calibration (inert) or the defaults, under which every memory read is refused.
- The fence acceptance test (`tools/fence_acceptance.md`): does Claude Code pass the tool-use id to the server?
- Hardware-only questions: Luma's reply to `k`; osdata while attached; whether Luma resumes a halted app when the
  client disconnects; `vRun` with another app in front; `m` on a running app; the readable address range; the real
  `ftplib` listing against ftpd.
- Whether batched stats (`exists_many`, 16 per batch) keep a wide screenshot-name search inside its 15 s deadline
  before the clock is calibrated: built on the fakes, unmeasured.

What "done" means here: a feature counts as working only after it has run against a real New 3DS. Anything only
tested against the fake console servers on a computer is reported as built, not working.
