# Helper v2 in your app

The debug helper is a small library (`debugprobe/`) that lets the server read counters and write input overrides
through files on the SD card. Vendor the `debugprobe/` folder into your project. Details: `debugprobe/INTEGRATION.md`
and `debugprobe/ABI.md`.

Makefile fragment:

```make
ifeq ($(MCPPROBE),1)
SOURCES += ../debugprobe/core ../debugprobe/ctr
CFLAGS  += -DTHREEDS_MCP_PROBE -include $(TOPDIR)/../debugprobe/include/mcpprobe.h
else
CFLAGS  += -D'MCPPROBE(...)=' -D'MCPPROBE_DECL(...)='
endif
```

Main loop:

```c
MCPPROBE(mcpprobe_init(&(mcpprobe_config){"HELPERV2", -2, 0});)  /* the first 8 characters of process_name */
MCPPROBE(mcpprobe_start();)
while (aptMainLoop()) {
    /* ... your frame ... */
    MCPPROBE(mcpprobe_frame_end();)
}
MCPPROBE(mcpprobe_exit();)
```

Input overrides need the library's wrapped functions: pass the 13 `-Wl,--wrap=` flags listed in
`debugprobe/INTEGRATION.md`. Set the build id the helper reports as `"<id>+probe"` in `mcpprobe_build_id`.

The manifest and recipe are next to this file: `../helper-v2/app.toml` and `recipes/counters.toml`.
