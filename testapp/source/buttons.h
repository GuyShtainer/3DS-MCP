/* The canonical input names (PLAN 3.1 button table), in table order.
 * Hand-written; the main loop adds a generator and a match test at merge.
 * CS_* is the C-stick, CP_* the circle pad past 50 % of its range. */
#ifndef MCP_BUTTONS_H
#define MCP_BUTTONS_H

enum {
	MCP_IN_A, MCP_IN_B, MCP_IN_X, MCP_IN_Y, MCP_IN_L, MCP_IN_R, MCP_IN_ZL, MCP_IN_ZR,
	MCP_IN_START, MCP_IN_SELECT, MCP_IN_UP, MCP_IN_DOWN, MCP_IN_LEFT, MCP_IN_RIGHT,
	MCP_IN_CS_UP, MCP_IN_CS_DOWN, MCP_IN_CS_LEFT, MCP_IN_CS_RIGHT,
	MCP_IN_CP_UP, MCP_IN_CP_DOWN, MCP_IN_CP_LEFT, MCP_IN_CP_RIGHT,
	MCP_IN_TOUCH, MCP_IN_HOME,
	MCP_IN_COUNT
};

static const char *const mcp_input_names[MCP_IN_COUNT] = {
	"A", "B", "X", "Y", "L", "R", "ZL", "ZR",
	"START", "SELECT", "UP", "DOWN", "LEFT", "RIGHT",
	"CS_UP", "CS_DOWN", "CS_LEFT", "CS_RIGHT",
	"CP_UP", "CP_DOWN", "CP_LEFT", "CP_RIGHT",
	"TOUCH", "HOME"
};

#endif
