"""Is a console there now, and what is known of its module: the words and fields of ``n3ds_status``.

Two different facts, never merged. ``on_network`` comes from a ping made for this very reply (``link/lannet.reach``). The module's
answer comes from the route table's memory and always carries its age: an answer from before is never the present state.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import anyio

from threeds_mcp.link import lannet

if TYPE_CHECKING:
    from threeds_mcp.server.routing import RouteTable

ANSWERED = "answered"
NO_ANSWER = "no_answer"
NOT_LOOKED = "not_looked"


def age_words(seconds: float) -> str:
    """An age for a sentence: seconds below two minutes, minutes below two hours, else hours."""
    if seconds < 120:
        return f"{seconds:.0f} s"
    if seconds < 7200:
        return f"{seconds / 60:.0f} min"
    return f"{seconds / 3600:.0f} h"


def context_fields(state: Mapping[str, Any], mono: float, on_network: bool | None) -> dict[str, Any]:
    """``n3ds_status``'s ``context``: what the server last saw in front, with its age. A console that gives no answer now turns the
    name into ``last_name``; a state with no stored time (``set_mono`` 0, how ``none``) is not known and has no age."""
    data = dict(state)
    if data["set_mono"] == 0.0 and data["how"] == "none":
        return {**data, "age_s": None, "note": "not known: nothing has been seen since this server started"}
    data["age_s"] = round(mono - data["set_mono"], 1)
    if on_network is False:
        data["last_name"], data["name"] = data["name"], "unknown"
        data["note"] = f"last known {age_words(data['age_s'])} ago; the console gives no answer now"
    return data


@dataclass(frozen=True)
class Presence:
    """``module``: ``answered``, ``no_answer``, ``not_looked`` or the detection's own code. ``module_age_s``: seconds since the module
    last answered (None: never, as far as this server knows). ``looked_age_s``: seconds since it was last looked for."""

    reach: lannet.Reach
    module: str = NOT_LOOKED
    module_age_s: float | None = None
    looked_age_s: float | None = None

    @property
    def on_network(self) -> bool | None:
        return self.reach.on_network

    def fields(self) -> dict[str, Any]:
        """The three data keys of one console."""
        age = None if self.module_age_s is None else round(self.module_age_s, 1)
        return {"on_network": self.on_network, "module": self.module, "module_age_s": age}

    def words(self) -> str:
        """One console in plain words."""
        if self.on_network is None:
            first = f"network not asked ({self.reach.why})"
        elif self.on_network:
            first = "on the network now"
        else:
            first = "no ping answer just now (busy, off, asleep or out of Wi-Fi)"
        module = self._module_words()
        return f"{first}, {module}" if module else first

    def _module_words(self) -> str:
        last = None if self.module_age_s is None else age_words(self.module_age_s)
        if self.on_network is False:  # nothing about the module can be a present fact: only an old answer is worth words
            return "" if last is None else f"module last answered {last} ago"
        looked = "" if self.looked_age_s is None else f" {age_words(self.looked_age_s)} ago"
        if self.module == ANSWERED:
            return f"module answered {last} ago"
        if self.module == NOT_LOOKED:
            return "module not looked at yet" if last is None else f"module not looked at since it answered {last} ago"
        if self.module == "no_host":  # nobody was asked, so there is no age either
            return "module not asked: no console address is set"
        if self.module == NO_ANSWER:
            text = f"module did not answer when looked at{looked}"
        elif self.module == "protocol":
            text = f"something that is not the module answered{looked}"
        else:
            text = f"module said {self.module}{looked}"
        return text if last is None else f"{text} (last answered {last} ago)"


async def look(host: str | None, routes: RouteTable | None) -> Presence:
    """Ping ``host`` off the event loop, then read what ``routes`` remembers of the module. Sends no frame to the module."""
    reach = await anyio.to_thread.run_sync(lannet.reach, host)
    if routes is None:
        return Presence(reach)
    module, age, looked = routes.module_memory(reach.on_network)
    return Presence(reach, module, age, looked)
