// Which title this source tree is built as. The release test app (0MCPTEST) is the default; `make FIXTURE=1` (fixtureapp/Makefile)
// defines MCP_FIXTURE and builds the fixture title 0MCPFIX from the same sources. The fixture keeps its own folder on the SD
// card, so it never writes into the test app's logs, boot.txt or peer-run file (K11-FIXTURE-FIX M2). One macro per fact.
#ifndef MCP_APPIDENT_H
#define MCP_APPIDENT_H

#ifdef MCP_FIXTURE
#define MCP_LOG_DIR "sdmc:/3ds-mcp/fixture"
#define MCP_SCREEN_TITLE "0MCPFIX"
#define MCP_PEER_PENDING() 0   // the fixture never starts a peer session (the run file belongs to the test app)
#elif defined(MCP_NETFIX)
#define MCP_LOG_DIR "sdmc:/3ds-mcp/netfix"   // B5 N5: the netfix title (netfixapp/) keeps its own folder, net.txt and net.csv included
#define MCP_SCREEN_TITLE "0MCPNET"
#define MCP_PEER_PENDING() 0   // no peer session either
#else
#define MCP_LOG_DIR "sdmc:/3ds-mcp/testapp"
#define MCP_SCREEN_TITLE "0MCPTEST"
#define MCP_PEER_PENDING() peerctr_pending()
#endif

#endif
