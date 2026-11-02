# SPDX-License-Identifier: GPL-3.0-or-later
"""Mutation check of the host tests: apply one deliberate bug to a copy of core/, build and run the tests there, and
report whether they caught it. Every mutant must be CAUGHT (a SURVIVED line means a rule has no test).
Usage: python3 tests/mutate.py [name-substring]      (all mutants take about six minutes)"""
import os
import shutil
import subprocess
import sys
import tempfile

SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
muts=[
 ("hush set ignores until", "core/mcpprobe_req.c", "if (mcpprobe_before(now, until) && !mcpprobe_i_halted(c)) {", "if (1 && !mcpprobe_i_halted(c)) {"),
 ("no check before rename", "core/mcpprobe_req.c", """	ck = check(c, c->cur.exp, NULL);
	if (ck != CK_OK) {
		return ck_to_ans(ck);
	}
	PT(c, MCPPROBE_PT_RENAME);""", """	PT(c, MCPPROBE_PT_RENAME);"""),
 ("no check before chunk", "core/mcpprobe_req.c", """		ck = check(c, c->cur.exp, NULL);
		if (ck != CK_OK) {
			abort_handle(c);
			return ck_to_ans(ck);
		}
		PT(c, MCPPROBE_PT_CHUNK);""", """		PT(c, MCPPROBE_PT_CHUNK);"""),
 ("ring guard band gone", "core/mcpprobe_ring.c", "maxwin = size - MCPPROBE_MAX_LINE;", "maxwin = size;"),
 ("cleanup too eager", "core/mcpprobe_req.c", "del = q >= 2u && e->seq < q - 1u;", "del = q >= 1u && e->seq < q;"),
 ("in_flight not published", "core/mcpprobe_core.c", "	MP_ST(&c->in_flight, 1u);\n	MCPPROBE_DMB();", "	MCPPROBE_DMB();"),
 ("busy not rechecked", "core/mcpprobe_core.c", "	if (MP_LD(&c->busy) != 0u || mcpprobe_i_halted(c)) {\n		MP_ST(&c->in_flight, 0u);\n		return 0;", "	if (mcpprobe_i_halted(c)) {\n		MP_ST(&c->in_flight, 0u);\n		return 0;"),
 ("reset before answer", "core/mcpprobe_req.c", "	next = MP_LD(&c->ctr->max_epoch) + 1u;", "	next = MP_LD(&c->ctr->max_epoch) + 1u; MP_ST(&c->ctr->frame_us_max, 0u); MP_ADD(&c->ctr->max_epoch, 1u);"),
 ("hush polls while hushed", "core/mcpprobe_core.c", "(state & MCPPROBE_ST_HUSHED) != 0u || mcpprobe_i_suspended(c)) {", "mcpprobe_i_suspended(c)) {"),
 ("pick lowest seq", "core/mcpprobe_req.c", "if (best < 0 || e->seq > c->scan[best].seq) {\n\t\t\t\t\tbest = (int)i;", "if (best < 0 || e->seq < c->scan[best].seq) {\n\t\t\t\t\tbest = (int)i;"),
 ("name-level expiry skipped", "core/mcpprobe_req.c", "if (exp != 0u && !mcpprobe_before(now, exp)) { /* expired before we even open it", "if (0 && exp != 0u && !mcpprobe_before(now, exp)) { /* expired before we even open it"),
 ("check ignores exp", "core/mcpprobe_req.c", "	if (exp != 0u && !mcpprobe_before(now, exp)) {\n		return CK_EXPIRED;", "	if (0) {\n		return CK_EXPIRED;"),
 ("hush end not recorded before FS", "core/mcpprobe_core.c", "	MP_ST(&h->hush_polls_at_end, MP_LD(&h->polls));", "	MP_ST(&h->hush_polls_at_end, MP_LD(&h->polls) + 1u);"),
 ("wake does not set wake_pending", "core/mcpprobe_core.c", "	c->wake_pending = 1; /* only a hello", "	c->wake_pending = 0; /* only a hello"),
 ("pub bracket collapsed", "core/mcpprobe_core.c", "	MP_ST(&pub->pub_begin, n);\n	__atomic_thread_fence(__ATOMIC_SEQ_CST);\n	MP_ST(&pub->pub_uptime_ms, pub_uptime_ms);", "	MP_ST(&pub->pub_uptime_ms, pub_uptime_ms);"),
 ("trylock result inverted", "core/mcpprobe_ring.c", "if (!lk->try_lock(lk->ctx)) {", "if (lk->try_lock(lk->ctx)) {"),
 ("hello has expiry", "core/mcpprobe_req.c", "		if (exp != 0u) {\n			reject(c, s, q);\n			return H_REJECT;\n		}\n	} else if", "		if (0) {\n			reject(c, s, q);\n			return H_REJECT;\n		}\n	} else if"),
 ("nonce not checked", "core/mcpprobe_req.c", "exp == 0u || rq.nonce != c->hdr->boot_nonce ||", "exp == 0u ||"),
 ("tmp not swept", "core/mcpprobe_req.c", "	if (!sweep_tmps(c, 4)) { /* before each answer */\n		return ANS_SKIPPED;\n	}", ""),
 ("frame seq not odd", "core/mcpprobe_core.c", "	uint32_t seq = MP_LD(&f->seq) | 1u; /* odd while we write */", "	uint32_t seq = MP_LD(&f->seq); /* odd while we write */"),
 # ---- the fix round (PRE-REVIEW-D)
 ("B1 other sessions' files go at once", "core/mcpprobe_req.c", "	if (!c->nonhello_acc) {\n		return 0;\n	}", "	if (0) {\n		return 0;\n	}"),
 ("B1 unanswered other-session go/req deleted", "core/mcpprobe_req.c", "	return (e->flags & MCPPROBE_SF_ANSWERED) != 0u || is_remembered(c, e->session, e->seq);", "	return 1;"),
 ("B1 a hello keeps the non-hello proof", "core/mcpprobe_req.c", "		c->nonhello_acc = 0; /* the other sessions' files wait", "		/* the other sessions' files wait"),
 ("B1 a non-hello does not count", "core/mcpprobe_req.c", "		c->nonhello_acc = 1; /* s == cur_session here", "		c->nonhello_acc = 0; /* s == cur_session here"),
 ("M1 WAKE hook leaves suspend set", "core/mcpprobe_core.c", "		MP_ADD(&c->wake_events, 1u);\n		MP_ST_REL(&c->susp, 0u);", "		MP_ADD(&c->wake_events, 1u);"),
 ("M1 the probe clears suspend for a seen wake", "core/mcpprobe_core.c", "		c->wake_seen = ev;\n		c->active_seen = 0;\n		bump = 1;", "		c->wake_seen = ev;\n		c->active_seen = 0;\n		bump = 1;\n		MP_ST_REL(&c->susp, 0u);\n		sync_susp(c);"),
 ("M1 aptIsActive ends a sleep", "core/mcpprobe_core.c", " && MP_LD_ACQ(&c->sleep_f) == 0u && c->p.plat.apt_active != NULL", " && c->p.plat.apt_active != NULL"),
 ("M1 ONSLEEP is a plain suspend", "core/mcpprobe_core.c", "		MP_ST_REL(&c->sleep_f, 1u);\n		sync_susp(c);", "		MP_ST_REL(&c->susp, 1u);\n		sync_susp(c);"),
 ("M1 a jump does not end a sleep", "core/mcpprobe_core.c", "	if (jump && MP_LD_ACQ(&c->sleep_f) != 0u) {", "	if (0 && jump && MP_LD_ACQ(&c->sleep_f) != 0u) {"),
 ("M2 fs_enter ignores a suspend", "core/mcpprobe_core.c", "if (MP_LD(&c->busy) != 0u || mcpprobe_i_halted(c)) {", "if (MP_LD(&c->busy) != 0u) {"),
 ("M3 the listing is not cut", "core/mcpprobe_req.c", "	if (MP_LD(&c->busy) != 0u || mcpprobe_i_halted(c)) {\n		c->scan_cut = 1;", "	if (0) {\n		c->scan_cut = 1;"),
 ("M3 a cut listing is used", "core/mcpprobe_req.c", "	if (c->scan_cut) { /* a cut listing", "	if (0 && c->scan_cut) { /* a cut listing"),
 ("M3 mkdir exists is not checked", "core/mcpprobe_req.c", "	if (mcpprobe_i_fs_isdir(c, path) == MCPPROBE_FS_OK) {", "	if (1) {"),
 ("m1 hello with a nonce accepted", "core/mcpprobe_wire.c", "	if (r.cmd == MCPPROBE_CMD_HELLO && r.nonce != 0) {", "	if (0) {"),
 ("m2 frame shape unchecked", "core/mcpprobe_core.c", " || !shape_ok(c->freq.screen, w, h)", ""),
 ("m4 TOO_BIG writes the section", "core/mcpprobe_core.c", "		c->freq.toobig = fh;", "		c->freq.toobig = fh;\n		frame_hdr_publish(c, &fh);\n		MP_ST_REL(&c->fhdr->seq, MP_LD(&c->fhdr->seq) + 1u);"),
 ("m6 ring head not modular", "core/mcpprobe_ring.c", "	delta = h2 - h1;", "	delta = h2 > h1 ? h2 - h1 : 0u;"),
 ("m7 a skipped answer is not taken back", "core/mcpprobe_req.c", "		MP_ADD(&c->hdr->answers_skipped, 1u);\n		unaccept(c);", "		MP_ADD(&c->hdr->answers_skipped, 1u);"),
 ("m7 a skipped answer is not counted", "core/mcpprobe_req.c", "		MP_ADD(&c->hdr->answers_skipped, 1u);\n		unaccept(c);", "		unaccept(c);"),
 ("m8 stop does not halt", "core/mcpprobe_core.c", " || MP_LD(&c->stop) != 0u;", ";"),
 ("m12 busy is a flag", "core/mcpprobe_core.c", "		MP_ADD(&c->busy, 1u);", "		MP_ST(&c->busy, 1u);"),
 ("m13 a full table hides a hello", "core/mcpprobe_req.c", "	return e->kind == MCPPROBE_NAME_RSP || is_remembered(c, e->session, e->seq);", "	return 0;"),
 ("m13 a remembered name that lost its slot is reused", "core/mcpprobe_req.c", " && !c->rem_pin[k]) {", ") {"),
]
survived = 0
work = tempfile.mkdtemp(prefix="mcpprobe_mut.")
only = sys.argv[1] if len(sys.argv) > 1 else None  # run just the mutants whose name contains this
for name, f, old, new in muts:
    if only and only not in name:
        continue
    d = os.path.join(work, "mut")
    shutil.rmtree(d, ignore_errors=True)
    shutil.copytree(SRC, d, ignore=shutil.ignore_patterns("build"))
    p = os.path.join(d, f)
    text = open(p).read()
    if old not in text:
        print(name, "PATTERN NOT FOUND (the source changed: update this mutant)")
        survived += 1
        continue
    open(p, "w").write(text.replace(old, new, 1))
    try:
        r = subprocess.run(["make", "-C", os.path.join(d, "tests")], capture_output=True, text=True, timeout=300)
        status = "CAUGHT" if r.returncode != 0 else "SURVIVED"
    except subprocess.TimeoutExpired:
        status = "CAUGHT (timeout)"
    survived += status == "SURVIVED"
    print(name, status, flush=True)
shutil.rmtree(work, ignore_errors=True)
sys.exit(1 if survived else 0)
