# What this setup cannot test

- DS and DSi software. The server drives a New 3DS in its own mode; DS-mode and DSi-mode software are not on its path.
- GBA-mode homebrew (the console's GBA-mode software). Same reason.
- Game-card titles. The server always sends SD-installed titles (hand-setup.md); a title that runs from a card is out.
- StreetPass and SpotPass. Two consoles can be driven in one call (`n3ds_together`), but a link-play test between two real
  consoles has not been tried.
- Timing on an emulator. Counts, screens and logs work anywhere; a claim about the frame budget, the second core
  or the 804 MHz speed is finished only after a run on a real New 3DS ([quickstart-two-core.md](quickstart-two-core.md)).
- An Old 3DS as a gate ([old-3ds.md](old-3ds.md)).
