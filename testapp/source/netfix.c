// The netfix title's network side (B5 N5): compiled only with NETFIX=1 (netfixapp/Makefile), never in the release test app.
// It hooks the main loop without touching main.c: the link wraps aptMainLoop, so every frame starts here. On A it reads the
// address file the Mac fixture host wrote, then makes four attempts one after the other on a worker thread (the frame loop never
// waits on a socket): HTTP GET /ping and /data on the "api" service, a TCP "HELLO" on "raw", a UDP "HELLO" on "echo". Every
// socket is O_NONBLOCK and every wait is poll() against a 5 s deadline for connect, send and recv (libctru has no SO_RCVTIMEO).
// One CSV row per attempt goes to <log dir>/net.csv; the last result is written on the bottom screen.
// Only the fixture host's address is ever contacted; nothing here names a real server.
#include <3ds.h>
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <malloc.h>
#include <netinet/in.h>
#include <poll.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <unistd.h>

#include "appident.h"
#include "netcfg.h"

#define SOC_BUF_SIZE 0x100000u
#define SOC_BUF_ALIGN 0x1000u
#define NET_DEADLINE_MS 5000u
#define ADDR_FILE MCP_LOG_DIR "/net.txt"
#define CSV_FILE MCP_LOG_DIR "/net.csv"
#define WORKER_STACK (32 * 1024)
#define WORKER_PRIO_MIN 0x30
#define WORKER_PRIO_MAX 0x3F
#define JOIN_TIMEOUT_NS 8000000000ULL   // four attempts of 5 s each at worst would be longer; the exit stops waiting here and leaves the sockets to process exit
#define REPLY_MAX 2048u
#define ROW_MAX 160u
#define SHOW_MAX 44u
#define SHOW_ROW "\x1b[27;1H"            // bottom console, below the test app's own lines
#define REDRAW_FRAMES 30u

typedef struct {
	const char *result;   // short fixed word: ok, connect_timeout, recv_timeout, ...
	int status;           // HTTP status when there was one, else -errno, else 0
	uint32_t bytes;       // bytes received
} outcome_t;

static u32 *g_soc_buf;
static int g_soc_up;
static Result g_soc_rc;
static Thread g_worker;
static volatile int g_busy;                // 1 while the worker runs
static int g_registered;
static uint32_t g_prev_down;
static uint32_t g_frames;
static char g_show[SHOW_MAX + 1];
static volatile uint32_t g_show_seq;       // bumped by the worker after g_show is whole
static uint32_t g_drawn_seq;

static uint32_t now_ms(void) {
	return (uint32_t)osGetTime();
}

static uint32_t left_ms(uint32_t start, uint32_t limit) {   // time left of limit since start; 0 when spent
	uint32_t used = now_ms() - start;
	return used >= limit ? 0u : limit - used;
}

static void set_nonblock(int fd) {
	int fl = fcntl(fd, F_GETFL, 0);
	if (fl >= 0) {
		(void)fcntl(fd, F_SETFL, fl | O_NONBLOCK);
	}
}

// Waits for ev on fd for at most ms. Returns 1 ready, 0 timeout, -1 error (errno set).
static int wait_fd(int fd, short ev, uint32_t ms) {
	struct pollfd p;
	int r;
	p.fd = fd;
	p.events = ev;
	p.revents = 0;
	r = poll(&p, 1, (int)ms);
	if (r < 0) {
		return -1;
	}
	if (r == 0) {
		return 0;
	}
	return 1;
}

// A TCP socket connected to host:port inside the connect deadline, or -1 with *out filled.
static int tcp_open(const netcfg_svc *s, outcome_t *out) {
	struct sockaddr_in sa;
	int fd, r;
	uint32_t t0 = now_ms();
	memset(&sa, 0, sizeof(sa));
	sa.sin_family = AF_INET;
	sa.sin_port = htons(s->port);
	if (inet_pton(AF_INET, s->host, &sa.sin_addr) != 1) {
		out->result = "bad_host";
		return -1;
	}
	fd = socket(AF_INET, SOCK_STREAM, 0);
	if (fd < 0) {
		out->result = "socket";
		out->status = -errno;
		return -1;
	}
	set_nonblock(fd);
	r = connect(fd, (struct sockaddr *)&sa, sizeof(sa));
	/* EAGAIN/EWOULDBLOCK mean "in progress" too (the PC emulator answers so): the poll and SO_ERROR below still decide. */
	if (r < 0 && errno != EINPROGRESS && errno != EALREADY && errno != EAGAIN && errno != EWOULDBLOCK) {
		out->result = "connect_fail";
		out->status = -errno;
		(void)closesocket(fd);
		return -1;
	}
	if (r < 0) {
		int w = wait_fd(fd, POLLOUT, left_ms(t0, NET_DEADLINE_MS));
		int soerr = 0;
		socklen_t sl = sizeof(soerr);
		if (w == 0) {
			out->result = "connect_timeout";
			(void)closesocket(fd);
			return -1;
		}
		if (w < 0 || getsockopt(fd, SOL_SOCKET, SO_ERROR, &soerr, &sl) < 0 || soerr != 0) {
			out->result = "connect_fail";
			out->status = -(w < 0 ? errno : soerr);
			(void)closesocket(fd);
			return -1;
		}
	}
	return fd;
}

// Sends all of buf inside one send deadline. 0 ok, -1 failed with *out filled.
static int send_all(int fd, const void *buf, size_t n, outcome_t *out) {
	const char *p = (const char *)buf;
	uint32_t t0 = now_ms();
	while (n > 0u) {
		ssize_t k = send(fd, p, n, 0);
		if (k > 0) {
			p += k;
			n -= (size_t)k;
			continue;
		}
		if (k < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
			int w = wait_fd(fd, POLLOUT, left_ms(t0, NET_DEADLINE_MS));
			if (w == 0) {
				out->result = "send_timeout";
				return -1;
			}
			if (w < 0) {
				out->result = "send_fail";
				out->status = -errno;
				return -1;
			}
			continue;
		}
		out->result = "send_fail";
		out->status = k < 0 ? -errno : 0;
		return -1;
	}
	return 0;
}

// Reads into buf until the peer closes, the buffer is full, or stop_after bytes have arrived (0 = until close) inside one recv
// deadline. Returns bytes read, or -1 with *out filled when nothing arrived because of a timeout or error.
static int recv_some(int fd, char *buf, size_t cap, size_t stop_after, outcome_t *out) {
	size_t got = 0;
	uint32_t t0 = now_ms();
	while (got < cap) {
		ssize_t k;
		int w = wait_fd(fd, POLLIN, left_ms(t0, NET_DEADLINE_MS));
		if (w == 0) {
			if (got > 0u) {
				break;
			}
			out->result = "recv_timeout";
			return -1;
		}
		if (w < 0) {
			out->result = "recv_fail";
			out->status = -errno;
			return -1;
		}
		k = recv(fd, buf + got, cap - got, 0);
		if (k == 0) {
			break;
		}
		if (k < 0) {
			if (errno == EAGAIN || errno == EWOULDBLOCK) {
				continue;
			}
			if (got > 0u) {
				break;
			}
			out->result = "recv_fail";
			out->status = -errno;
			return -1;
		}
		got += (size_t)k;
		if (stop_after != 0u && got >= stop_after) {
			break;
		}
	}
	return (int)got;
}

static void run_http(const netcfg_svc *s, const char *path, outcome_t *out) {
	char req[160], reply[REPLY_MAX];
	int fd, n, st = 0;
	fd = tcp_open(s, out);
	if (fd < 0) {
		return;
	}
	(void)snprintf(req, sizeof(req), "GET %s HTTP/1.1\r\nHost: %s:%u\r\nConnection: close\r\n\r\n", path, s->host,
		(unsigned)s->port);
	if (send_all(fd, req, strlen(req), out) == 0) {
		n = recv_some(fd, reply, sizeof(reply) - 1u, 0, out);
		if (n >= 0) {
			out->bytes = (uint32_t)n;
			reply[n] = '\0';
			if (n >= 12 && memcmp(reply, "HTTP/1.", 7) == 0 && reply[8] == ' ') {
				st = (reply[9] - '0') * 100 + (reply[10] - '0') * 10 + (reply[11] - '0');
			}
			if (st >= 100 && st <= 599) {
				out->result = "ok";
				out->status = st;
			} else {
				out->result = n == 0 ? "closed" : "bad_reply";
			}
		}
	}
	(void)closesocket(fd);
}

static void run_tcp(const netcfg_svc *s, outcome_t *out) {
	char reply[64];
	int fd, n;
	fd = tcp_open(s, out);
	if (fd < 0) {
		return;
	}
	if (send_all(fd, "HELLO", 5u, out) == 0) {
		n = recv_some(fd, reply, sizeof(reply), 1u, out);
		if (n >= 0) {
			out->bytes = (uint32_t)n;
			out->result = n == 0 ? "closed" : "ok";
		}
	}
	(void)closesocket(fd);
}

static void run_udp(const netcfg_svc *s, outcome_t *out) {
	struct sockaddr_in sa;
	char reply[64];
	int fd, w;
	ssize_t k;
	uint32_t t0 = now_ms();
	memset(&sa, 0, sizeof(sa));
	sa.sin_family = AF_INET;
	sa.sin_port = htons(s->port);
	if (inet_pton(AF_INET, s->host, &sa.sin_addr) != 1) {
		out->result = "bad_host";
		return;
	}
	fd = socket(AF_INET, SOCK_DGRAM, 0);
	if (fd < 0) {
		out->result = "socket";
		out->status = -errno;
		return;
	}
	set_nonblock(fd);
	for (;;) {   // a datagram send rarely blocks; the deadline still bounds it
		k = sendto(fd, "HELLO", 5, 0, (struct sockaddr *)&sa, sizeof(sa));
		if (k >= 0) {
			break;
		}
		if (errno == EAGAIN || errno == EWOULDBLOCK) {
			w = wait_fd(fd, POLLOUT, left_ms(t0, NET_DEADLINE_MS));
			if (w == 0) {
				out->result = "send_timeout";
				(void)closesocket(fd);
				return;
			}
			if (w > 0) {
				continue;
			}
		}
		out->result = "send_fail";
		out->status = -errno;
		(void)closesocket(fd);
		return;
	}
	t0 = now_ms();
	w = wait_fd(fd, POLLIN, NET_DEADLINE_MS);
	if (w == 0) {
		out->result = "recv_timeout";
	} else if (w < 0) {
		out->result = "recv_fail";
		out->status = -errno;
	} else {
		k = recvfrom(fd, reply, sizeof(reply), 0, NULL, NULL);
		if (k < 0) {
			out->result = "recv_fail";
			out->status = -errno;
		} else {
			out->result = "ok";
			out->bytes = (uint32_t)k;
		}
	}
	(void)t0;
	(void)closesocket(fd);
}

static void csv_append(const char *service, const char *op, const outcome_t *o, uint32_t t_ms, uint32_t elapsed) {
	char row[ROW_MAX];
	size_t n = netcfg_csv_row(row, sizeof(row), t_ms, service, op, o->result, o->status, o->bytes, elapsed);
	FILE *fp;
	if (n == 0u) {
		return;
	}
	(void)mkdir("sdmc:/3ds-mcp", 0777);
	(void)mkdir(MCP_LOG_DIR, 0777);
	fp = fopen(CSV_FILE, "ab");
	if (fp != NULL) {
		(void)fwrite(row, 1, n, fp);
		(void)fclose(fp);   // closed per row: a crash or a pulled card loses at most the row in hand
	}
}

static void show(const char *service, const char *op, const outcome_t *o) {
	(void)snprintf(g_show, sizeof(g_show), "net %s %s: %s %d", service, op, o->result, o->status);
	g_show_seq++;
}

static void attempt(const netcfg *c, const char *service, const char *op, const char *path) {
	outcome_t o;
	const netcfg_svc *s = netcfg_find(c, service);
	uint32_t t0 = now_ms();
	memset(&o, 0, sizeof(o));
	if (s == NULL) {
		o.result = "no_service";
	} else if (strcmp(op, "udp") == 0) {
		run_udp(s, &o);
	} else if (strcmp(op, "tcp") == 0) {
		run_tcp(s, &o);
	} else {
		run_http(s, path, &o);
	}
	csv_append(service, path != NULL ? path : op, &o, t0, now_ms() - t0);
	show(service, path != NULL ? path : op, &o);
}

static int read_cfg(netcfg *c) {
	char buf[1024], err[48];
	FILE *fp = fopen(ADDR_FILE, "rb");
	size_t n;
	outcome_t o;
	if (fp == NULL) {
		memset(&o, 0, sizeof(o));
		o.result = "no_address_file";
		csv_append("-", "config", &o, now_ms(), 0u);
		show("-", "config", &o);
		return -1;
	}
	n = fread(buf, 1, sizeof(buf), fp);
	(void)fclose(fp);
	if (n == sizeof(buf) || netcfg_parse(buf, n, c, err, sizeof(err)) != 0) {
		memset(&o, 0, sizeof(o));
		o.result = "bad_address_file";
		csv_append("-", "config", &o, now_ms(), 0u);
		show("-", "config", &o);
		return -1;
	}
	return 0;
}

static void worker_main(void *arg) {
	netcfg c;
	(void)arg;
	if (read_cfg(&c) == 0) {
		attempt(&c, "api", "http", "/ping");
		attempt(&c, "api", "http", "/data");
		attempt(&c, "raw", "tcp", NULL);
		attempt(&c, "echo", "udp", NULL);
	}
	g_busy = 0;
}

static void soc_start(void) {
	g_soc_buf = (u32 *)memalign(SOC_BUF_ALIGN, SOC_BUF_SIZE);
	if (g_soc_buf == NULL) {
		g_soc_rc = (Result)-1;
		return;
	}
	g_soc_rc = socInit(g_soc_buf, SOC_BUF_SIZE);
	if (R_SUCCEEDED(g_soc_rc)) {
		g_soc_up = 1;
	} else {
		free(g_soc_buf);
		g_soc_buf = NULL;
	}
}

static void netfix_exit(void) {
	if (g_worker != NULL) {
		if (R_SUCCEEDED(threadJoin(g_worker, JOIN_TIMEOUT_NS))) {
			threadFree(g_worker);
			g_worker = NULL;
		} else {
			return;   // the worker may still use the sockets: leave them to process exit
		}
	}
	if (g_soc_up) {
		(void)socExit();
		g_soc_up = 0;
	}
	free(g_soc_buf);
	g_soc_buf = NULL;
}

static void start_attempts(void) {
	s32 prio = 0x30;
	if (g_busy) {
		return;
	}
	if (g_worker != NULL) {
		(void)threadJoin(g_worker, JOIN_TIMEOUT_NS);
		threadFree(g_worker);
		g_worker = NULL;
	}
	if (!g_soc_up) {
		outcome_t o;
		memset(&o, 0, sizeof(o));
		o.result = "soc_init_failed";
		o.status = (int)g_soc_rc;
		csv_append("-", "socinit", &o, now_ms(), 0u);
		show("-", "socinit", &o);
		return;
	}
	(void)svcGetThreadPriority(&prio, CUR_THREAD_HANDLE);
	prio += 2;
	if (prio < WORKER_PRIO_MIN) {
		prio = WORKER_PRIO_MIN;
	}
	if (prio > WORKER_PRIO_MAX) {
		prio = WORKER_PRIO_MAX;
	}
	g_busy = 1;
	g_worker = threadCreate(worker_main, NULL, WORKER_STACK, prio, -2, false);
	if (g_worker == NULL) {
		g_busy = 0;
	}
}

// Once per frame, before the real aptMainLoop: the A edge starts a round; the last result is redrawn on the bottom console.
static void netfix_frame(void) {
	uint32_t down = hidKeysDown();
	if (!g_registered) {
		g_registered = 1;
		soc_start();
		(void)atexit(netfix_exit);   // both exit paths end in exit(): the sockets close in order
	}
	if ((down & KEY_A) != 0u && (g_prev_down & KEY_A) == 0u) {
		start_attempts();
	}
	g_prev_down = down;
	g_frames++;
	if (g_show_seq != 0u && (g_show_seq != g_drawn_seq || g_frames % REDRAW_FRAMES == 0u)) {
		g_drawn_seq = g_show_seq;
		printf(SHOW_ROW "%-40s\x1b[K", g_show);   // the main loop's own text is above this row; it may clear it, hence the redraw
	}
}

extern bool __real_aptMainLoop(void);
bool __wrap_aptMainLoop(void);

bool __wrap_aptMainLoop(void) {
	netfix_frame();
	return __real_aptMainLoop();
}
