"""Which apps ``n3ds_explore`` may press buttons on (B2 plan, night decision of 2026-12-15, section 5).

v1 admits our own save-less test app only: its title id is the one in ``testapp.py``, it declares ``save_size = 0`` and
``kill_safe = true``. A console explore also needs the ``home_menu`` template, so a press that leaves the app can be seen.
The same rule holds for the emulator, minus the template. Flipping it is a change here and in its test (the plan's section 0).
"""

from __future__ import annotations

from typing import Protocol

from threeds_mcp.screens.templates import TemplateError
from threeds_mcp.server.results import Reason, Refused
from threeds_mcp.testapp import TEST_APP_TITLE_ID

HOME_MENU = "home_menu"  # the left-the-app template (saved at the HOME menu, hardware row HX-0)
APPLICATION_HIGH_WORD = 0x00040000  # platform 0004, category 0000: a normal application; anything else is a system title


class _Manifest(Protocol):
    title_id: str
    save_size: int
    kill_safe: bool


class _Templates(Protocol):
    def load(self, name: str) -> object: ...


def _refuse(text: str) -> Refused:
    return Refused(Reason.BAD_ARGUMENT, text)


def _high_word(title_id: str) -> int | None:
    try:
        return int(title_id, 16) >> 32 if len(title_id) == 16 else None
    except ValueError:
        return None


def check_app(manifest: _Manifest, store: _Templates, *, console: bool) -> None:
    """Return when ``manifest`` may be explored; raise ``Refused`` (``bad_argument``) naming the first rule it fails.

    ``console`` is True for ``n3ds_explore`` (needs the ``home_menu`` template in ``store``), False for the emulator.
    """
    high = _high_word(manifest.title_id)
    if high != APPLICATION_HIGH_WORD:  # defence in depth: system apps, applets and modules carry a category bit up here
        raise _refuse("explore refuses a title outside the plain application category (system apps, applets and modules)")
    if manifest.title_id.upper() != TEST_APP_TITLE_ID:
        raise _refuse("explore v1 runs on the test app only")
    if manifest.save_size != 0:
        raise _refuse("explore v1 runs on apps with no save data (the manifest declares a save)")
    if not manifest.kill_safe:
        raise _refuse("explore v1 needs kill_safe = true in the manifest")
    if console:
        try:
            store.load(HOME_MENU)
        except TemplateError as exc:
            raise _refuse(f"a console explore needs the {HOME_MENU} template (save it at the HOME menu with n3ds_template_save)") from exc
