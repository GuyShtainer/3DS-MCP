# Quick start: a sysmodule, by hand

A sysmodule is a background module Luma loads at boot. The server never installs one over the link: a wrong module
can stop the console from starting, so putting the file in place is always your own step.

1. Build your module and test it as a normal app first, if it can run as one.
2. On the console, hold SELECT at power-on, tick "Enable loading external FIRMs and modules" and press START. (Luma's own
   documentation wins if its wording differs.)
3. Put the module in `/luma/sysmodules/` on the SD card with a card reader.
4. Restart. The server can then see the module in the process list (`n3ds_processes`) and read the logs it writes,
   if you write a normal manifest for it with `logs` paths.

If the console will not start: hold SELECT at power-on and untick external modules; or take the card out and delete
the module's file with a card reader.

Needs the console and the card reader: all of it.
