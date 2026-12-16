"""KIT-PLAN R8: each verdict tag's words are exact (``run/tags.py`` does not exist on today's main).

The recipe runner (K7) sets each tag in the case that needs it; K7 adds those cases.
"""

from __future__ import annotations

from threeds_mcp.run.tags import Tag

WORDS = {
    "CATCH_ON": "catch on",
    "CATCH_OFF_TIMING": "crash catch off for timing",
    "CATCH_OFF_RADIO": "crash catch off: wireless off",
    "INPUTS_OVERRIDDEN": "inputs overridden",
    "HUMAN_STEP": "human step",
    "EMULATOR": "emulator",
    "NOT_OUR_BUILD": "debugged a title we did not build",
    "CODE_PATCHED": "code patched",
}


def test_each_tag_has_its_exact_words_and_there_are_no_others():
    assert {tag.name: tag.value for tag in Tag} == WORDS
    assert str(Tag.CATCH_OFF_RADIO.value) == "crash catch off: wireless off"
