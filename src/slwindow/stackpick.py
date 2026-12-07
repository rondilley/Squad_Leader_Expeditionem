"""The "units in this hex" box: a list of each unit in the hex of the unit in focus.

When the unit in focus shares its hex with other units, the window shows this box. A click
on a row puts that unit in focus. The command list, the menu of a unit (right click or
Ctrl and Space), the "about this unit" box, and the shaded options then follow that unit.
A right click on a row opens the menu of that unit.

The rows come from the view that the host sent and from nothing else (AR-06, AR-09). The
order is the order of the stack on the board (`overlay.units_in`), with each carried
weapon directly after its carrier (`overlay.with_carried`). The drawing gives back the
rectangle of each row, so a test reads them with no window.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Sequence

from slwindow import counters as chit_counters
from slwindow import unitinfo
from slwindow.overlay import position_of, units_in, with_carried

WIDTH = 360
PAD = 10
TILE = 40
ROW_GAP = 4
TITLE = "Units in this hex"
HINT = "Click: focus. Right click: menu."

BACK = (24, 27, 24, 236)
LINE = (90, 96, 86)
TEXT = (232, 232, 222)
TEXT_DIM = (150, 152, 144)
SELECTED = (250, 214, 92)
SELECTED_BAND = (62, 58, 34)
# The host ends a name with the hex, "4-4-7 #3 (D4)". Each row of the box is in one hex.
_HEX_SUFFIX = re.compile(r" \([A-Za-z]+[0-9]+\)$")


@dataclass(frozen=True)
class PickRow:
    """One unit of the box: its id, its text, its depth (1 for a carried weapon), and
    whether it is the unit in focus."""

    unit_id: int
    text: str
    depth: int
    focus: bool


def _by_id(view: dict[str, Any] | None) -> dict[int, dict[str, Any]]:
    return {int(u["id"]): u for u in (view or {}).get("units", []) or [] if isinstance(u, dict) and u.get("id") is not None}


def hex_of(view: dict[str, Any] | None, unit_id: int | None) -> str | None:
    """The hex where the window draws a unit. A carried weapon is in the hex of its
    carrier (rule 5.7)."""
    units = _by_id(view)
    unit = units.get(unit_id) if unit_id is not None else None
    if unit is None:
        return None
    if unit.get("carrier") is not None:
        carrier = units.get(int(unit["carrier"]))
        if carrier is not None:
            return position_of(carrier)
    return position_of(unit)


def names_from(legal: Sequence[dict[str, Any]]) -> dict[int, str]:
    """The name of each unit that the host gave in the legal list (protocol version 2),
    for example "4-4-7 #1". The box uses the names of the command list."""
    found: dict[int, str] = {}
    for entry in legal or []:
        for unit in entry.get("units") or [] if isinstance(entry, dict) else []:
            if isinstance(unit, dict) and unit.get("id") is not None and unit.get("name"):
                found.setdefault(int(unit["id"]), _HEX_SUFFIX.sub("", str(unit["name"])))
    return found


def _text(unit: dict[str, Any], names: dict[int, str]) -> str:
    text = names.get(int(unit["id"])) or str(unit.get("name") or "") or unitinfo.title(unit) or f"unit {unit.get('id')}"
    marks = []
    if unit.get("moved"):
        marks.append("moved")
    if unit.get("prep_fired"):
        marks.append("fired")
    if unit.get("broken"):
        marks.append("broken")
    if unit.get("berserk"):
        marks.append("berserk")
    if unit.get("malfunction") or unit.get("mg_malfunction"):
        marks.append("needs repair")
    return f"{text} ({', '.join(marks)})" if marks else text


def rows(view: dict[str, Any] | None, focus: int | None, legal: Sequence[dict[str, Any]] = ()) -> list[PickRow]:
    """The rows of the box for the unit in focus. No rows when the unit is alone in its
    hex, because then a click on the hex already chose it. `legal` gives the names."""
    stack = with_carried(units_in(view, hex_of(view, focus)), view)
    if len(stack) < 2:
        return []
    names = names_from(legal)
    return [
        PickRow(int(u["id"]), _text(u, names), 1 if u.get("carrier") is not None else 0, int(u["id"]) == focus)
        for u in stack
    ]


def height(count: int, font: Any, small: Any) -> int:
    return PAD + font.get_linesize() + 6 + count * (TILE + ROW_GAP) + small.get_linesize() + PAD


def draw(surface: Any, picks: list[PickRow], view: dict[str, Any] | None, font: Any, small: Any) -> list[tuple[Any, int]]:
    """Draw the box on the whole surface. Return the rectangle and the unit of each row."""
    import pygame

    width, full = surface.get_size()
    surface.fill(BACK)
    pygame.draw.rect(surface, LINE, surface.get_rect(), 2, border_radius=6)
    surface.blit(font.render(TITLE, True, TEXT), (PAD, PAD))
    y = PAD + font.get_linesize() + 6
    units = _by_id(view)
    hits: list[tuple[Any, int]] = []
    for pick in picks:
        rect = pygame.Rect(PAD - 4, y, width - 2 * PAD + 8, TILE)
        if pick.focus:
            pygame.draw.rect(surface, SELECTED_BAND, rect, border_radius=3)
            pygame.draw.rect(surface, SELECTED, rect, 1, border_radius=3)
        indent = PAD + pick.depth * 18
        unit = units.get(pick.unit_id) or {}
        picture = pygame.Surface((TILE, TILE), pygame.SRCALPHA)
        if unit.get("kind") == "vehicle":
            chit_counters._vehicle(picture, unit, TILE / 2, TILE / 2, TILE / chit_counters.VEHICLE_SCALE, small, small, shadow=False)
        else:
            chit_counters._counter(picture, unit, TILE / 2, TILE / 2, TILE - 2, small, small, shadow=False)
        surface.blit(picture, (indent, y))
        text_left = indent + TILE + 8
        colour = SELECTED if pick.focus else TEXT
        line = pick.text
        room = width - text_left - PAD
        if small.size(line)[0] > room:
            while line and small.size(line + "...")[0] > room:
                line = line[:-1]
            line += "..."
        label = small.render(line, True, colour)
        surface.blit(label, (text_left, y + (TILE - label.get_height()) // 2))
        hits.append((rect, pick.unit_id))
        y += TILE + ROW_GAP
    hint = small.render(HINT, True, TEXT_DIM)
    surface.blit(hint, (PAD, full - hint.get_height() - PAD // 2))
    return hits
