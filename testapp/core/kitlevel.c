#include "kitlevel.h"

#include <assert.h>
#include <math.h>
#include <string.h>

static const uint32_t tone_hz[MCP_LEVEL_TONES] = {440u, 1000u, 2000u, 4000u};

void mcp_level_reset(mcp_level_acc *acc) {
	assert(acc != NULL);
	memset(acc, 0, sizeof(*acc));
}

static float coefficient(int tone) {
	return 2.0f * cosf(6.2831853f * (float)tone_hz[tone] / (float)MCP_LEVEL_RATE_HZ);
}

/* A whole block is in: add each tone's squared magnitude and start the next block. */
static void close_block(mcp_level_acc *acc, const float coeff[MCP_LEVEL_TONES]) {
	int i;

	for (i = 0; i < MCP_LEVEL_TONES; i++) {
		float q1 = acc->q1[i], q2 = acc->q2[i];
		acc->power[i] += q1 * q1 + q2 * q2 - coeff[i] * q1 * q2;
		acc->q1[i] = 0.0f;
		acc->q2[i] = 0.0f;
	}
	acc->block_n = 0u;
	acc->blocks++;
}

void mcp_level_feed(mcp_level_acc *acc, const int16_t *samples, size_t n) {
	float coeff[MCP_LEVEL_TONES];
	size_t s;
	int i;

	assert(acc != NULL && (samples != NULL || n == 0u));
	for (i = 0; i < MCP_LEVEL_TONES; i++) {
		coeff[i] = coefficient(i);
	}
	for (s = 0; s < n; s++) {
		int32_t v = samples[s];
		uint32_t mag = (uint32_t)(v < 0 ? -v : v);

		acc->sum += v;
		acc->sum_sq += (uint64_t)mag * mag;
		acc->peak = mag > acc->peak ? mag : acc->peak;
		acc->n++;
		for (i = 0; i < MCP_LEVEL_TONES; i++) {
			float q0 = (float)v + coeff[i] * acc->q1[i] - acc->q2[i];
			acc->q2[i] = acc->q1[i];
			acc->q1[i] = q0;
		}
		if (++acc->block_n == MCP_LEVEL_BLOCK) {
			close_block(acc, coeff);
		}
	}
}

mcp_level mcp_level_result(const mcp_level_acc *acc) {
	mcp_level out = {0u, 0u, 0u};
	double mean, var;
	float amp;
	int i, best = 0;

	assert(acc != NULL);
	if (acc->n == 0u) {
		return out;
	}
	mean = (double)acc->sum / acc->n;
	var = (double)acc->sum_sq / acc->n - mean * mean;
	out.rms = var > 0.0 ? (uint32_t)(sqrt(var) + 0.5) : 0u;
	out.peak = acc->peak;
	if (acc->blocks == 0u) {
		return out;
	}
	for (i = 1; i < MCP_LEVEL_TONES; i++) {
		if (acc->power[i] > acc->power[best]) {
			best = i;
		}
	}
	/* a sine of amplitude A gives a block magnitude of A * MCP_LEVEL_BLOCK / 2 at its own bin */
	amp = 2.0f * sqrtf(acc->power[best] / (float)acc->blocks) / (float)MCP_LEVEL_BLOCK;
	if (amp >= (float)MCP_LEVEL_TONE_FLOOR) {
		out.tone_hz = tone_hz[best];
	}
	return out;
}
