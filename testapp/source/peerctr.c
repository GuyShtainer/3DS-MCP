// The test app's peer mode, libctru side. See peerctr.h and core/peer.h.
#include "peerctr.h"

#include <3ds.h>
#include <errno.h>
#include <fcntl.h>
#include <malloc.h>
#include <arpa/inet.h>
#include <netinet/in.h>
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <unistd.h>

#include "appident.h"
#include "peer.h"

#define PEER_DIR MCP_LOG_DIR
#define RUN_PATH PEER_DIR "/peer-run.json"
#define USED_PATH PEER_DIR "/peer-run.used"   // an old copy of the run file: removed, never written any more
#define BAD_PATH PEER_DIR "/peer-bad.jsonl"
#define SOC_BUF 0x40000u
#define UDS_SHARED 0x3000u
#define UDS_WLANCOMM 0x4D435031u   // "MCP1"
#define UDS_CHANNEL 1u
#define REPLY_MS 1000u             // a join waits this long for one echo
#define SLICE_MS 5u
#define ERR_LINES_MAX 20u
#define PROGRESS_EVERY 50u
#define CONNECT_MS 2000u
#define SEND_MS 1000u
#define SHOW_MS 250u
#define BYE_COPIES 3u
#define BYE_GAP_MS 20u

// libctru's UDS_CHECK_SENDTO_FATALERROR compares a signed Result with an unsigned constant (-Werror=sign-compare)
static int send_fatal(Result rc) {
	return R_FAILED(rc) && (uint32_t)rc != 0xC86113F0u;
}

static const char UDS_PASS[] = "mcp-peer-test-session";

typedef struct {
	peer_run run;
	peer_stats st;
	peer_ev ev;
	FILE *fp;
	uint32_t gid_hash;
	uint32_t err_lines;
	uint32_t seq;
	uint64_t t_begin;   // tick when the retry loops began
	int hit_end;
	const char *state;   // for the status line
	uint64_t t_show;     // tick of the last status refresh
} ctx_t;

// A transport as the join's echo loop sees it. recv: 1 = got a whole message, 0 = nothing yet, -1 = stream bad.
typedef struct {
	int (*send)(void *h, const uint8_t *m, size_t n);   // 0 ok, -1 failed
	int (*recv)(void *h, uint8_t *m, size_t cap, size_t *n);
	void *h;
} io_t;

static uint64_t now_tick(void) {
	return svcGetSystemTick();
}

static void sleep_ms(uint32_t ms) {
	svcSleepThread((int64_t)ms * 1000000LL);
}

// S4: one status line at a fixed place, refreshed at most every 250 ms, then flushed so a screenshot sees it.
static void show(ctx_t *c) {
	uint64_t now = now_tick();
	uint64_t to;
	if (c->t_show != 0 && now - c->t_show < (uint64_t)SHOW_MS * PEER_TICKS_PER_S / 1000u) {
		return;
	}
	c->t_show = now;
	if (now < c->run.start_tick) {
		to = (c->run.start_tick - now) / PEER_TICKS_PER_S;
		printf("\x1b[4;1H\x1b[2K%s sent %lu recv %lu lost %lu start in %lus", c->state, (unsigned long)c->st.sent,
			(unsigned long)c->st.recv, (unsigned long)c->st.lost, (unsigned long)to);
	} else {
		to = now < c->run.end_tick ? (c->run.end_tick - now) / PEER_TICKS_PER_S : 0;
		printf("\x1b[4;1H\x1b[2K%s sent %lu recv %lu lost %lu end in %lus", c->state, (unsigned long)c->st.sent,
			(unsigned long)c->st.recv, (unsigned long)c->st.lost, (unsigned long)to);
	}
	gfxFlushBuffers();
	gfxSwapBuffers();
}

static int ended(ctx_t *c) {
	show(c);
	if (peer_past_end(now_tick(), &c->run)) {
		c->hit_end = 1;
		return 1;
	}
	if (!aptMainLoop()) {
		c->st.quit = 1;   // B1: the app was closed; the verdict never calls this a finished script
		return 1;
	}
	return 0;
}

// ---- evidence ----
static void emit(ctx_t *c, const char *line, int len, int final) {
	if (len < 0) {
		peer_ev_refuse(&c->ev);
		return;
	}
	if (peer_ev_admit(&c->ev, (size_t)len, final) && c->fp != NULL) {
		if (fputs(line, c->fp) < 0 || fflush(c->fp) != 0) {
			c->st.errors++;
		}
	}
}

static void ev_event(ctx_t *c, const char *ev, uint32_t n) {
	char b[PEER_EV_LINE_MAX];
	emit(c, b, peer_fmt_event(b, sizeof(b), &c->run, now_tick(), ev, n), 0);
}

static void ev_err(ctx_t *c, const char *what, uint32_t rc) {
	char b[PEER_EV_LINE_MAX];
	if (c->err_lines++ < ERR_LINES_MAX) {
		emit(c, b, peer_fmt_err(b, sizeof(b), &c->run, now_tick(), what, rc), 0);
	}
}

static void ev_timed(ctx_t *c, const char *ev, uint32_t n, uint64_t t0) {
	char b[PEER_EV_LINE_MAX];
	uint64_t now = now_tick();
	emit(c, b, peer_fmt_timed(b, sizeof(b), &c->run, now, ev, n, peer_ticks_to_ms(now - t0)), 0);
}

static void ev_closed(ctx_t *c, const char *what) {
	char b[PEER_EV_LINE_MAX];
	uint64_t now = now_tick();
	emit(c, b, peer_fmt_closed(b, sizeof(b), &c->run, now, what, peer_over_ms(now, &c->run)), 0);
}

static void ev_fatal(ctx_t *c, const char *what, uint32_t rc) {
	c->st.errors++;
	ev_err(c, what, rc);
}

// ---- the run file ----
int peerctr_pending(void) {
	struct stat sb;
	return stat(RUN_PATH, &sb) == 0;
}

static void write_bad(const char *reason);

static int read_run(char *buf, size_t cap, size_t *len) {
	FILE *fp = fopen(RUN_PATH, "rb");
	size_t n;
	if (fp == NULL) {
		return -1;
	}
	n = fread(buf, 1, cap, fp);   // cap is PEER_RUN_MAX + 1: one byte over is "too big" to the parser
	(void)fclose(fp);
	(void)remove(USED_PATH);   // S3: the run file may hold the host's address; it never stays on the card
	if (remove(RUN_PATH) != 0) {
		write_bad("run file not removed");   // the Mac sees that the next launch would loop into peer mode
	}
	*len = n;
	return 0;
}

static void write_bad(const char *reason) {
	char b[PEER_EV_LINE_MAX];
	int n = peer_fmt_badrun(b, sizeof(b), now_tick(), reason);
	FILE *fp = fopen(BAD_PATH, "ab");
	if (fp != NULL) {
		if (n > 0) {
			(void)fputs(b, fp);
		}
		(void)fclose(fp);
	}
}

// ---- the join's echo script over any transport ----
static int wait_reply(ctx_t *c, io_t *io, uint32_t want_seq, uint8_t *m, uint64_t t_sent) {
	uint64_t limit = t_sent + (uint64_t)REPLY_MS * PEER_TICKS_PER_S / 1000u;
	for (;;) {
		size_t n = 0;
		int r = io->recv(io->h, m, PEER_MSG_MAX, &n);
		if (r < 0) {
			c->st.bad++;
			return -1;
		}
		if (r > 0) {
			uint32_t seq = 0;
			uint8_t type = 0;
			int mc = peer_msg_check(m, n, c->gid_hash, &seq, &type);
			if (mc != PEER_MC_OK) {
				c->st.bad++;
				return -1;
			}
			if (seq == want_seq && type == PEER_MSG_DATA) {
				c->st.recv++;
				return 0;
			}
			if (seq < want_seq) {
				continue;   // a late reply to an earlier message: already counted lost
			}
			c->st.bad++;
			return -1;
		}
		if (now_tick() >= limit || ended(c)) {
			return 1;
		}
		sleep_ms(1);
	}
}

static void join_script(ctx_t *c, io_t *io) {
	uint8_t out[PEER_MSG_MAX], in[PEER_MSG_MAX];
	uint32_t s, i;
	for (s = 0; s < c->run.n_steps && !c->hit_end && !c->st.quit; s++) {
		const peer_step *st = &c->run.steps[s];
		if (st->kind == PEER_STEP_HOLD) {
			uint64_t until = now_tick() + (uint64_t)st->a * PEER_TICKS_PER_S;
			while (now_tick() < until && !ended(c)) {
				sleep_ms(20);
			}
			if (now_tick() >= until) {
				c->st.steps_done++;
			}
			continue;
		}
		for (i = 0; i < st->a && !ended(c); i++) {
			uint64_t t0;
			int r;
			uint32_t seq = c->seq++;
			if (peer_msg_build(out, sizeof(out), c->gid_hash, seq, PEER_MSG_DATA, st->b) < 0) {
				ev_fatal(c, "build", 0);
				return;
			}
			t0 = now_tick();
			if (io->send(io->h, out, st->b) != 0) {
				ev_fatal(c, "send", (uint32_t)errno);
				return;
			}
			c->st.sent++;
			r = wait_reply(c, io, seq, in, t0);
			if (r == 0) {
				uint64_t dt = now_tick() - t0;
				peer_rtt_add(&c->st.rtt, (uint32_t)(dt * 1000000ULL / PEER_TICKS_PER_S));
			} else if (r > 0) {
				c->st.lost++;
			} else {
				return;   // a bad message ends the script; the verdict says why
			}
			if ((c->st.sent % PROGRESS_EVERY) == 0) {
				ev_event(c, "progress", c->st.sent);
			}
		}
		if (i == st->a) {
			c->st.steps_done++;
		}
	}
	if (!c->hit_end && !c->st.quit && c->st.errors == 0 && c->st.steps_done == c->run.n_steps) {
		for (i = 0; i < BYE_COPIES; i++) {   // S5: a UDS frame can be lost; the host counts each source's BYE once
			if (peer_msg_build(out, sizeof(out), c->gid_hash, c->seq++, PEER_MSG_BYE, PEER_MSG_MIN) > 0) {
				(void)io->send(io->h, out, PEER_MSG_MIN);
			}
			if (i + 1 < BYE_COPIES) {
				sleep_ms(BYE_GAP_MS);
			}
		}
		c->st.script_done = 1;
	}
}

// ---- sockets ----
typedef struct {
	int fd;
	uint8_t buf[PEER_MSG_MAX];
	size_t have;
} tcp_t;

static int tcp_fill(tcp_t *t) {   // 0 ok (maybe nothing), -1 closed or failed
	ssize_t n;
	if (t->have >= sizeof(t->buf)) {
		return 0;
	}
	n = recv(t->fd, t->buf + t->have, sizeof(t->buf) - t->have, 0);
	if (n > 0) {
		t->have += (size_t)n;
		return 0;
	}
	if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
		return 0;
	}
	return -1;
}

static int tcp_take(tcp_t *t, uint8_t *m, size_t *n) {   // 1 got one, 0 not yet, -1 bad frame
	int len = peer_msg_frame_len(t->buf, t->have);
	if (len < 0) {
		return -1;
	}
	if (len == 0 || t->have < (size_t)len) {
		return 0;
	}
	memcpy(m, t->buf, (size_t)len);
	t->have -= (size_t)len;
	memmove(t->buf, t->buf + len, t->have);
	*n = (size_t)len;
	return 1;
}

static int tcp_send_all(int fd, const uint8_t *m, size_t n, ctx_t *c) {
	size_t off = 0;
	uint64_t limit = now_tick() + (uint64_t)SEND_MS * PEER_TICKS_PER_S / 1000u;
	while (off < n) {
		ssize_t w = send(fd, m + off, n - off, 0);
		if (w > 0) {
			off += (size_t)w;
			continue;
		}
		if (w < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
			struct pollfd p = {fd, POLLOUT, 0};
			if (now_tick() >= limit || ended(c)) {
				return -1;
			}
			(void)poll(&p, 1, SLICE_MS);
			continue;
		}
		return -1;
	}
	return 0;
}

static int sock_io_send(void *h, const uint8_t *m, size_t n) {
	void **hh = (void **)h;
	return tcp_send_all(((tcp_t *)hh[0])->fd, m, n, (ctx_t *)hh[1]);
}

static int sock_io_recv(void *h, uint8_t *m, size_t cap, size_t *n) {
	tcp_t *t = (tcp_t *)((void **)h)[0];
	int r;
	(void)cap;
	r = tcp_take(t, m, n);
	if (r != 0) {
		return r;
	}
	if (tcp_fill(t) != 0) {
		return -1;
	}
	return tcp_take(t, m, n);
}

static int set_nonblock(int fd) {
	int fl = fcntl(fd, F_GETFL, 0);
	return fl < 0 ? -1 : fcntl(fd, F_SETFL, fl | O_NONBLOCK);
}

static void sock_host(ctx_t *c) {
	int lfd = socket(AF_INET, SOCK_STREAM, 0);
	struct sockaddr_in a;
	tcp_t conn[PEER_JOINS_MAX];
	uint32_t nconn = 0, i, byed = 0;
	uint8_t m[PEER_MSG_MAX];
	if (lfd < 0 || set_nonblock(lfd) != 0) {
		ev_fatal(c, "socket", (uint32_t)errno);
		return;
	}
	memset(&a, 0, sizeof(a));
	a.sin_family = AF_INET;
	a.sin_port = htons(c->run.port);
	a.sin_addr.s_addr = htonl(INADDR_ANY);
	if (bind(lfd, (struct sockaddr *)&a, sizeof(a)) != 0 || listen(lfd, 4) != 0) {
		ev_fatal(c, "bind", (uint32_t)errno);
		closesocket(lfd);
		return;
	}
	c->st.connected = 1;
	ev_event(c, "listening", c->run.port);
	while (!ended(c) && c->st.byes < c->run.joins) {
		struct pollfd p[PEER_JOINS_MAX + 1];
		uint32_t np = 0;
		p[np].fd = lfd;
		p[np].events = POLLIN;
		p[np++].revents = 0;
		for (i = 0; i < nconn; i++) {
			p[np].fd = conn[i].fd;
			p[np].events = POLLIN;
			p[np++].revents = 0;
		}
		(void)poll(p, np, 20);
		if ((p[0].revents & POLLIN) && nconn < PEER_JOINS_MAX) {
			int fd = accept(lfd, NULL, NULL);
			if (fd >= 0 && set_nonblock(fd) == 0) {
				conn[nconn].fd = fd;
				conn[nconn].have = 0;
				nconn++;
				c->st.joins_seen++;
				ev_event(c, "join", c->st.joins_seen);
			} else if (fd >= 0) {
				closesocket(fd);
			}
		}
		for (i = 0; i < nconn; i++) {
			size_t n = 0;
			int r;
			if (conn[i].fd < 0) {
				continue;
			}
			if (tcp_fill(&conn[i]) != 0) {
				closesocket(conn[i].fd);
				conn[i].fd = -1;
				continue;
			}
			while ((r = tcp_take(&conn[i], m, &n)) > 0) {
				uint32_t seq;
				uint8_t type;
				if (peer_msg_check(m, n, c->gid_hash, &seq, &type) != PEER_MC_OK) {
					c->st.bad++;
					continue;
				}
				if (!peer_host_take(&c->st, &byed, i, type)) {
					continue;
				}
				if (tcp_send_all(conn[i].fd, m, n, c) == 0) {
					c->st.sent++;
				} else {
					c->st.lost++;
				}
			}
			if (r < 0) {
				c->st.bad++;
				closesocket(conn[i].fd);
				conn[i].fd = -1;
			}
		}
	}
	if (c->st.byes >= c->run.joins) {
		c->st.script_done = 1;
	}
	for (i = 0; i < nconn; i++) {
		if (conn[i].fd >= 0) {
			closesocket(conn[i].fd);
		}
	}
	closesocket(lfd);
}

static int sock_connect_try(ctx_t *c, uint32_t wait_ms) {
	int fd = socket(AF_INET, SOCK_STREAM, 0);
	struct sockaddr_in a;
	uint8_t ip[4];
	struct pollfd p;
	int err = 0;
	socklen_t el = sizeof(err);
	if (fd < 0 || set_nonblock(fd) != 0 || peer_parse_ipv4(c->run.peer, ip) != 0) {
		if (fd >= 0) {
			closesocket(fd);
		}
		return -1;
	}
	memset(&a, 0, sizeof(a));
	a.sin_family = AF_INET;
	a.sin_port = htons(c->run.port);
	memcpy(&a.sin_addr.s_addr, ip, 4);
	if (connect(fd, (struct sockaddr *)&a, sizeof(a)) != 0 && errno != EINPROGRESS) {
		closesocket(fd);
		return -1;
	}
	p.fd = fd;
	p.events = POLLOUT;
	p.revents = 0;
	if (poll(&p, 1, (int)wait_ms) > 0 && getsockopt(fd, SOL_SOCKET, SO_ERROR, &err, &el) == 0 && err == 0) {
		return fd;
	}
	closesocket(fd);
	return -1;
}

static void sock_join(ctx_t *c) {
	uint32_t tries = 0, left;
	uint64_t t_try = 0;
	tcp_t t;
	void *h[2];
	io_t io;
	t.fd = -1;
	t.have = 0;
	while ((left = peer_scan_left_ms(now_tick(), c->t_begin, &c->run)) > 0 && !ended(c)) {
		uint64_t t0 = now_tick();
		uint32_t used;
		tries++;
		t_try = t0;
		t.fd = sock_connect_try(c, left < CONNECT_MS ? left : CONNECT_MS);
		if (t.fd >= 0) {
			break;
		}
		ev_event(c, "connect_try", tries);
		used = peer_ticks_to_ms(now_tick() - t0);
		while (used < PEER_RETRY_MS && !ended(c)) {   // the rest of the 2 s retry period
			sleep_ms(20);
			used += 20;
		}
	}
	if (t.fd < 0) {
		return;
	}
	c->st.connected = 1;
	ev_timed(c, "connected", tries, t_try);
	h[0] = &t;
	h[1] = c;
	io.send = sock_io_send;
	io.recv = sock_io_recv;
	io.h = h;
	join_script(c, &io);
	closesocket(t.fd);
}

// ---- UDS ----
typedef struct {
	udsBindContext bind;
} uds_t;

static int uds_io_send(void *h, const uint8_t *m, size_t n) {
	(void)h;
	Result rc = udsSendTo(UDS_HOST_NETWORKNODEID, UDS_CHANNEL, UDS_SENDFLAG_Default, m, n);
	return send_fatal(rc) ? -1 : 0;
}

static int uds_io_recv(void *h, uint8_t *m, size_t cap, size_t *n) {
	uds_t *u = (uds_t *)h;
	size_t got = 0;
	u16 src = 0;
	Result rc = udsPullPacket(&u->bind, m, cap, &got, &src);
	if (R_FAILED(rc)) {
		return -1;
	}
	*n = got;
	return got > 0 ? 1 : 0;
}

static void uds_host(ctx_t *c) {
	uds_t u;
	udsNetworkStruct ns;
	uint8_t ad[4], m[UDS_DATAFRAME_MAXSIZE];
	uint32_t seen = 0, byed = 0;
	Result rc;
	udsGenerateDefaultNetworkStruct(&ns, UDS_WLANCOMM, 0, (u8)(c->run.joins + 1u));
	rc = udsCreateNetwork(&ns, UDS_PASS, sizeof(UDS_PASS), &u.bind, UDS_CHANNEL, UDS_DEFAULT_RECVBUFSIZE);
	if (R_FAILED(rc)) {
		ev_fatal(c, "udsCreateNetwork", (uint32_t)rc);
		return;
	}
	ad[0] = (uint8_t)c->gid_hash;
	ad[1] = (uint8_t)(c->gid_hash >> 8);
	ad[2] = (uint8_t)(c->gid_hash >> 16);
	ad[3] = (uint8_t)(c->gid_hash >> 24);
	rc = udsSetApplicationData(ad, sizeof(ad));
	if (R_FAILED(rc)) {
		ev_fatal(c, "udsSetApplicationData", (uint32_t)rc);
	}
	c->st.connected = 1;
	ev_event(c, "network_up", 1);
	while (!ended(c) && c->st.byes < c->run.joins && c->st.errors == 0) {
		size_t n = 0;
		u16 src = 0;
		rc = udsPullPacket(&u.bind, m, sizeof(m), &n, &src);
		if (R_FAILED(rc)) {
			ev_fatal(c, "udsPullPacket", (uint32_t)rc);
			break;
		}
		if (n == 0) {
			sleep_ms(2);
			continue;
		}
		if (src < 16u && !(seen & (1u << src))) {
			seen |= 1u << src;
			c->st.joins_seen++;
			ev_event(c, "join", c->st.joins_seen);
		}
		{
			uint32_t seq;
			uint8_t type;
			if (peer_msg_check(m, n, c->gid_hash, &seq, &type) != PEER_MC_OK) {
				c->st.bad++;
				continue;
			}
			if (peer_host_take(&c->st, &byed, src, type)) {
				rc = udsSendTo(src, UDS_CHANNEL, UDS_SENDFLAG_Default, m, n);
				if (send_fatal(rc)) {
					c->st.lost++;
					ev_err(c, "udsSendTo", (uint32_t)rc);
				} else {
					c->st.sent++;
				}
			}
		}
	}
	if (c->st.byes >= c->run.joins) {
		c->st.script_done = 1;
	}
	(void)udsDestroyNetwork();
	(void)udsUnbind(&u.bind);
}

// Scan until a network whose appdata starts with this gid's hash shows up, then connect. Returns 1 when connected.
static int uds_find_and_connect(ctx_t *c, uds_t *u) {
	void *tmp = malloc(0x4000);
	uint32_t tries = 0, left;
	int ok = 0;
	uint64_t t_conn = 0;
	if (tmp == NULL) {
		ev_fatal(c, "malloc", 0);
		return 0;
	}
	while (!ok && (left = peer_scan_left_ms(now_tick(), c->t_begin, &c->run)) > 0 && !ended(c)) {
		uint64_t t0 = now_tick();
		udsNetworkScanInfo *nets = NULL;
		size_t total = 0, k;
		uint32_t used;
		Result rc;
		uint64_t t1 = 0;
		if (!peer_may_block(t0, &c->run)) {   // S2: under 10 s to end_tick, no new blocking NWM call
			ev_event(c, "scan_stopped", 0);
			break;
		}
		tries++;
		memset(tmp, 0, 0x4000);
		rc = udsScanBeacons(tmp, 0x4000, &nets, &total, UDS_WLANCOMM, 0, NULL, false);
		ev_timed(c, "scan", tries, t0);
		if (R_FAILED(rc)) {
			ev_err(c, "udsScanBeacons", (uint32_t)rc);
		}
		for (k = 0; R_SUCCEEDED(rc) && k < total && !ok; k++) {
			uint8_t ad[0x14];
			size_t got = 0;
			uint32_t h;
			if (R_FAILED(udsGetNetworkStructApplicationData(&nets[k].network, ad, sizeof(ad), &got)) || got < 4) {
				continue;
			}
			h = (uint32_t)ad[0] | ((uint32_t)ad[1] << 8) | ((uint32_t)ad[2] << 16) | ((uint32_t)ad[3] << 24);
			if (h != c->gid_hash) {
				continue;
			}
			t1 = now_tick();
			if (!peer_may_block(t1, &c->run)) {
				break;
			}
			rc = udsConnectNetwork(&nets[k].network, UDS_PASS, sizeof(UDS_PASS), &u->bind,
				UDS_BROADCAST_NETWORKNODEID, UDSCONTYPE_Client, UDS_CHANNEL, UDS_DEFAULT_RECVBUFSIZE);
			if (R_SUCCEEDED(rc)) {
				ok = 1;
				t_conn = t1;
			} else {
				ev_err(c, "udsConnectNetwork", (uint32_t)rc);
			}
		}
		free(nets);
		if (ok) {
			break;
		}
		used = peer_ticks_to_ms(now_tick() - t0);
		while (used < PEER_RETRY_MS && !ended(c)) {
			sleep_ms(20);
			used += 20;
		}
	}
	free(tmp);
	if (ok) {
		ev_timed(c, "connected", tries, t_conn);
	}
	return ok;
}

static void uds_join(ctx_t *c) {
	uds_t u;
	io_t io;
	if (!uds_find_and_connect(c, &u)) {
		return;
	}
	c->st.connected = 1;
	io.send = uds_io_send;
	io.recv = uds_io_recv;
	io.h = &u;
	join_script(c, &io);
	(void)udsDisconnectNetwork();
	(void)udsUnbind(&u.bind);
}

// ---- the session ----
static void run_session(ctx_t *c) {
	if (c->run.transport == PEER_TR_SOCK) {
		void *buf = memalign(0x1000, SOC_BUF);
		Result rc;
		if (buf == NULL) {
			ev_fatal(c, "memalign", 0);
			return;
		}
		rc = socInit(buf, SOC_BUF);
		if (R_FAILED(rc)) {
			ev_fatal(c, "socInit", (uint32_t)rc);
			free(buf);
			return;
		}
		if (c->run.role == PEER_ROLE_HOST) {
			sock_host(c);
		} else {
			sock_join(c);
		}
		(void)socExit();
		ev_closed(c, "socExit");
		free(buf);
	} else {
		Result rc;
		if (!peer_may_block(now_tick(), &c->run)) {   // R1: under 10 s to end_tick, local wireless is not started at all
			c->hit_end = 1;
			ev_event(c, "start_stopped", 0);
			return;
		}
		rc = udsInit(UDS_SHARED, "mcp-peer");
		if (R_FAILED(rc)) {
			c->st.init_failed = 1;   // the verdict says it in plain words
			ev_fatal(c, "udsInit", (uint32_t)rc);
			return;
		}
		if (c->run.role == PEER_ROLE_HOST) {
			uds_host(c);
		} else {
			uds_join(c);
		}
		udsExit();
		ev_closed(c, "udsExit");
	}
}

static void finish(ctx_t *c, int tick_state) {
	char b[PEER_EV_LINE_MAX];
	const char *why = "";
	int v = peer_verdict(&c->run, &c->st, tick_state, c->hit_end, &why);
	emit(c, b, peer_fmt_summary(b, sizeof(b), &c->run, now_tick(), &c->st, &c->ev), 0);
	emit(c, b, peer_fmt_verdict(b, sizeof(b), &c->run, now_tick(), v, why), 1);
	printf("\x1b[6;1Hpeer %s: %s (%s)\n", c->run.gid, peer_verdict_name(v), why);
}

static void wait_leave(void) {
	printf("press B or START to leave\n");
	while (aptMainLoop()) {
		hidScanInput();
		if (hidKeysDown() & (KEY_B | KEY_START)) {
			break;
		}
		gspWaitForVBlank();
		gfxFlushBuffers();
		gfxSwapBuffers();
	}
}

int peerctr_main(void) {
	static ctx_t c;
	static char buf[PEER_RUN_MAX + 1];
	char err[80], path[96], b[PEER_EV_LINE_MAX];
	size_t len = 0;
	int tick_state;
	gfxInitDefault();
	consoleInit(GFX_TOP, NULL);
	printf("0MCPTEST peer mode\n");
	memset(&c, 0, sizeof(c));
	peer_stats_init(&c.st);
	peer_ev_init(&c.ev);
	if (read_run(buf, sizeof(buf), &len) != 0 || peer_run_parse(buf, len, &c.run, err, sizeof(err)) != 0) {
		write_bad(len == 0 ? "run file unreadable" : err);
		printf("run file refused\n");
		wait_leave();
		gfxExit();
		return 0;
	}
	c.gid_hash = peer_gid_hash(c.run.gid);
	(void)snprintf(path, sizeof(path), PEER_DIR "/peer-%s.jsonl", c.run.gid);
	c.fp = fopen(path, "wb");
	emit(&c, b, peer_fmt_start(b, sizeof(b), &c.run, now_tick(), c.gid_hash), 0);
	tick_state = peer_tick_check(now_tick(), &c.run);
	c.state = "waiting";
	while (tick_state == PEER_T_WAIT && aptMainLoop() && !peer_past_end(now_tick(), &c.run)) {
		show(&c);
		sleep_ms(2);
		tick_state = peer_tick_check(now_tick(), &c.run);
	}
	if (tick_state == PEER_T_GO) {
		c.t_begin = now_tick();
		c.state = "running";
		ev_event(&c, "go", 0);
		aptSetHomeAllowed(false);   // R2: a HOME press would block aptMainLoop() with the radio held
		run_session(&c);
		aptSetHomeAllowed(true);
	} else if (tick_state == PEER_T_WAIT) {
		c.hit_end = 1;   // the end came, or the user left, before the start
		tick_state = PEER_T_MISSED;
	} else {
		ev_event(&c, "start_missed", (uint32_t)tick_state);
	}
	c.state = "done";
	finish(&c, tick_state);
	if (c.fp != NULL) {
		(void)fclose(c.fp);
	}
	wait_leave();
	gfxExit();
	return 0;
}
