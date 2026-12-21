"""The stress runner (MULTI-CONSOLE section 4; MC-3, R2-S4, R2-S5, R2-N12): ``python -m threeds_mcp stress``.

Only Guy (a person with a TTY and his own keys at the guard) starts it; a sub-agent never does, and tests use fakes only. The parts here
take their readers and sinks as arguments, so nothing in a test touches the Mac's real load, a console or a card.
"""
