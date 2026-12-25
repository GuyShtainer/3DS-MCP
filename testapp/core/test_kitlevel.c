/* Host test of the level meter: make -C testapp/core test */
#include <math.h>
#include <stdio.h>

#include "kitlevel.h"

static int fails;

#define CHECK(cond) do { if (!(cond)) { printf("FAIL %s:%d %s\n", __FILE__, __LINE__, #cond); fails++; } } while (0)

#define N MCP_LEVEL_RATE_HZ   /* one second */
static int16_t buf[N];

/* two sines (amplitude 0 switches one off) on a constant offset */
static mcp_level run(double hz1, double a1, double hz2, double a2, int dc, size_t chunk) {
	mcp_level_acc acc;
	size_t i;

	for (i = 0; i < N; i++) {
		double t = (double)i / MCP_LEVEL_RATE_HZ;
		buf[i] = (int16_t)lrint(a1 * sin(6.283185307179586 * hz1 * t) + a2 * sin(6.283185307179586 * hz2 * t) + dc);
	}
	mcp_level_reset(&acc);
	for (i = 0; i < N; i += chunk) {
		mcp_level_feed(&acc, buf + i, N - i < chunk ? N - i : chunk);
	}
	return mcp_level_result(&acc);
}

static double db(double got, double want) {
	return 20.0 * log10(got / want);
}

int main(void) {
	static const uint32_t tones[] = {440u, 1000u, 2000u, 4000u};
	mcp_level r;
	mcp_level_acc acc;
	size_t i;

	r = run(1000.0, 16384.0, 0.0, 0.0, 0, N);   /* 1,000 Hz at half scale */
	CHECK(fabs(db(r.rms, 16384.0 / sqrt(2.0))) < 1.0);
	CHECK(r.tone_hz == 1000u);
	CHECK(r.peak >= 16300u && r.peak <= 16384u);
	r = run(0.0, 0.0, 0.0, 0.0, 0, N);   /* silence */
	CHECK(r.rms == 0u && r.peak == 0u && r.tone_hz == 0u);
	for (i = 0; i < sizeof(tones) / sizeof(tones[0]); i++) {
		r = run(tones[i], 3000.0, 0.0, 0.0, 0, 273u);   /* each of the four, fed a frame at a time */
		CHECK(r.tone_hz == tones[i]);
		r = run(tones[i] + 3.0, 3000.0, 0.0, 0.0, 0, 273u);   /* 3 Hz off: another clock */
		CHECK(r.tone_hz == tones[i]);
	}
	r = run(1000.0, 8000.0, 2000.0, 4000.0, 0, N);   /* the strongest, not the second */
	CHECK(r.tone_hz == 1000u);
	r = run(1000.0, 4000.0, 2000.0, 8000.0, 0, N);
	CHECK(r.tone_hz == 2000u);
	r = run(1000.0, 100.0, 0.0, 0.0, 0, N);   /* under the floor: a level, no tone */
	CHECK(r.rms > 0u && r.tone_hz == 0u);
	r = run(1000.0, 400.0, 0.0, 0.0, 0, N);
	CHECK(r.tone_hz == 1000u);
	r = run(0.0, 0.0, 0.0, 0.0, 5000, N);   /* a constant offset is no level and no tone; the peak is the raw one */
	CHECK(r.rms == 0u && r.peak == 5000u && r.tone_hz == 0u);
	for (i = 0; i < N; i++) {
		buf[i] = INT16_MIN;
	}
	mcp_level_reset(&acc);
	mcp_level_feed(&acc, buf, N);
	CHECK(mcp_level_result(&acc).peak == 32768u);
	mcp_level_reset(&acc);
	mcp_level_feed(&acc, NULL, 0u);
	r = mcp_level_result(&acc);
	CHECK(r.rms == 0u && r.peak == 0u && r.tone_hz == 0u);
	if (fails == 0) {
		printf("kitlevel: all checks passed\n");
	}
	return fails != 0;
}
