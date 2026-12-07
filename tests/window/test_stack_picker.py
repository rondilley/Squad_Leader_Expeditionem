"""The "Units in this hex" box (`slwindow.stackpick`): the model and the drawing, on the
view of a real game of lib01, with no window."""

from __future__ import annotations

import os

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")

import pygame  # noqa: E402

from slagents.base import decide  # noqa: E402
from slcli.play import build_engine, make_agent  # noqa: E402
from slcore import view as core_view  # noqa: E402
from slcore.game import PHASE_SETUP  # noqa: E402
from slhost.server import Host  # noqa: E402
from slwindow import stackpick  # noqa: E402
from slwindow.overlay import units_in, with_carried  # noqa: E402

SCENARIO = "lib01_grain_office"


def _view_with_a_stack():
    """Play with v1 past the set up to a view where a hex of the side holds two or more
    counters. Return the view and that hex."""
    game = Host(build_engine(SCENARIO), seed=1).game
    agents = {p: make_agent("v1", game.engine, 1, p) for p in (0, 1)}
    for _ in range(4000):
        state = game.state
        frame = game.engine.legal_commands(state)
        if state.phase != PHASE_SETUP:
            view = core_view.build(state, game.engine.types, frame.player)
            for unit in view["units"]:
                if unit.get("own") and unit.get("carrier") is None and unit.get("hex"):
                    stack = with_carried(units_in(view, unit["hex"]), view)
                    if len(stack) >= 2:
                        return view, unit["hex"]
        game.apply(frame.frame_id, decide(agents[frame.player], state, frame))
    raise AssertionError("no stack of two or more counters")


def test_the_box_lists_each_unit_of_the_hex_and_marks_the_focus():
    view, hex_id = _view_with_a_stack()
    stack = with_carried(units_in(view, hex_id), view)
    ids = [int(u["id"]) for u in stack]
    for focus in ids:
        rows = stackpick.rows(view, focus)
        assert [r.unit_id for r in rows] == ids, "the order of the stack on the board"
        assert [r.unit_id for r in rows if r.focus] == [focus], "one row is the unit in focus"
        assert all(r.text for r in rows)
        for row, unit in zip(rows, stack):
            assert row.depth == (1 if unit.get("carrier") is not None else 0)


def test_a_unit_alone_in_its_hex_has_no_box():
    view, _ = _view_with_a_stack()
    alone = [
        int(u["id"])
        for u in view["units"]
        if u.get("carrier") is None and u.get("hex") and len(with_carried(units_in(view, u["hex"]), view)) == 1
    ]
    assert alone, "the view has a unit alone in its hex"
    assert stackpick.rows(view, alone[0]) == []
    assert stackpick.rows(view, None) == []


def test_the_drawing_gives_one_rectangle_for_each_row():
    view, hex_id = _view_with_a_stack()
    focus = int(units_in(view, hex_id)[0]["id"])
    rows = stackpick.rows(view, focus)
    pygame.font.init()
    font, small = pygame.font.Font(None, 22), pygame.font.Font(None, 18)
    surface = pygame.Surface((stackpick.WIDTH, stackpick.height(len(rows), font, small)), pygame.SRCALPHA)
    hits = stackpick.draw(surface, rows, view, font, small)
    assert [unit for _, unit in hits] == [r.unit_id for r in rows]
    rects = [rect for rect, _ in hits]
    assert all(surface.get_rect().contains(rect) for rect in rects), "each row is inside the box"
    assert all(a.bottom <= b.top for a, b in zip(rects, rects[1:])), "the rows do not overlap"


def test_the_rows_use_the_names_of_the_command_list_with_no_hex():
    """The host names each unit of a legal entry, for example "4-4-7 #1 (C3)". The box
    gives the same name, so two squads of one type differ, and it drops the hex."""
    view, hex_id = _view_with_a_stack()
    ids = [int(u["id"]) for u in with_carried(units_in(view, hex_id), view)]
    legal = [{"id": "x", "payload": {"action": "end_phase"}, "units": [{"id": i, "name": f"4-4-7 #{i} ({hex_id})"} for i in ids]}]
    rows = stackpick.rows(view, ids[0], legal)
    for row in rows:
        assert row.text.split(" (")[0] == f"4-4-7 #{row.unit_id}"
        assert hex_id not in row.text
    assert stackpick.names_from([{"id": "y", "payload": {}}]) == {}
