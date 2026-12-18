/* Pure-C core of the netfix title (B5 N5): the address file the host writes, and the one CSV row per attempt.
 * No libctru; only <stdint.h>, <stddef.h>, <string.h>, so it builds on the host.
 *
 * Address file (ASCII, '\n' or "\r\n" lines): `nonce=<32 hex>` and one `<service>=<host>:<port>` per service. Blank lines
 * and lines starting with '#' are skipped. A key whose value has no ':' (and is not the nonce) is an unknown key and is
 * ignored, so the host can add keys later. A value with a ':' is a service and must be well formed. */
#ifndef MCP_NETCFG_H
#define MCP_NETCFG_H

#include <stddef.h>
#include <stdint.h>

#define NETCFG_LINE_MAX 128u    /* one line, newline excluded; longer is a bad file */
#define NETCFG_NAME_MAX 32u     /* service name, NUL included */
#define NETCFG_HOST_MAX 64u     /* host text, NUL included */
#define NETCFG_NONCE_LEN 32u    /* hex digits */
#define NETCFG_SVC_MAX 4u       /* the host serves at most 4 services */

typedef struct {
	char name[NETCFG_NAME_MAX];
	char host[NETCFG_HOST_MAX];
	uint16_t port;
} netcfg_svc;

typedef struct {
	char nonce[NETCFG_NONCE_LEN + 1u];
	int has_nonce;
	netcfg_svc svc[NETCFG_SVC_MAX];
	unsigned n;
} netcfg;

/* Returns 0 and fills *out, or -1 with a short reason in err (at most errcap bytes, NUL included). */
int netcfg_parse(const char *buf, size_t len, netcfg *out, char *err, size_t errcap);

/* The service called name, or NULL when the file does not list it. */
const netcfg_svc *netcfg_find(const netcfg *c, const char *name);

/* One row `t_ms,service,op,result,status,bytes,elapsed_ms\n` (comma, quote, CR and LF in a text field become '_').
 * Returns the length written (NUL excluded), or 0 when the whole row, newline and NUL, does not fit in cap. */
size_t netcfg_csv_row(char *out, size_t cap, uint32_t t_ms, const char *service, const char *op, const char *result,
	int status, uint32_t bytes, uint32_t elapsed_ms);

#endif
