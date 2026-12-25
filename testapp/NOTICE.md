# Notices (the test app)

The test app's own code is under this repository's license. It includes one third-party library.

- **quirc**: dlbeer/quirc, the QR-code recognition library, ISC License. Copyright (C) 2010-2012 Daniel Beer.
  Vendored in `third_party/quirc/`, unchanged, at commit `92ebeb5430247769c13c7836e6855fd75b75c850`: the files of the
  upstream `lib/` folder (`decode.c`, `identify.c`, `quirc.c`, `quirc.h`, `quirc_internal.h`, `version_db.c`) and the
  upstream `LICENSE` (the licence text, kept there). Compiled into the `MCPPROBE=1` build only, used through
  `source/kitqr.c`. https://github.com/dlbeer/quirc
