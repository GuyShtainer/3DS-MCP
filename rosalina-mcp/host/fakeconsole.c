/* SPDX-License-Identifier: GPL-3.0-or-later
 * The fake console (PLAN 9.5): the real src/core session and command code over real loopback sockets, with synthetic
 * framebuffers from plat_posix.c. Host tool: nothing in it runs on a 3DS.
 *
 *   fakeconsole --port N [options]       N = 0 picks a free port; the first output line is "port <N>"
 *     --key-hex <64 hex>   the 32-byte key K (without it the fake answers AUTH with NOT_PAIRED)
 *     --once               serve one connection, then exit (the same as --max-conns 1)
 *     --max-conns <n>      exit after n connections were accepted and have all ended
 *     --idle-s <n>         exit when no connection arrives for n seconds (default 30)
 *     --fmt <0..4>         pixel format of every screen (default 2, RGB565)
 *     --stride <bytes>     stride of every screen (default 240 x bytes per pixel)
 *     --top-wide | --top-3d   the top screen in the 800-line wide mode, or in 3D mode (right eye on its own buffer)
 *     --menu               the Rosalina menu is open (no arena: strip route)
 *     --free <bytes>       free SYSTEM memory; --floor <bytes> the floor in force (defaults 8 MiB and 1 MiB)
 *     --top-addr <hex>     physical address of the top buffer (to try a bad framebuffer address)
 * An emulated console (EMU-PLAN, item 362; POSIX only, not with --top-wide):
 *     --screen-file <path>   the pictures and the running title come from this shared file (screenfile.h), not from the synthetic
 *                            screens; --fmt and --stride still say how they are stored, the --stream bar stays off. While its
 *                            heartbeat has not moved for 1 s, or never did, every connection is closed, also a new one, unless the
 *                            state says "frozen". The file may appear after the start; it is then mapped once, so its writer must
 *                            not replace it
 *     --screen-pause-ms <n>  a test hook of the above: each conversion stops for n ms in the middle of the top screen, after
 *                            printing "screen pause <sequence>"
 * Fault switches (PLAN 9.5; all off by default, none changes the bytes of HELLO, AUTH, PING, STATUS or SHOT):
 *     --arm                  plat_arm / plat_disarm exist (ARM and DISARM are then answered, not UNSUPPORTED); capability bit 3 is set;
 *                            STATUS bytes 110 and 111 come from a model: ARM turns a service that is off to 2 (by the link), DISARM a 2 to 0
 *     --arm-state <n>        the state byte of the debugger service in the ARM / DISARM answer (needs --arm), forced as before the model
 *                            existed (input is then always 0): 0, 1 = started by the link, 2 = already running (started by hand).
 *                            Without it the answers follow the model
 *     --arm-hand <bits>      (needs --arm) the services in these bits (1 input, 2 debugger) are on by hand at start: STATUS byte 110 / 111
 *                            reads 1, ARM answers "already on" (2) and DISARM "not ours" (2), and neither moves it
 *     --arm-byte-input <v>   (needs --arm) STATUS byte 110 always reads v, 0 to 255 (0xFF and out-of-range values included), whatever
 *     --arm-byte-debugger <v>  the model says; the same for byte 111. The model itself (ARM sets a service to 2, DISARM a 2 to 0) still runs
 *     --status-len <n>       the STATUS reply is cut to n bytes (n from 72 to 119); byte 110 is "not carried" at n 110, byte 111 at n 111
 *                            (the tag covers the cut frame: it is a short STATUS, not a damaged one)
 *     --radio                RADIO_OFF exists (capability bit 14, STATUS bytes 130 to 135); the network is given back (no listener, no
 *                            connection) from the off call until the end of the off. The switches below need --radio (WO-1, S6):
 *     --radio-hand-on-after <s>  the user turns wireless on by hand s seconds (fake clock) after the off call (end reason 2)
 *     --radio-land <now|late|never>  when the off call shows in the byte: at the call (the default), 2 s after it, or never
 *     --radio-net-held       minisoc is still held after the park (post check 3c: done IO 0x1D04, byte 130 = 7)
 *     --radio-park-timeout   the network does not park in 3 s (done IO 0x1D06, byte 130 = 8)
 *     --radio-note-fail      the radio note cannot be written (ERR IO, byte 130 = 9)
 *     --radio-by-hand <input|debugger>  that service is on by hand (RADIO_OFF answers BUSY 0x1D03; needs --arm)
 *     --radio-forced         a forced wireless connection is set (BUSY 0x1D05)
 *     --radio-reboot-after <s>  the console reboots s seconds after the off call (boot count + 1; bytes 130 = 5, 131 = 0)
 *     --radio-on-fail <n>    the first n on calls leave the byte off (ON_RETRY); -1 = every one
 *     --running-title <hex>  an application with this title id runs (REBOOT then needs force)
 *     --fake-clock <k>       time is a counter that runs k times faster than real time (every 50 ms loop = 50 k ms)
 *     --hash-s <n>           every SELFTEST fake job lasts n seconds of that clock (a 5-minute hash is --hash-s 300)
 *     --stall-s <n>          the worker waits n seconds before it takes a queued command (an SD call that stalls)
 *     --drop-after-frame <n> close the connection once the console has sent n frames on it
 *     --drop-update-end      once, the reply to the staged update's END frame (FS_WRITE_END of a SELF_UPDATE) is lost: the file is staged and
 *                            offered, the connection is closed before the OK goes out (H2-GAPS 4.2 item 3). The console stays up and its
 *                            journal says done ok, so the Mac settles it OK by proof
 *     --drop-update-end-gone the same, and the console then stops answering at all (the fake exits): the proof cannot be asked, UNKNOWN
 *     --cut-after <n>        a power cut: file call number n+1 after the start, and every later one, fail (the card is an in-memory one)
 *     --fail-journal         every journal `begin` fails (the card refuses the write): ERR JOURNAL
 *     --stream               the live screen (capability bit 10): STREAM_START/SET/STOP work; a bar moves on the top screen
 *     --stream-still <n>     the picture stops moving after n changes (then 'same' records), --stream-stall-after <n>: the
 *                            stream peer stops reading after n frames (only on the stream connection), --stream-stall-for <ms>: the
 *                            stall ends after that long, --stream-load <ms>: added to every encode time
 *     --jpeg                 the JPEG SHOT (capability bit 9) without the stream (--stream has both)
 *     --lossless             the lossless SHOT (format 2, capability bit 13); a build with MCP_LOSSLESS (the Makefile has it)
 *     --jpeg-cap <bytes>     the JPEG output holds at most this many bytes (a smaller cap makes a high quality answer TOO_BIG)
 *     --jpeg-lowmem          the 64 KB output arena is always refused: every JPEG SHOT answers LOW_MEMORY
 *     --jpeg-busy <n>        every JPEG SHOT answers BUSY with detail n (1: a stream holds the encoder, 2: another JPEG SHOT is pending)
 *     --arena-refuse <n>     the first n snapshot-arena takes of each SHOT are refused (1: the eyes as a pair, 3: strip)
 *     --no-write             allow_write is off (M6a: every writing file command is ERR PERM_OFF)
 *     --fs-arena <bytes>     the file commands' block arena (default 512 KiB, at most 1 MiB; a write moves whole halves of it)
 *     --reboot-fails         plat_reboot returns an error. (A reboot that works restarts the fake's boot count + 1.)
 *     (REBOOT flags 2, power off, has no option: the fake closes every connection and ends with exit code 0.)
 *     --fs-fail-write-at <n> the SD write to a *.mcp-part file that crosses part-file byte n (counted over part-file writes only) fails with IO
 *     --fs-drop-at <n>       once, close the uploading connection after at least n DATA bytes went into cmd_fs_data (checked between
 *                            pumps, so a chunk may carry it a little past n); the part file and the resume slot stay
 * Titles (M7-2 step 0; a build with MCP_TITLES; PLAN 7, PROTOCOL 6.3; all off by default, so every other test's bytes stay the same):
 *     --titles               cmd_title_init: HELLO_R sets capability bits 6, 7 and 8; TITLE_LIST, INSTALL_BEGIN, INSTALL_END,
 *                            TITLE_DELETE are served over the fake AM (plat_am.c, in memory). The boot clean-up (cmd_title_boot) runs at
 *                            every start and after REBOOT. allow_install is on, the delete setting is "off" until --delete-setting
 * Launcher (LF-1; a build with MCP_LAUNCH; PROTOCOL 4, LAUNCH-FIX-PLAN 4; all off by default):
 *     --app                  cmd_app_init: HELLO_R sets capability bit 15; APP_LAUNCH is served over the fake launcher; APP_CLOSE is refused (POLICY 0x4504, LF-CLOSE) unless the fake is built with -DMCP_APP_CLOSE (then it is served over the fake launcher, below)
 *     --launch-setting <0|1|2>  the ini's allow_launch: 0 off, 1 own, 2 any (the default is 0 here, as --delete-setting)
 *     --app-ns-err <hex>     the NS launch call fails with this result code (ERR NS, detail = the code)
 *     --app-no-launch        no launch is ever seen: the wait times out (ERR NO_CATCH, detail 1)
 *     --app-other-title <hex>  another title launches instead of the asked-for one (caught: released uncaught, NO_CATCH 3)
 *     --app-no-debugger      the debugger is off (a catch is refused, NO_CATCH 4)
 *     (only a build with -DMCP_APP_CLOSE, never a release:)
 *     --app-home-route       a HOME press is played before every APP_CLOSE (HOME in front): the APT order is accepted. Without it the app is
 *                            in front and APP_CLOSE is refused (ERR NS, detail 0xC8A0CFF0, an APT-module result; nothing is touched)
 *     --app-close-stuck      APP_CLOSE: the title is not gone at the end of the poll (ERR IO 0x4503)
 *     --delete-setting <0|1|2>  the ini's delete setting: 0 never (also refuses a replace), 1 own, 2 any (STATUS byte 109)
 *     --no-install           allow_install off (STATUS byte 108 bit 1): the install and delete commands answer ERR PERM_OFF
 *     --title <HEX:VER:SIZE[:o][:p]>  seed one SD title (made-up id; version and size decimal); ":o" the link installed it (it is
 *                            in /luma/mcp/owned.txt with this version and size), ":p" it is on the ini's protect list. Repeatable
 *     --protect <HEX>        a title id on the ini's protect list (the built-in FBI entry is always there). Repeatable, 16 at most
 *     --title-fill <n>       n more filler SD titles (ids 0x00040000_00F00000 + i, 1 KiB each, not owned): with --am-scan-cap 512 and
 *                            513 titles in all, the console's 512-title scan (N-A, N-G)
 *     --am-scan-cap <n>      the glue's AM_SCAN_MAX: TITLE_LIST leaves out titles past n with more = 0; an install or delete over a card
 *                            holding more than n titles answers AM_BUSY (title info is unknown, so refused)
 *     --am-open-busy         plat_am_open fails (AM_BUSY, detail = the result code)
 *     --am-db-missing | --am-db-invalid   no title database (NO_TITLE_DB) | the database check answers InvalidState (AM_BUSY, am_refused)
 *     --am-start-invalid     plat_am_start answers InvalidState (another application holds AM)
 *     --am-delete-invalid | --am-delete-title-fails | --am-delete-ticket-fails   the old copy's delete answers InvalidState | fails | the ticket delete fails
 *     --am-write-fail-at <n> an AM write that would pass n bytes fails; --am-finish-fails: the finish fails (ERR AM, the half install)
 *     --am-refuse-cancel     a cancel answers InvalidState (pending title and ticket stay); --am-no-keep-ticket: an accepted cancel
 *                            removes the ticket too (the old "no ticket left" case)
 *     --am-cut-after <n>     an AM power cut: after n mutating AM calls (start, write, finish, cancel, delete) every AM call fails until
 *                            REBOOT (the next boot runs the clean-up). Pair with --cut-after n (file calls) for the journal
 *     --drop-on-finish       the connection is cut when the install's finish ran and before the reply to INSTALL_END is delivered
 *                            (a lost reply; OP_QUERY on the next connection then settles it from the journal)
 * Update trial (AU2b; the second binary fakeconsole_au, built with MCP_AUTO_UPDATE and without MCP_LAUNCH; every option below is refused by
 * the other binary with a message and exit 2; the trial is the real src/core/trial.c over the in-memory card, exit 4 = no module on the card):
 *     --build N              the build number of the module on the card at start (default 1); the build that runs afterwards follows the hash
 *                            of rosalina.cxi on the card (the module at start, and each staged module once it was seen)
 *     --trial-health-fail    while the trial state is PENDING every SHOT is refused (BAD_FB, through a bad framebuffer address)
 *     --trial-silence        the first boot into a PENDING trial ends the program (exit 0): nothing answers again
 *     --drop-apply-reply <applied|lost>   once: the reply to 0x52 is lost. lost: the connections close before the worker takes the command
 *                            (it never runs); applied: after the worker ran it, before the OK went out
 *     --drop-commit-reply <applied|lost>  the same for 0x53
 *     --trial-stuck          at start a valid PENDING record names the module on the card as the new one, and no .bak or .new exists: STUCK 4
 *     --app-in-trial <hex>   the first time the state is PENDING, the running title becomes this id and stays: no reboot is taken while one runs
 * AM error at finish is --am-finish-fails; power cut before the journal's end line is --cut-after (file calls) or --am-cut-after. A rename onto an existing name always
 * refuses (plat_mem.c). Set MCP_SELFTEST to build the SELFTEST fake jobs the long-job switches use.
 * Up to four sockets at once, all through session_open / session_wipe like the console glue (N5): three authenticated
 * roles, a fourth connection answered BUSY, a pre-auth connection evicted to make room (S4), an older holder of a role
 * replaced by a newer AUTH (S5). Command state (the journal, the pending list, the boot count) is shared by every
 * connection, as on the console. --reboot-fails leaves the fake listening (S3). Not a model of the console's timing,
 * memory map, or errors.
 */
#ifndef _WIN32
#define _POSIX_C_SOURCE 200809L /* --screen-file: mmap, fstat, clock_gettime (as plat_posix.c) */
#endif
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "../src/core/cmd.h"
#include "../src/core/cmd_stream.h"
#include "../src/core/cmd_app.h"
#include "../src/core/cmd_fs.h"
#include "../src/core/journal.h"
#include "../src/core/lists.h"
#ifdef MCP_TITLES
#include "../src/core/cmd_title.h"
#include "plat_am.h"
#endif
#include "../src/core/pixfmt.h"
#include "plat_mem.h"
#include "plat_posix.h"
#include "screenfile.h"
#ifndef _WIN32
#include <fcntl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>
#endif
#ifdef MCP_AUTO_UPDATE
#include "../src/core/fsseq.h"
#include "../src/core/sha256.h"
#include "../src/core/trial.h"
#include "plat_trial.h"
#endif

#define OPT_SEEDS 64u

typedef struct {
    unsigned port;
    int have_key;
    uint8_t key[32];
    unsigned max_conns; /* 0 = no limit */
    unsigned idle_s;
    unsigned fmt;
    unsigned stride;
    int wide;
    int td;
    int menu;
    uint64_t free_bytes;
    uint32_t floor;
    int have_top_addr;
    uint32_t top_addr;
    const char *screen_file;  /* --screen-file, NULL = the synthetic screens */
    unsigned screen_pause_ms; /* --screen-pause-ms */
    int arm;
    int radio;              /* --radio (WO-1): RADIO_OFF exists, capability bit 14; the listener closes while the off is in force */
    int radio_hand_on_after; /* --radio-hand-on-after seconds, -1 = never */
    int radio_land;         /* --radio-land: 0 now (default), 1 late, 2 never */
    int radio_net_held;
    int radio_park_timeout;
    int radio_note_fail;
    unsigned radio_by_hand; /* bit 0 input, bit 1 debugger */
    int radio_forced;
    int radio_reboot_after; /* --radio-reboot-after seconds, -1 = never */
    long radio_on_fail;     /* --radio-on-fail: calls that fail, -1 = all */
    unsigned arm_state;
    int have_arm_state;     /* --arm-state was given (even 0): the ARM / DISARM answer is forced */
    unsigned arm_hand;      /* --arm-hand bits */
    int arm_byte[2];        /* --arm-byte-input / -debugger: -1 = follow the model */
    unsigned status_len;    /* --status-len: 0 = the whole reply */
    uint64_t running_title;
    unsigned fake_clock;
    unsigned hash_s;
    unsigned stall_s;
    unsigned drop_after;
    int drop_update_end;    /* --drop-update-end (1) / --drop-update-end-gone (2): lose the END reply of a staged update, once */
    long cut_after;
    int fail_journal;
    int reboot_fails;
    int stream;            /* M8b: the live screen exists (capability bit 10) */
    int jpeg;              /* M8b-2: the JPEG SHOT exists (capability bit 9); --stream implies it */
    unsigned jpeg_cap;     /* payload cap of the JPEG output (0 = the stream's 65,512) */
    int jpeg_lowmem;       /* the output arena is refused */
    int lossless;          /* S2-1: capability bit 13 */
    int jpeg_busy;         /* every JPEG SHOT answers BUSY with this detail (1 or 2; 0 = off) */
    int arena_refuse;      /* snapshot-arena takes refused at the start of every SHOT */
    long stream_still;     /* the picture stops moving after this many changes (-1 = never) */
    long stream_stall;     /* the stream peer stops reading after this many frames (-1 = never) */
    unsigned stream_stall_for; /* ms the stall lasts (0 = for good) */
    unsigned stream_load;  /* ms added to every measured encode time (an overloaded encoder) */
    size_t fs_arena;   /* M6a: the per-job arena's size (0 = 512 KiB); the fake's take hands out this much */
    int no_write;      /* M6a: allow_write off */
    long long fs_fail_write_at; /* M6a: the SD write that crosses this byte fails with IO (-1 = never) */
    long long fs_drop_at;       /* M6a: close the uploading connection after this many DATA bytes (-1 = never), once */
    /* M7-2 step 0: titles */
    int titles;
    int no_install;
    int delete_setting;
    /* LF-1: the launcher (a build with MCP_LAUNCH) */
    int app;
    int launch_setting;
    int app_no_debugger, app_no_launch, app_close_stuck, app_home_route;
    long long app_ns_err;
    uint64_t app_other_title;
    unsigned n_seed;
    uint64_t seed_id[OPT_SEEDS];
    unsigned seed_ver[OPT_SEEDS];
    uint64_t seed_size[OPT_SEEDS];
    int seed_owned[OPT_SEEDS];
    unsigned n_protect;
    uint64_t protect[16];
    unsigned fill;
    unsigned scan_cap;
    int am_open_busy, am_db_missing, am_db_invalid, am_start_invalid, am_delete_invalid, am_delete_title_fails,
        am_delete_ticket_fails, am_finish_fails, am_refuse_cancel, am_no_keep_ticket;
    long long am_write_fail_at;
    long am_cut_after;
    int drop_on_finish;
    /* AU2b: the update trial (only fakeconsole_au runs them; the other binary refuses the options) */
    long build;             /* --build, -1 = not given */
    int trial_health_fail, trial_silence, trial_stuck;
    int drop_apply, drop_commit; /* 0 off, 1 applied, 2 lost */
    int have_app_in_trial;
    uint64_t app_in_trial;
} Opts;

static CmdCtx g_cmd;
static CmdFs g_fs;
static Session g_sess[PX_CONNS];
static PxSock g_sock[PX_CONNS];
static int g_used[PX_CONNS];
static Journal g_journal;
static uint32_t g_boot = 7u;
static uint32_t g_stall_until;
static int g_stalling;
static int g_fs_dropped; /* --fs-drop-at fired */
static int g_upd_dropped; /* --drop-update-end fired */
#ifdef MCP_AUTO_UPDATE
/* AU2b: the update trial of the fake (fakeconsole_au). One Trial, like the glue's one static; g_fake_build is what HELLO and STATUS report. */
#define AU_BUILDS 4u
#define AU_BAD_FB_ADDR 0x17FFFFFFu /* outside the screens' memory: SHOT answers BAD_FB (the same address --top-addr tests) */
unsigned g_fake_build = 1u;
typedef struct {
    uint8_t sha[32];
    unsigned build;
} AuBuild;
static Trial g_trial;
static AuBuild g_au_tab[AU_BUILDS]; /* which build the module with this hash is */
static unsigned g_au_n;
static int g_au_first;              /* the first pass of this boot has not run */
static int g_au_app_set;            /* --app-in-trial fired */
static int g_au_apply_dropped, g_au_commit_dropped;
static uint32_t g_au_good_addr;
static int g_au_good_set;
#endif
#ifdef MCP_TITLES
static CmdTitle g_title; /* static: about 40 KB */
static unsigned long g_finishes_seen; /* --drop-on-finish */
#endif
static StreamCtx g_stream;
static uint32_t g_stall_at;
static int g_stall_done;
static unsigned long g_scene_seen; /* stream_scene's counters; fresh_cmd resets them with the rest of a boot */
static unsigned long g_scene_moves;
static uint8_t g_stream_buf[STREAM_OUT_BYTES];
static int g_stream_buf_used;
static int g_stream_refuse; /* --jpeg-lowmem */

static uint8_t *stream_take(size_t n)
{
    if (n > sizeof g_stream_buf || g_stream_buf_used || g_stream_refuse) {
        return NULL;
    }
    g_stream_buf_used = 1;
    return g_stream_buf;
}

static void stream_give(uint8_t *p)
{
    if (p == g_stream_buf) {
        g_stream_buf_used = 0;
    }
}

/* The synthetic stream (M8b): while a stream runs, every frame the console has sent moves a bar across the top screen, until
 * --stream-still changes have been made (then the picture is still and "same" records follow); after --stream-stall frames
 * the peer takes no more bytes (px.net_room_on with room 0). The Mac side sees real FRAMEs from the real encoder. */
static void stream_scene(const Opts *o)
{
    unsigned long sent = g_stream.n_real + g_stream.n_same;
    const PlatFbRegs *r = &px.regs[0];
    uint32_t addr = ((r->sel & 1u) != 0u) ? r->addr2 : r->addr1;
    if (!stream_running(&g_cmd)) {
        g_scene_seen = sent;
        return;
    }
    if (o->stream_stall >= 0 && sent >= (unsigned long)o->stream_stall && !px.net_room_on && g_cmd.stream->sess != NULL &&
        !g_stall_done) {
        px.net_room = 0;
        px.net_room_conn = g_cmd.stream->sess->conn; /* only the stream connection stalls; control and bulk keep answering */
        px.net_room_on = 1;
        g_stall_at = plat_now_ms();
    }
    if (px.net_room_on && o->stream_stall_for != 0u && (uint32_t)(plat_now_ms() - g_stall_at) >= o->stream_stall_for) {
        px.net_room_on = 0; /* the peer reads again */
        g_stall_done = 1;
    }
    if (sent != g_scene_seen) {
        g_scene_seen = sent;
        if (o->screen_file == NULL && (o->stream_still < 0 || (long)g_scene_moves < o->stream_still) && px.vram != NULL && addr >= SHOT_VRAM_PA &&
            (uint64_t)addr + (uint64_t)r->stride * 400u <= (uint64_t)SHOT_VRAM_PA + SHOT_VRAM_SIZE) {
            memset(px.vram + (addr - SHOT_VRAM_PA) + (size_t)(g_scene_moves % 400u) * r->stride, (int)(0x11u + g_scene_moves * 7u), r->stride);
            g_scene_moves++;
        }
    }
}

/* ---- --screen-file: the pictures and the title of an emulated console (screenfile.h) ----------------------------- */
#ifndef _WIN32
typedef struct {
    const uint8_t *map; /* SF_FILE_BYTES, read only; NULL until the file is there */
    int hb_read;        /* hb holds a value of the file */
    int moved;          /* the heartbeat changed at least once */
    uint32_t hb;
    uint64_t moved_ms;  /* this host's monotonic clock */
    uint32_t seq;       /* the sequence number of the picture now served; 0 = none yet */
    uint64_t title;
} ScreenFile;
static ScreenFile g_screen;

static uint64_t mono_ms(void)
{
    struct timespec t = { 0, 0 };
    (void)clock_gettime(CLOCK_MONOTONIC, &t); /* cannot fail for this clock */
    return (uint64_t)t.tv_sec * 1000u + (uint64_t)t.tv_nsec / 1000000u;
}

/* A 32-bit field that the writer changes while it is read; the file and this host are both little-endian. */
static uint32_t screen_u32(size_t off)
{
    assert(g_screen.map != NULL && off % 4u == 0u);
    return __atomic_load_n((const uint32_t *)(const void *)(g_screen.map + off), __ATOMIC_ACQUIRE);
}

static void screen_map(const char *path)
{
    struct stat st;
    void *m;
    int fd = open(path, O_RDONLY);
    if (fd < 0) {
        return; /* not there yet: the writer makes it */
    }
    if (fstat(fd, &st) == 0 && st.st_size >= (off_t)SF_FILE_BYTES) {
        m = mmap(NULL, SF_FILE_BYTES, PROT_READ, MAP_SHARED, fd, 0);
        if (m != MAP_FAILED) {
            g_screen.map = (const uint8_t *)m;
        }
    }
    (void)close(fd); /* the mapping stays */
}

/* One screen of an upright RGBA picture into the framebuffer the register set does not show, as the console stores it: a stored
 * line is a screen column, its first pixel is the bottom row. pause_ms > 0 sleeps half way (the --screen-pause-ms hook). */
static void screen_convert(unsigned screen, unsigned width, const uint8_t *src, unsigned pause_ms)
{
    const PlatFbRegs *r = &px.regs[screen];
    unsigned fmt = r->fmt & 7u;
    unsigned bpp = pixfmt_bpp(fmt);
    uint32_t addr = ((r->sel & 1u) != 0u) ? r->addr1 : r->addr2;
    unsigned x;
    unsigned y;
    assert(px.vram != NULL && src != NULL);
    if (bpp == 0u || r->stride < SF_H * bpp || addr < SHOT_VRAM_PA ||
        (uint64_t)addr + (uint64_t)r->stride * width > (uint64_t)SHOT_VRAM_PA + SHOT_VRAM_SIZE) {
        return; /* --top-addr or --stride point elsewhere: the core refuses that buffer itself */
    }
    for (x = 0; x < width; x++) {
        uint8_t *line = px.vram + (addr - SHOT_VRAM_PA) + (size_t)x * r->stride;
        if (pause_ms != 0u && x == width / 2u) {
            plat_sleep_ms(pause_ms);
        }
        for (y = 0; y < SF_H; y++) {
            const uint8_t *p = src + ((size_t)y * width + x) * SF_BPP;
            (void)pixfmt_from_rgba(fmt, p[0], p[1], p[2], p[3], line + (size_t)(SF_H - 1u - y) * bpp); /* fmt was checked by bpp */
        }
    }
}

/* Take a new picture when there is one: convert into the hidden buffers, look at the number again, and only then show them. A
 * number that moved meanwhile means the writer may have been inside the buffer just read: nothing is shown, the next turn tries. */
static void screen_picture(const Opts *o)
{
    uint32_t seq = screen_u32(SF_OFF_SEQ);
    const uint8_t *buf;
    unsigned s;
    if (seq == g_screen.seq) {
        return;
    }
    buf = g_screen.map + (((seq & 1u) != 0u) ? SF_OFF_BUF1 : SF_OFF_BUF0);
    if (o->screen_pause_ms != 0u) {
        printf("screen pause %u\n", (unsigned)seq);
        (void)fflush(stdout);
    }
    screen_convert(0u, SF_TOP_W, buf + SF_BUF_TOP, o->screen_pause_ms);
    screen_convert(1u, SF_BOTTOM_W, buf + SF_BUF_BOTTOM, 0u);
    screen_convert(2u, SF_TOP_W, buf + ((screen_u32(SF_OFF_RIGHT_EYE) == 1u) ? SF_BUF_RIGHT : SF_BUF_TOP), 0u);
    __atomic_thread_fence(__ATOMIC_ACQUIRE); /* the pixel reads above stay before the second look */
    if (screen_u32(SF_OFF_SEQ) != seq) {
        return;
    }
    for (s = 0; s < 3u; s++) {
        px.regs[s].sel ^= 1u;
    }
    g_screen.seq = seq;
}

/* One turn of the loop. 1: the writer is alive (or says "frozen") and its latest whole picture and title are in place;
 * 0: there is no console to serve. */
static int screen_poll(const Opts *o)
{
    uint64_t now = mono_ms();
    uint64_t title = 0;
    uint32_t hb;
    unsigned i;
    int frozen;
    if (g_screen.map == NULL) {
        screen_map(o->screen_file);
    }
    if (g_screen.map == NULL || memcmp(g_screen.map + SF_OFF_MAGIC, SF_MAGIC, 4u) != 0 || screen_u32(SF_OFF_VERSION) != SF_VERSION) {
        return 0;
    }
    hb = screen_u32(SF_OFF_HEARTBEAT);
    if (g_screen.hb_read && hb != g_screen.hb) { /* the first value read proves nothing: a dead writer leaves one behind */
        g_screen.moved = 1;
        g_screen.moved_ms = now;
    }
    g_screen.hb = hb;
    g_screen.hb_read = 1;
    frozen = screen_u32(SF_OFF_STATE) == SF_STATE_FROZEN;
    if (!frozen && (!g_screen.moved || now - g_screen.moved_ms > SF_HEARTBEAT_MS)) {
        return 0;
    }
    screen_picture(o);
    for (i = 0; i < 8u; i++) {
        title |= (uint64_t)g_screen.map[SF_OFF_TITLE + i] << (8u * i);
    }
    if (title != g_screen.title) {
        g_screen.title = title;
        px.running_title = title;
#ifdef MCP_LAUNCH
        (void)cmd_title_poll(&g_cmd, 1); /* STATUS shows it now, not at the next 5 s beat */
#endif
    }
    return 1;
}
#endif

static int hexval(char c)
{
    if (c >= '0' && c <= '9') {
        return c - '0';
    }
    if (c >= 'a' && c <= 'f') {
        return c - 'a' + 10;
    }
    if (c >= 'A' && c <= 'F') {
        return c - 'A' + 10;
    }
    return -1;
}

static int parse_key(const char *h, uint8_t key[32])
{
    unsigned i;
    if (strlen(h) != 64u) {
        return -1;
    }
    for (i = 0; i < 32u; i++) {
        int a = hexval(h[2u * i]);
        int b = hexval(h[2u * i + 1u]);
        if (a < 0 || b < 0) {
            return -1;
        }
        key[i] = (uint8_t)(a * 16 + b);
    }
    return 0;
}

static int parse_opts(int argc, char **argv, Opts *o)
{
    int i;
    memset(o, 0, sizeof *o);
    o->idle_s = 30u;
    o->fmt = PIX_RGB565;
    o->free_bytes = 8u * 1024u * 1024u;
    o->floor = 1024u * 1024u;
    o->cut_after = -1;
    o->arm_byte[0] = -1;
    o->arm_byte[1] = -1;
    o->stream_still = -1;
    o->stream_stall = -1;
    o->fs_fail_write_at = -1;
    o->fs_drop_at = -1;
    o->am_write_fail_at = -1;
    o->am_cut_after = -1;
    o->radio_hand_on_after = -1;
    o->radio_reboot_after = -1;
    o->build = -1;
    for (i = 1; i < argc; i++) {
        const char *a = argv[i];
        const char *v = (i + 1 < argc) ? argv[i + 1] : NULL;
        if (strcmp(a, "--once") == 0) {
            o->max_conns = 1u;
        } else if (strcmp(a, "--menu") == 0) {
            o->menu = 1;
        } else if (strcmp(a, "--top-wide") == 0) {
            o->wide = 1;
        } else if (strcmp(a, "--top-3d") == 0) {
            o->td = 1;
        } else if (strcmp(a, "--arm") == 0) {
            o->arm = 1;
        } else if (strcmp(a, "--radio") == 0) {
            o->radio = 1;
        } else if (strcmp(a, "--radio-net-held") == 0) {
            o->radio_net_held = 1;
        } else if (strcmp(a, "--radio-park-timeout") == 0) {
            o->radio_park_timeout = 1;
        } else if (strcmp(a, "--radio-note-fail") == 0) {
            o->radio_note_fail = 1;
        } else if (strcmp(a, "--radio-forced") == 0) {
            o->radio_forced = 1;
        } else if (strcmp(a, "--fail-journal") == 0) {
            o->fail_journal = 1;
        } else if (strcmp(a, "--reboot-fails") == 0) {
            o->reboot_fails = 1;
        } else if (strcmp(a, "--stream") == 0) {
            o->stream = 1;
        } else if (strcmp(a, "--jpeg") == 0) {
            o->jpeg = 1;
        } else if (strcmp(a, "--lossless") == 0) {
            o->lossless = 1;
        } else if (strcmp(a, "--jpeg-lowmem") == 0) {
            o->jpeg_lowmem = 1;
        } else if (strcmp(a, "--no-write") == 0) {
            o->no_write = 1;
        } else if (strcmp(a, "--titles") == 0) {
            o->titles = 1;
        } else if (strcmp(a, "--no-install") == 0) {
            o->no_install = 1;
        } else if (strcmp(a, "--am-open-busy") == 0) {
            o->am_open_busy = 1;
        } else if (strcmp(a, "--am-db-missing") == 0) {
            o->am_db_missing = 1;
        } else if (strcmp(a, "--am-db-invalid") == 0) {
            o->am_db_invalid = 1;
        } else if (strcmp(a, "--am-start-invalid") == 0) {
            o->am_start_invalid = 1;
        } else if (strcmp(a, "--am-delete-invalid") == 0) {
            o->am_delete_invalid = 1;
        } else if (strcmp(a, "--am-delete-title-fails") == 0) {
            o->am_delete_title_fails = 1;
        } else if (strcmp(a, "--am-delete-ticket-fails") == 0) {
            o->am_delete_ticket_fails = 1;
        } else if (strcmp(a, "--am-finish-fails") == 0) {
            o->am_finish_fails = 1;
        } else if (strcmp(a, "--am-refuse-cancel") == 0) {
            o->am_refuse_cancel = 1;
        } else if (strcmp(a, "--am-no-keep-ticket") == 0) {
            o->am_no_keep_ticket = 1;
        } else if (strcmp(a, "--drop-update-end") == 0) {
            o->drop_update_end = 1;
        } else if (strcmp(a, "--drop-update-end-gone") == 0) {
            o->drop_update_end = 2;
        } else if (strcmp(a, "--drop-on-finish") == 0) {
            o->drop_on_finish = 1;
        } else if (strcmp(a, "--trial-health-fail") == 0) {
            o->trial_health_fail = 1;
        } else if (strcmp(a, "--trial-silence") == 0) {
            o->trial_silence = 1;
        } else if (strcmp(a, "--trial-stuck") == 0) {
            o->trial_stuck = 1;
        } else if (v == NULL) {
            return -1;
        } else if (strcmp(a, "--screen-file") == 0) {
            o->screen_file = v;
            i++;
        } else if (strcmp(a, "--screen-pause-ms") == 0) {
            o->screen_pause_ms = (unsigned)strtoul(v, NULL, 10);
            i++;
        } else if (strcmp(a, "--build") == 0) {
            char *end;
            unsigned long n = strtoul(v, &end, 10);
            if (*v == '\0' || *end != '\0' || n < 1ul || n > 65535ul) {
                return -1; /* HELLO and STATUS carry the build in 16 bits */
            }
            o->build = (long)n;
            i++;
        } else if (strcmp(a, "--drop-apply-reply") == 0 || strcmp(a, "--drop-commit-reply") == 0) {
            int mode;
            if (strcmp(v, "applied") == 0) {
                mode = 1;
            } else if (strcmp(v, "lost") == 0) {
                mode = 2;
            } else {
                return -1;
            }
            if (a[7] == 'a') {
                o->drop_apply = mode;
            } else {
                o->drop_commit = mode;
            }
            i++;
        } else if (strcmp(a, "--app-in-trial") == 0) {
            char *end;
            o->app_in_trial = strtoull(v, &end, 16);
            if (*v == '\0' || *end != '\0' || o->app_in_trial == 0u) {
                return -1;
            }
            o->have_app_in_trial = 1;
            i++;
        } else if (strcmp(a, "--radio-hand-on-after") == 0 || strcmp(a, "--radio-reboot-after") == 0) {
            char *end;
            unsigned long n = strtoul(v, &end, 10);
            if (*v == '\0' || *end != '\0' || n > 100000ul) {
                return -1;
            }
            if (a[8] == 'h') {
                o->radio_hand_on_after = (int)n;
            } else {
                o->radio_reboot_after = (int)n;
            }
            i++;
        } else if (strcmp(a, "--radio-land") == 0) {
            if (strcmp(v, "now") == 0) {
                o->radio_land = 0;
            } else if (strcmp(v, "late") == 0) {
                o->radio_land = 1;
            } else if (strcmp(v, "never") == 0) {
                o->radio_land = 2;
            } else {
                return -1;
            }
            i++;
        } else if (strcmp(a, "--radio-by-hand") == 0) {
            if (strcmp(v, "input") == 0) {
                o->radio_by_hand |= 1u;
            } else if (strcmp(v, "debugger") == 0) {
                o->radio_by_hand |= 2u;
            } else {
                return -1;
            }
            i++;
        } else if (strcmp(a, "--radio-on-fail") == 0) {
            char *end;
            long n = strtol(v, &end, 10);
            if (*v == '\0' || *end != '\0' || n < -1 || n > 1000000L) {
                return -1;
            }
            o->radio_on_fail = n;
            i++;
        } else if (strcmp(a, "--arm-state") == 0) {
            char *end;
            unsigned long n = strtoul(v, &end, 10);
            if (*v == '\0' || *end != '\0' || n > 3ul) {
                return -1; /* a number 0 to 3 is required */
            }
            o->arm_state = (unsigned)n;
            o->have_arm_state = 1;
            i++;
        } else if (strcmp(a, "--arm-hand") == 0) {
            char *end;
            unsigned long n = strtoul(v, &end, 10);
            if (*v == '\0' || *end != '\0' || n > 3ul) {
                return -1;
            }
            o->arm_hand = (unsigned)n;
            i++;
        } else if (strcmp(a, "--arm-byte-input") == 0 || strcmp(a, "--arm-byte-debugger") == 0) {
            char *end;
            unsigned long n = strtoul(v, &end, 10);
            if (*v == '\0' || *end != '\0' || n > 255ul) {
                return -1; /* 0 to 255 */
            }
            o->arm_byte[(a[11] == 'i') ? 0 : 1] = (int)n; /* "--arm-byte-i..." or "--arm-byte-d..." */
            i++;
        } else if (strcmp(a, "--status-len") == 0) {
            char *end;
            unsigned long n = strtoul(v, &end, 10);
            if (*v == '\0' || *end != '\0' || n < 72ul || n > 119ul) {
                return -1; /* from 72 (the Mac reads len >= 72) to 119 (120 is the whole reply) */
            }
            o->status_len = (unsigned)n;
            i++;
        } else if (strcmp(a, "--app") == 0) {
            o->app = 1;
        } else if (strcmp(a, "--app-no-debugger") == 0) {
            o->app_no_debugger = 1;
        } else if (strcmp(a, "--app-no-launch") == 0) {
            o->app_no_launch = 1;
#ifdef MCP_APP_CLOSE
        } else if (strcmp(a, "--app-home-route") == 0) {
            o->app_home_route = 1;
        } else if (strcmp(a, "--app-close-stuck") == 0) {
            o->app_close_stuck = 1;
#endif
        } else if (strcmp(a, "--app-ns-err") == 0 && v != NULL) {
            o->app_ns_err = (long long)strtoull(v, NULL, 16);
            i++;
        } else if (strcmp(a, "--app-other-title") == 0 && v != NULL) {
            o->app_other_title = strtoull(v, NULL, 16);
            i++;
        } else if (strcmp(a, "--launch-setting") == 0 && v != NULL) {
            o->launch_setting = (int)strtol(v, NULL, 10);
            i++;
        } else if (strcmp(a, "--delete-setting") == 0) {
            o->delete_setting = (int)strtol(v, NULL, 10);
            i++;
        } else if (strcmp(a, "--title") == 0) {
            char *e1, *e2;
            if (o->n_seed >= OPT_SEEDS) {
                return -1;
            }
            o->seed_id[o->n_seed] = strtoull(v, &e1, 16);
            if (*e1 != ':') {
                return -1;
            }
            o->seed_ver[o->n_seed] = (unsigned)strtoul(e1 + 1, &e2, 10);
            if (*e2 != ':') {
                return -1;
            }
            o->seed_size[o->n_seed] = strtoull(e2 + 1, &e1, 10);
            o->seed_owned[o->n_seed] = 0;
            while (*e1 == ':') {
                if (e1[1] == 'o') {
                    o->seed_owned[o->n_seed] = 1;
                } else if (e1[1] == 'p' && o->n_protect < 16u) {
                    o->protect[o->n_protect++] = o->seed_id[o->n_seed];
                } else {
                    return -1;
                }
                e1 += 2;
            }
            o->n_seed++;
            i++;
        } else if (strcmp(a, "--protect") == 0) {
            if (o->n_protect >= 16u) {
                return -1;
            }
            o->protect[o->n_protect++] = strtoull(v, NULL, 16);
            i++;
        } else if (strcmp(a, "--title-fill") == 0) {
            o->fill = (unsigned)strtoul(v, NULL, 10);
            i++;
        } else if (strcmp(a, "--am-scan-cap") == 0) {
            o->scan_cap = (unsigned)strtoul(v, NULL, 10);
            i++;
        } else if (strcmp(a, "--am-write-fail-at") == 0) {
            o->am_write_fail_at = strtoll(v, NULL, 10);
            i++;
        } else if (strcmp(a, "--am-cut-after") == 0) {
            o->am_cut_after = strtol(v, NULL, 10);
            i++;
        } else if (strcmp(a, "--jpeg-cap") == 0) {
            o->jpeg_cap = (unsigned)strtoul(v, NULL, 10);
            i++;
        } else if (strcmp(a, "--jpeg-busy") == 0) {
            o->jpeg_busy = (int)strtol(v, NULL, 10);
            i++;
        } else if (strcmp(a, "--arena-refuse") == 0) {
            o->arena_refuse = (int)strtol(v, NULL, 10);
            i++;
        } else if (strcmp(a, "--stream-still") == 0) {
            o->stream_still = strtol(v, NULL, 10);
            i++;
        } else if (strcmp(a, "--stream-stall-for") == 0) {
            o->stream_stall_for = (unsigned)strtoul(v, NULL, 10);
            i++;
        } else if (strcmp(a, "--stream-stall-after") == 0) {
            o->stream_stall = strtol(v, NULL, 10);
            i++;
        } else if (strcmp(a, "--stream-load") == 0) {
            o->stream_load = (unsigned)strtoul(v, NULL, 10);
            i++;
        } else if (strcmp(a, "--fs-fail-write-at") == 0) {
            o->fs_fail_write_at = strtoll(v, NULL, 10);
            i++;
        } else if (strcmp(a, "--fs-drop-at") == 0) {
            o->fs_drop_at = strtoll(v, NULL, 10);
            i++;
        } else if (strcmp(a, "--fs-arena") == 0) {
            o->fs_arena = (size_t)strtoul(v, NULL, 10);
            i++;
        } else if (strcmp(a, "--max-conns") == 0) {
            o->max_conns = (unsigned)strtoul(v, NULL, 10);
            i++;
        } else if (strcmp(a, "--running-title") == 0) {
            o->running_title = strtoull(v, NULL, 16);
            i++;
        } else if (strcmp(a, "--fake-clock") == 0) {
            o->fake_clock = (unsigned)strtoul(v, NULL, 10);
            i++;
        } else if (strcmp(a, "--hash-s") == 0) {
            o->hash_s = (unsigned)strtoul(v, NULL, 10);
            i++;
        } else if (strcmp(a, "--stall-s") == 0) {
            o->stall_s = (unsigned)strtoul(v, NULL, 10);
            i++;
        } else if (strcmp(a, "--drop-after-frame") == 0) {
            o->drop_after = (unsigned)strtoul(v, NULL, 10);
            i++;
        } else if (strcmp(a, "--cut-after") == 0) {
            o->cut_after = strtol(v, NULL, 10);
            i++;
        } else if (strcmp(a, "--port") == 0) {
            o->port = (unsigned)strtoul(v, NULL, 10);
            i++;
        } else if (strcmp(a, "--key-hex") == 0) {
            if (parse_key(v, o->key) != 0) {
                return -1;
            }
            o->have_key = 1;
            i++;
        } else if (strcmp(a, "--idle-s") == 0) {
            o->idle_s = (unsigned)strtoul(v, NULL, 10);
            i++;
        } else if (strcmp(a, "--fmt") == 0) {
            o->fmt = (unsigned)strtoul(v, NULL, 10);
            i++;
        } else if (strcmp(a, "--stride") == 0) {
            o->stride = (unsigned)strtoul(v, NULL, 10);
            i++;
        } else if (strcmp(a, "--free") == 0) {
            o->free_bytes = strtoull(v, NULL, 10);
            i++;
        } else if (strcmp(a, "--floor") == 0) {
            o->floor = (uint32_t)strtoul(v, NULL, 10);
            i++;
        } else if (strcmp(a, "--top-addr") == 0) {
            o->top_addr = (uint32_t)strtoul(v, NULL, 16);
            o->have_top_addr = 1;
            i++;
        } else {
            return -1;
        }
    }
    if (o->arm == 0 && (o->arm_hand != 0u || o->arm_byte[0] >= 0 || o->arm_byte[1] >= 0)) {
        return -1; /* N8: --arm-hand and --arm-byte-* need --arm; without it the bytes read 0xFF and a test would pass for the wrong reason */
    }
    if (!o->radio && (o->radio_hand_on_after >= 0 || o->radio_land != 0 || o->radio_net_held || o->radio_park_timeout || o->radio_note_fail ||
                      o->radio_by_hand != 0u || o->radio_forced || o->radio_reboot_after >= 0 || o->radio_on_fail != 0)) {
        return -1; /* the --radio-* switches need --radio, or a test would pass for the wrong reason */
    }
    if (o->screen_file == NULL ? o->screen_pause_ms != 0u : o->wide) {
        return -1; /* the pause needs the file; the file's top screen is 400 lines, not 800 */
    }
#ifdef _WIN32
    if (o->screen_file != NULL) {
        fprintf(stderr, "fakeconsole: --screen-file needs a POSIX host\n");
        return -1;
    }
#endif
#ifndef MCP_AUTO_UPDATE
    if (o->build >= 0 || o->trial_health_fail || o->trial_silence || o->trial_stuck || o->drop_apply != 0 || o->drop_commit != 0 ||
        o->have_app_in_trial) {
        fprintf(stderr, "fakeconsole: the update trial options need the build with MCP_AUTO_UPDATE (fakeconsole_au)\n");
        return -1;
    }
#else
    if ((o->trial_health_fail || o->trial_silence || o->drop_apply != 0 || o->drop_commit != 0 || o->have_app_in_trial) && o->trial_stuck) {
        return -1; /* a stuck start has no trial to fail, drop or open an app in */
    }
#endif
    return (o->fmt < PIX_FORMATS) ? 0 : -1;
}

static void apply_opts(const Opts *o)
{
    unsigned s;
    unsigned stride = (o->stride != 0u) ? o->stride : 240u * pixfmt_bpp(o->fmt);
    px_fake_reset();
    px_random_seed((uint64_t)plat_now_ms() * 2654435761u + 12345u);
    px.have_key = o->have_key;
    memcpy(px.key, o->key, 32u);
    px.menu_open = o->menu;
    px.arm_enabled = o->arm;
    px.arm_result.state[1] = (uint8_t)o->arm_state; /* index 1: the debugger service (0 is input) */
    px.arm_model = o->arm;
    px.arm_force = o->have_arm_state;
    for (s = 0; s < 2u; s++) {
        px.arm_cur[s] = (uint8_t)(((o->arm_hand >> s) & 1u) != 0u ? 1u : 0u);
        px.arm_byte_set[s] = (o->arm_byte[s] >= 0);
        px.arm_byte_val[s] = (uint8_t)((o->arm_byte[s] >= 0) ? o->arm_byte[s] : 0);
    }
#ifdef MCP_RADIO
    if (o->radio) {
        px.radio.land_mode = (o->radio_land == 1) ? PX_LAND_MS : (o->radio_land == 2) ? PX_LAND_NEVER : PX_LAND_PASSES;
        px.radio.land_ms = 2000u;
        px.radio.assoc_ms = 3000u; /* R3: a real ASSOC, so S5 (the listener opens only at the end) has a window to show */
        px.radio.net_held = o->radio_net_held;
        px.radio.park_timeout = o->radio_park_timeout;
        px.radio.note_fail = o->radio_note_fail ? PLAT_E_IO : 0;
        px.radio.forced = o->radio_forced;
        px.radio.on_fail_calls = (o->radio_on_fail < 0) ? 0xFFFFFFFFu : (unsigned)o->radio_on_fail;
        for (s = 0; s < 2u; s++) {
            if (((o->radio_by_hand >> s) & 1u) != 0u) {
                px.radio.svc_on[s] = 1;
                px.arm_cur[s] = 1u; /* on by hand: the link did not start it */
            }
        }
    }
#endif
    px.running_title = o->running_title;
#ifdef MCP_LAUNCH
    px.app.dbg_off = o->app_no_debugger;
    px.app.no_launch = o->app_no_launch;
    px.app.close_stuck = o->app_close_stuck;
    px.app.home_route = o->app_home_route;
    px.app.ns_err = (int32_t)o->app_ns_err;
    px.app.other_title = o->app_other_title;
#endif
    px.reboot_fail = o->reboot_fails;
    if (o->fake_clock != 0u) {
        px.manual_time = 1;
    }
    px.free_bytes[PLAT_REGION_SYSTEM] = o->free_bytes;
    for (s = 0; s < 3u; s++) {
        px.regs[s].fmt = (px.regs[s].fmt & ~7u) | o->fmt;
        px.regs[s].stride = stride;
    }
    if (o->wide) {
        px.regs[0].fmt &= ~0x60u;
    }
    if (o->td) {
        px.regs[0].fmt = (px.regs[0].fmt & ~0x40u) | 0x20u;
        px.regs[2].fmt = px.regs[0].fmt;
    }
    if (o->have_top_addr) {
        px.regs[0].addr1 = o->top_addr;
    }
    for (s = 0; s < 3u && o->screen_file == NULL; s++) { /* with a screen file nothing synthetic is ever there to serve */
        (void)px_fake_paint(s); /* a buffer outside the VRAM image stays unpainted: the core must refuse it first */
    }
}

/* A fresh command layer for boot number boot: the journal is read back from the card, as the console does at start. */
static void fresh_cmd(const Opts *o, uint32_t boot)
{
    plat_mem_mkdirs(JOURNAL_DIR);
    plat_mem_mkdirs("/luma/mcp"); /* the real card has it (key.bin lives there); GRANT_ADD rewrites grants.txt in it */
    memset(&g_journal, 0, sizeof g_journal);
    (void)journal_load(&g_journal, boot);
    cmd_init(&g_cmd, boot, journal_current_line(&g_journal), o->floor, plat_now_ms());
    g_cmd.journal = &g_journal;
    g_cmd.auto_worker = 0; /* the fake runs the worker itself, between pumps */
    g_cmd.mem_hold_ms = 0u; /* its tests ask STATUS right after the start; test_session proves the hold */
    g_cmd.test_job_secs = o->hash_s;
#ifdef MCP_SELFTEST
    g_cmd.burst_take = px_burst_take;
    g_cmd.burst_give = px_burst_give;
    g_cmd.held_total = px_held_total;
#endif
    if (g_fs.arena_held) {
        plat_job_arena_give(g_fs.arena); /* a reboot ended the transfer: the console's memory is simply gone */
    }
    px.job_cap = o->fs_arena;
#ifdef MCP_TITLES
    am.job_cap = o->fs_arena;
#endif
    cmd_fs_attach(&g_cmd, &g_fs, o->no_write ? 0u : 1u); /* S2: as the console does at every link start: the per-job arena, grants.txt loaded */
#ifdef MCP_AUTO_UPDATE
    fsseq_set_trial(&g_trial); /* the early check ran before this (au_boot); no recovery call here: today's fake runs none */
    cmd_fs_set_trial(&g_cmd, &g_trial, 1);
#endif
    plat_mem_fail_write_at(o->fs_fail_write_at);
    g_stalling = 0;
    if (o->stream || o->jpeg) {
        g_stream_buf_used = 0;
        g_stream_refuse = o->jpeg_lowmem;
        g_scene_seen = 0;
        g_scene_moves = 0;
        g_stall_done = 0;
        stream_init(&g_stream, stream_take, stream_give, NULL);
        g_stream.inject_enc_ms = o->stream_load;
        if (o->jpeg_cap != 0u && o->jpeg_cap < g_stream.payload_cap) {
            g_stream.payload_cap = o->jpeg_cap;
        }
        if (o->jpeg_busy == 1) {
            g_stream.abort = 1u; /* the stream "has not let go yet": the JPEG SHOT answers BUSY 1 */
        } else if (o->jpeg_busy == 2) {
            g_cmd.sjpeg.abort = 1u; /* an abandoned JPEG SHOT "not yet freed": BUSY 2 */
        }
        g_cmd.stream = &g_stream;
        g_cmd.caps_extra |= (o->stream ? (1u << 10) : 0u) | (1u << 9);
    }
#ifdef MCP_LOSSLESS
    if (o->lossless) {
        g_cmd.caps_extra |= CMD_CAP_LOSSLESS;
    }
#endif
    if (o->arm) {
        g_cmd.caps_extra |= CMD_CAP_ARM; /* M5-1: ARM and DISARM exist (capability bit 3) */
    }
#ifdef MCP_RADIO
    if (o->radio) {
        cmd_radio_init(&g_cmd); /* capability bit 14, set when the fake radio is usable */
    }
#endif
    g_cmd.test_status_len = o->status_len;
#ifdef MCP_LAUNCH
    g_cmd.launch_setting = (uint8_t)o->launch_setting;
    if (o->app) {
        cmd_app_init(&g_cmd); /* capability bit 15, set when the fake launcher is usable */
    }
#endif
#ifdef MCP_TITLES
    if (o->titles) {
        memset(&g_title, 0, sizeof g_title); /* every start is a boot: the RAM-only am_refused flag is gone with it */
        cmd_title_init(&g_cmd, &g_title);
        cmd_title_set_protect(&g_cmd, o->protect, o->n_protect);
        g_cmd.perm_bits = (uint8_t)((o->no_write ? 0u : 1u) | (o->no_install ? 0u : 2u));
        g_cmd.delete_setting = (uint8_t)o->delete_setting;
        (void)cmd_title_boot(&g_cmd); /* closes what a cut left open, like the console at link start */
    }
#endif
}

#ifdef MCP_TITLES
/* The fake AM and the owned list as --title, --title-fill and the --am-* switches say. */
static void seed_titles(const Opts *o)
{
    static OwnedList owned;
    static char text[LISTS_OWNED_FILE_MAX];
    size_t n = 0;
    unsigned k;
    am_reset();
    am.scan_cap = o->scan_cap;
    am.open_busy = o->am_open_busy;
    am.db_missing = o->am_db_missing;
    am.db_invalid = o->am_db_invalid;
    am.start_invalid_state = o->am_start_invalid;
    am.delete_title_invalid = o->am_delete_invalid;
    am.delete_title_fails = o->am_delete_title_fails;
    am.delete_ticket_fails = o->am_delete_ticket_fails;
    am.finish_fails = o->am_finish_fails;
    am.refuse_cancel = o->am_refuse_cancel;
    am.keep_ticket = o->am_no_keep_ticket ? 0 : 1;
    am.write_fail_at = o->am_write_fail_at;
    am.cut_after = o->am_cut_after;
    memset(&owned, 0, sizeof owned);
    for (k = 0; k < o->n_seed; k++) {
        am_add_title(o->seed_id[k], (uint16_t)o->seed_ver[k], o->seed_size[k]);
        am_add_ticket(o->seed_id[k]);
        if (o->seed_owned[k] && owned.count < LISTS_MAX_OWNED) {
            owned.e[owned.count].id = o->seed_id[k];
            owned.e[owned.count].version = (uint16_t)o->seed_ver[k];
            owned.e[owned.count].size = o->seed_size[k];
            owned.count++;
        }
    }
    for (k = 0; k < o->fill; k++) {
        am_add_title(0x0004000000F00000ull + k, 1u, 1024u);
    }
    if (owned.count != 0u && owned_format(&owned, text, sizeof text, &n) == 0) {
        plat_mem_put(TITLE_OWNED_FILE, text, n);
    }
}
#endif

static int queued_command(void)
{
    unsigned i;
    for (i = 0; i < CMD_PEND_MAX; i++) {
        if (g_cmd.pend[i].state == PEND_QUEUED) {
            return 1;
        }
    }
    return 0;
}

/* The worker thread of the fake: --stall-s holds it before it takes a command; --fail-journal makes the begin line fail. */
static int work(const Opts *o)
{
    unsigned n;
    int did = 0;
    for (n = 0; n < 16u; n++) {
        if (o->stall_s != 0u && queued_command() && !g_cmd.job.active) {
            if (!g_stalling) {
                g_stalling = 1;
                g_stall_until = plat_now_ms() + o->stall_s * 1000u;
            }
            if ((int32_t)(plat_now_ms() - g_stall_until) < 0) {
                break;
            }
            g_stalling = 0;
        }
        if (o->fail_journal && queued_command() && !g_cmd.job.active) {
            plat_mem_fail_once(plat_mem_calls());
        }
#ifdef MCP_TITLES
        if (o->titles && g_cmd.title != NULL) {
            am.install_tid = g_cmd.title->x.tid; /* plat_am_start takes no title id: the fake AM learns it from the install under way */
        }
#endif
        if (cmd_worker_step(&g_cmd) == 0) {
            break;
        }
        did = 1;
    }
    if (cmd_sd_free_poll(&g_cmd) != 0) { /* link start, every 5 s with no job, after a command (STATUS byte 74) */
        did = 1;
    }
#ifdef MCP_LAUNCH
    if (cmd_title_poll(&g_cmd, 0) != 0) { /* LF-2B F1: STATUS byte 94, the same beat as the console's worker loop */
        did = 1;
    }
#endif
    return did;
}

static unsigned used_count(void)
{
    unsigned i;
    unsigned n = 0;
    for (i = 0; i < PX_CONNS; i++) {
        n += g_used[i] ? 1u : 0u;
    }
    return n;
}

static void close_conn(int i)
{
    session_wipe(&g_sess[i]);
    px_conn_set(i, PX_NOSOCK);
    px_close(g_sock[i]);
    g_sock[i] = PX_NOSOCK;
    g_used[i] = 0;
}

#ifdef MCP_AUTO_UPDATE
/* The table of which module is which build (the hash of rosalina.cxi decides what runs); the first build told for a hash stays. */
static void au_learn(const uint8_t sha[32], unsigned build)
{
    unsigned i;
    for (i = 0; i < g_au_n; i++) {
        if (memcmp(g_au_tab[i].sha, sha, 32u) == 0) {
            return; /* the first build told for a hash stays */
        }
    }
    i = (g_au_n < AU_BUILDS) ? g_au_n++ : AU_BUILDS - 1u;
    memcpy(g_au_tab[i].sha, sha, 32u);
    g_au_tab[i].build = build;
}

static int au_set_build(const uint8_t sha[32])
{
    unsigned i;
    for (i = 0; i < g_au_n; i++) {
        if (memcmp(g_au_tab[i].sha, sha, 32u) == 0) {
            g_fake_build = g_au_tab[i].build;
            return 1;
        }
    }
    g_fake_build = 0u;
    fprintf(stderr, "fakeconsole: the module on the card is not one the fake knows: build 0\n");
    return 0;
}

/* The card at start: the module's hash and build in the table; --trial-stuck: a valid PENDING record that names this module as the new one,
 * with no .bak and no .new, so the early check finds no good copy of the old build (STUCK 4). */
static void au_seed(const Opts *o)
{
    uint8_t sha[32];
    unsigned build = (o->build > 0) ? (unsigned)o->build : 1u;
    plat_mem_mkdirs("/3ds-mcp/link");
    if (TrialFs_Hash(TRIAL_PATH_CXI, sha) != TRIAL_FS_OK) {
        return; /* au_boot reports it */
    }
    au_learn(sha, build);
    if (o->trial_stuck) {
        TrialRecord r;
        uint8_t rec[TRIAL_REC_MAX];
        memset(&r, 0, sizeof r);
        r.state = TRIAL_PENDING;
        memcpy(r.new_sha, sha, 32u);
        memset(r.bak_sha, 0xBB, 32u);
        r.new_build = build;
        r.bak_build = (build > 1u) ? build - 1u : 0u;
        if (trial_rec_format(&r, rec, sizeof rec) == TRIAL_REC_MAX) {
            (void)TrialFs_Write(TRIAL_PATH_REC, rec, TRIAL_REC_MAX);
        }
    }
}

/* One boot of the console's early file (plan 4.6): hash rosalina.cxi, find its build, run the early check. A taken reset is another boot
 * (the card stays), at most four in a row. 0 = go on, -1 = no module on the card. */
static int au_boot(void)
{
    unsigned round;
    uint8_t sha[32];
    for (round = 0; round < 4u; round++) {
        trial_init(&g_trial);
        g_au_first = 1;
        if (TrialFs_Hash(TRIAL_PATH_CXI, sha) != TRIAL_FS_OK) {
            return -1;
        }
        (void)au_set_build(sha);
        if (trial_early_check(&g_trial, sha, 1, 0, 1, plat_now_ms()) != TRIAL_ACT_REBOOTED) {
            return 0;
        }
        g_boot++;
        plat_mem_power_back();
    }
    trial_init(&g_trial); /* four resets in a row: the last one is the boot we stay in, with whatever module it left */
    g_au_first = 1;
    if (TrialFs_Hash(TRIAL_PATH_CXI, sha) != TRIAL_FS_OK) {
        return -1;
    }
    (void)au_set_build(sha);
    return 0;
}

static void au_close_all(void)
{
    unsigned i;
    for (i = 0; i < PX_CONNS; i++) {
        if (g_used[i]) {
            close_conn((int)i);
        }
    }
}

static int au_pend(unsigned type, unsigned state, int unsent_ok)
{
    unsigned i;
    for (i = 0; i < CMD_PEND_MAX; i++) {
        const CmdPend *p = &g_cmd.pend[i];
        if (p->type == type && p->state == state && (!unsent_ok || (p->delivered == 0u && p->code == 0u))) {
            return 1;
        }
    }
    return 0;
}

/* Before the worker: the staged module's hash and build go into the table (an apply can run in this pass), and a 0x52 or 0x53 that has not
 * run yet may be lost: the connections close, cmd_session_gone removes the queued entry, it never runs. */
static void au_before_work(const Opts *o)
{
    if (g_fs.upd_ready) {
        au_learn(g_fs.upd_sha, g_fs.upd_build);
    }
    if (o->drop_apply == 2 && !g_au_apply_dropped && au_pend(CMD_T_UPDATE_APPLY, PEND_QUEUED, 0)) {
        g_au_apply_dropped = 1;
        au_close_all();
    }
    if (o->drop_commit == 2 && !g_au_commit_dropped && au_pend(CMD_T_UPDATE_COMMIT, PEND_QUEUED, 0)) {
        g_au_commit_dropped = 1;
        au_close_all();
    }
}

/* After the worker: an applied command whose OK has not gone out may be lost (the state stays: APPLIED, or the record gone); then the
 * trial's own timer, the work loop's tick on the console: READY once per boot, then the deadline decision. */
static void au_after_work(const Opts *o)
{
    uint32_t now = plat_now_ms();
    if (o->drop_apply == 1 && !g_au_apply_dropped && g_trial.state == TRIAL_APPLIED && au_pend(CMD_T_UPDATE_APPLY, PEND_REPLY, 1)) {
        g_au_apply_dropped = 1;
        au_close_all();
    }
    if (o->drop_commit == 1 && !g_au_commit_dropped && !g_trial.have_rec && au_pend(CMD_T_UPDATE_COMMIT, PEND_REPLY, 1)) {
        g_au_commit_dropped = 1;
        au_close_all();
    }
    if (g_au_first) {
        g_au_first = 0;
        trial_set_ready(&g_trial, now);
    }
    if (o->have_app_in_trial && !g_au_app_set && g_trial.state == TRIAL_PENDING) {
        g_au_app_set = 1;
        px.running_title = o->app_in_trial; /* someone opened an app during the trial: it stays */
    }
    if (o->trial_health_fail) { /* a health check that fails: while PENDING no screen can be read */
        if (!g_au_good_set) {
            g_au_good_addr = px.regs[0].addr1;
            g_au_good_set = 1;
        }
        px.regs[0].addr1 = (g_trial.state == TRIAL_PENDING) ? AU_BAD_FB_ADDR : g_au_good_addr;
    }
    if (trial_deadline_step(&g_trial, now) == TRIAL_ACT_REBOOT_ASK && px.running_title == 0u) {
        px.reboot_pending = 1; /* with an app running the ask is refused; the next one comes 30 s later */
    }
}
#endif

/* A new socket: the glue's admit step. S4: when the slots are full and one session has not finished AUTH, close it and ask
 * again; all three authenticated: session_open sent BUSY and the socket is closed. Returns 1 when admitted. */
static int admit(PxSock c)
{
    int i;
    int rc;
    for (i = 0; i < PX_CONNS && g_used[i]; i++) {
    }
    if (i >= PX_CONNS) {
        px_close(c); /* cannot happen: the core admits three of the four ids */
        return 0;
    }
    px_conn_set(i, c);
    rc = session_open(&g_sess[i], i, &g_cmd);
    if (rc == 2) {
        Session *v = session_oldest_preauth(&g_cmd);
        if (v != NULL) {
            close_conn((int)(v - g_sess));
        }
        rc = session_open(&g_sess[i], i, &g_cmd);
    }
    if (rc != 0) {
        px_conn_set(i, PX_NOSOCK);
        px_close(c);
        return 0;
    }
    g_sock[i] = c;
    g_used[i] = 1;
    return 1;
}

static int job_arenas_live(void)
{
#ifdef MCP_TITLES
    return am.arena_live;
#else
    return px.job_live;
#endif
}

/* The loop of the glue's mcp_net and the fake's worker: accept, pump every session, run the worker, deliver. */
#ifdef MCP_RADIO
/* WO-1: while the off is in force the console has no network: close the listener and every connection, refuse connects, and
 * listen again on the same port when the wireless is back (the phases after OFF). Returns the listener (PX_NOSOCK while off). */
static PxSock radio_listener(PxSock l, unsigned port, const Opts *o)
{
    int held = o->radio && px.radio.ncr_set != 0u; /* the network is given back from the post until the end (S5): NCR_RADIO, not the phase */
    unsigned i;
    unsigned p = port;
    if (held) {
        for (i = 0; i < PX_CONNS; i++) {
            if (g_used[i]) {
                close_conn((int)i);
            }
        }
        if (l != PX_NOSOCK) {
            px_close(l);
        }
        return PX_NOSOCK;
    }
    if (l == PX_NOSOCK) {
        return px_listen(port, &p);
    }
    return l;
}

/* The scripted events of one off: a hand-on and a reboot, s seconds (fake clock) after the off call (S6). */
static void radio_events(const Opts *o)
{
    static unsigned long seen_calls;
    static uint32_t seen_call_ms;
    static int hand_done;
    static int reboot_done;
    uint32_t el;
    if (!o->radio) {
        return;
    }
    if (px.radio.off_calls != seen_calls || px.radio.call_ms != seen_call_ms) { /* R6: a reboot makes the count start over, so the call time tells a new off */
        seen_calls = px.radio.off_calls;
        seen_call_ms = px.radio.call_ms;
        hand_done = 0;
        reboot_done = 0;
    }
    if (px.radio.phase != RADIO_PH_OFF_PENDING && px.radio.phase != RADIO_PH_OFF) {
        return;
    }
    el = plat_now_ms() - px.radio.call_ms;
    if (o->radio_hand_on_after >= 0 && !hand_done && el >= (uint32_t)o->radio_hand_on_after * 1000u) {
        hand_done = 1;
        px_radio_hand_on();
    }
    if (o->radio_reboot_after >= 0 && !reboot_done && el >= (uint32_t)o->radio_reboot_after * 1000u) {
        reboot_done = 1;
        px.reboot_pending = 1;
    }
}
#endif

static int radio_busy(const Opts *o)
{
#ifdef MCP_RADIO
    return o->radio && px.radio.phase != RADIO_PH_IDLE;
#else
    (void)o;
    return 0;
#endif
}

static int serve_all(PxSock *lp, const Opts *o, unsigned port)
{
    (void)port;
    unsigned accepted = 0;
    uint64_t idle_ms = 0; /* real time without a connection: counted in loop waits, not by the (possibly fake) clock */
    for (;;) {
        unsigned wait_ms = (used_count() == 0u) ? 50u : 5u;
        PxSock c = PX_NOSOCK;
#ifdef MCP_RADIO
        radio_events(o);
        if (o->radio) {
            plat_radio_tick(); /* the plat's own tick, once per pass, whatever the service does (S1) */
        }
        *lp = radio_listener(*lp, port, o);
#endif
        if (*lp != PX_NOSOCK) {
            c = px_accept(*lp, wait_ms);
        } else {
            plat_sleep_ms(wait_ms); /* no listener: a connect is refused by the OS */
        }
        unsigned i;
        int rebooted = 0;
        if (o->fake_clock != 0u) {
            px.now_ms += wait_ms * o->fake_clock;
        }
#ifndef _WIN32
        if (o->screen_file != NULL && !screen_poll(o)) { /* a silent bridge is a lost console, not a frozen picture */
            for (i = 0; i < PX_CONNS; i++) {
                if (g_used[i]) {
                    close_conn((int)i);
                }
            }
            if (c != PX_NOSOCK) {
                px_close(c);
                c = PX_NOSOCK;
            }
        }
#endif
        if (c != PX_NOSOCK) {
            accepted += admit(c) ? 1u : 0u;
            idle_ms = 0;
        }
        if (o->arena_refuse > 0 && g_cmd.sjpeg.state == SJ_IDLE) {
            px.arena_fail = o->arena_refuse; /* every SHOT starts with this many refusals (the route under test) */
        }
        for (i = 0; i < PX_CONNS; i++) {
            if (g_used[i] && session_pump(&g_sess[i]) != 0) {
                close_conn((int)i);
            }
        }
#ifdef MCP_AUTO_UPDATE
        au_before_work(o);
#endif
        int worked = work(o);
#ifdef MCP_AUTO_UPDATE
        au_after_work(o);
#endif
#ifdef MCP_TITLES
        if (o->drop_on_finish && am.finishes != g_finishes_seen) {
            g_finishes_seen = am.finishes;
            for (i = 0; i < PX_CONNS; i++) { /* AM finished, the reply to INSTALL_END is not delivered: the Mac sees a dead link */
                if (g_used[i]) {
                    close_conn((int)i);
                }
            }
        }
#endif
        if (o->drop_update_end && !g_upd_dropped) {
            uint32_t upd_build = 0;
            uint8_t upd_sha4[4];
            if (cmd_update_info(&g_cmd, &upd_build, upd_sha4)) { /* the END ran and the file is offered: its OK has not gone out yet */
                g_upd_dropped = 1;
                for (i = 0; i < PX_CONNS; i++) {
                    if (g_used[i]) {
                        close_conn((int)i);
                    }
                }
                if (o->drop_update_end == 2) {
                    return 0; /* the console is gone: nothing answers a reconnect or an OP_QUERY */
                }
            }
        }
        if (worked) {
            for (i = 0; i < PX_CONNS; i++) {
                if (g_used[i] && session_pump(&g_sess[i]) != 0) {
                    close_conn((int)i);
                }
            }
        }
        if (o->fs_drop_at >= 0 && !g_fs_dropped && g_fs.x.state == XS_OPEN && g_fs.x.kind == XK_WRITE && g_fs.x.recv >= (uint64_t)o->fs_drop_at) {
            for (i = 0; i < PX_CONNS; i++) { /* the uploader's connection is cut, once */
                if (g_used[i] && g_sess[i].serial == g_fs.x.owner) {
                    g_fs_dropped = 1;
                    close_conn((int)i);
                    break;
                }
            }
        }
        if (o->stream || o->jpeg) { /* mcp_enc and mcp_net's pump for the JPEG SHOT, in this one thread */
            if (shot_jpeg_want(&g_cmd)) {
                (void)shot_jpeg_encode(&g_cmd);
            }
            for (i = 0; i < PX_CONNS; i++) {
                if (g_used[i] && shot_jpeg_pump(&g_cmd, &g_sess[i]) != 0) {
                    close_conn((int)i);
                }
            }
            (void)shot_jpeg_pump(&g_cmd, NULL);
        }
        if (o->stream) {
            stream_scene(o);
            Session *ss = g_cmd.stream->sess;
            if (ss == NULL) {
                ss = (g_cmd.stream->tx_sess != NULL) ? g_cmd.stream->tx_sess : g_cmd.stream->note_sess;
            }
            if (stream_step(&g_cmd) != 0 && ss != NULL) {
                close_conn((int)(ss - g_sess)); /* a frame the peer took only in part, or a peer that stopped reading */
            }
        }
        for (i = 0; i < PX_CONNS; i++) {
            if (g_used[i] && o->drop_after != 0u && g_sess[i].tx.next >= o->drop_after) {
                close_conn((int)i); /* a cut connection */
            }
        }
        if (px.reboot_pending) {
            px.reboot_pending = 0;
            for (i = 0; i < PX_CONNS; i++) {
                if (g_used[i]) {
                    close_conn((int)i);
                }
            }
            if (px.reboot_off) {
                return 0; /* switched off: nothing answers again */
            }
            g_boot++;
            plat_mem_power_back();
#ifdef MCP_AUTO_UPDATE
            if (au_boot() != 0) {
                fprintf(stderr, "fakeconsole: NO MODULE ON THE CARD\n");
                return 4;
            }
            if (o->trial_silence && g_trial.state == TRIAL_PENDING) {
                return 0; /* the first boot into a trial: nothing answers again */
            }
#endif
#ifdef MCP_RADIO
            if (o->radio) {
                px_radio_reboot(); /* N2: this boot's radio bytes start over */
            }
#endif
#ifdef MCP_TITLES
            if (o->titles) {
                am_power_cut(); /* the open install handle is gone, the cut is over; pending titles and tickets stay for the clean-up */
            }
#endif
            rebooted = 1;
        }
        if (rebooted) { /* the console starts over, the card stays */
            fresh_cmd(o, g_boot);
        }
        if (used_count() != 0u || radio_busy(o)) {
            idle_ms = 0; /* S4: the off closed every connection; idle time counts from the end of the off, never during it */
        } else {
            idle_ms += wait_ms;
            if (g_fs.x.state == XS_IDLE && !cmd_work_busy(&g_cmd) && job_arenas_live() != 0) {
                fprintf(stderr, "fakeconsole: ARENA LEAK, a per-job arena was taken and never given back\n"); /* S2: the take/give pairing check */
                exit(3);
            }
            if (o->max_conns != 0u && accepted >= o->max_conns) {
                return 0;
            }
            if (idle_ms > (uint64_t)o->idle_s * 1000u) {
                return 0; /* nobody came: the fake does not linger */
            }
        }
    }
}

int main(int argc, char **argv)
{
    Opts o;
    PxSock l;
    unsigned port = 0;
    int rc;
    if (parse_opts(argc, argv, &o) != 0 || px_net_startup() != 0) {
        fprintf(stderr, "usage: fakeconsole --port N [--key-hex H] [--once] [--idle-s N] [--fmt N] [--stride N]\n"
                        "       [--top-wide|--top-3d] [--menu] [--free N] [--floor N] [--top-addr HEX] [--screen-file PATH [--screen-pause-ms N]]\n"
                        "       [--arm] [--radio] [--arm-state N] [--arm-hand BITS] [--arm-byte-input V] [--arm-byte-debugger V] [--status-len N] [--running-title HEX] [--fake-clock K] [--hash-s N] [--stall-s N]\n"
                        "       [--drop-after-frame N] [--drop-update-end|--drop-update-end-gone] [--cut-after N] [--fail-journal] [--reboot-fails] [--max-conns N]\n"
                        "       [--titles] [--delete-setting N] [--app] [--launch-setting N] [--app-ns-err HEX] [--app-no-launch] [--app-other-title HEX] [--app-home-route] [--app-close-stuck] [--app-no-debugger] [--title HEX:VER:SIZE[:o][:p]] [--protect HEX] [--title-fill N] [--am-*] [--drop-on-finish]\n"
                        "       [--stream] [--stream-still N] [--stream-stall-after N] [--stream-stall-for MS] [--stream-load MS]\n"
                        "       [--build N] [--trial-health-fail] [--trial-silence] [--trial-stuck] [--drop-apply-reply applied|lost] [--drop-commit-reply applied|lost] [--app-in-trial HEX]  (only fakeconsole_au)\n");
        return 2;
    }
    apply_opts(&o);
    plat_mem_reset();
    plat_mem_put(SELF_REMOVE_CXI, "module", 6u);
#ifdef MCP_AUTO_UPDATE
    au_seed(&o);
    if (au_boot() != 0) {
        fprintf(stderr, "fakeconsole: NO MODULE ON THE CARD\n");
        return 4;
    }
#endif
#ifdef MCP_TITLES
    if (o.titles) {
        seed_titles(&o);
    }
#endif
    fresh_cmd(&o, g_boot);
    if (o.cut_after >= 0) {
        plat_mem_fail_after(o.cut_after + plat_mem_calls());
    }
    l = px_listen(o.port, &port);
    if (l == PX_NOSOCK) {
        fprintf(stderr, "fakeconsole: cannot listen\n");
        return 1;
    }
    printf("port %u\n", port);
    (void)fflush(stdout);
    rc = serve_all(&l, &o, port);
    if (l != PX_NOSOCK) {
        px_close(l);
    }
    return rc;
}
