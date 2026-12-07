"""The "Units in this hex" box of the 3D window, offscreen, with a host in the process.
A click on a hex with a stack shows the box. A click on a row puts that unit in focus,
and the command list, the menu, and the about box follow it."""

from __future__ import annotations

import pytest

pytest.importorskip("panda3d")

from tests.window3d.test_play3d import app, connect, wait_for  # noqa: E402,F401
from tests.window3d.test_unit_menu3d import _centre, _to_a_fire  # noqa: E402

from slcli.play import build_engine  # noqa: E402
from slhost.server import Host  # noqa: E402
from slwindow import stackpick, unitmenu  # noqa: E402
from slwindow.overlay import unit_ids, units_in, with_carried  # noqa: E402

SCENARIO = "lib01_grain_office"


def _stack_hex(view) -> str:
    for unit in view["units"]:
        if unit.get("own") and unit.get("carrier") is None and unit.get("hex"):
            if len(with_carried(units_in(view, unit["hex"]), view)) >= 2:
                return unit["hex"]
    raise AssertionError("no stack of the side in this view")


def test_a_click_on_a_stack_opens_the_box_and_a_row_chooses_the_unit(app):
    host = Host(build_engine(SCENARIO), seed=1)
    _to_a_fire(host)
    embedded, client = connect(app, host)
    try:
        snapshot = wait_for(client, lambda s: bool(s.legal))
        app.show_snapshot(snapshot)
        hex_id = _stack_hex(snapshot.view)
        stack = [int(u["id"]) for u in with_carried(units_in(snapshot.view, hex_id), snapshot.view)]

        app.click(hex_id)
        app.show_snapshot(snapshot)
        assert app.pinned == stack[0]
        assert app._picker is not None and app._picker.rect is not None, "the box is on the screen"
        assert [unit for _, unit in app._picker_hits] == stack

        # A click on each row puts that unit in focus, and the list narrows to its commands.
        legal = list(snapshot.legal)
        for unit_id in reversed(stack):
            rect = next(r for r, u in app._picker_hits if u == unit_id)
            assert app.click_picker(_centre(rect))
            app.show_snapshot(snapshot)
            assert app.pinned == unit_id
            assert [r.unit_id for r in app.picker_rows() if r.focus] == [unit_id]
            has_commands = any(unit_id in unit_ids(e) for e in legal)
            assert app.chooser.unit == (unit_id if has_commands else None)

        # A right click on a row opens the menu of that unit, and a left click on another
        # row changes the open menu to that unit.
        first, second = stack[0], stack[1]
        rect = next(r for r, u in app._picker_hits if u == first)
        assert app.click_picker(_centre(rect), menu=True)
        app.show_snapshot(snapshot)
        assert app.menu_unit == first
        assert app._menu is not None and app._menu.rect is not None
        assert app.menu_rows() == unitmenu.rows(
            snapshot.view, legal, first, str(snapshot.phase_text or ""), (snapshot.options or {}).get(first), bool(snapshot.can_undo), drag=True
        )
        rect = next(r for r, u in app._picker_hits if u == second)
        assert app.click_picker(_centre(rect))
        assert app.menu_unit == second and app.pinned == second

        # The about box follows the unit of the box.
        app.close_menu()
        units = {int(u["id"]): u for u in snapshot.view["units"]}
        app.show_about(units[second])
        rect = next(r for r, u in app._picker_hits if u == first)
        assert app.click_picker(_centre(rect))
        assert app.about_unit is not None and int(app.about_unit["id"]) == first
        app.close_about()

        # Escape clears the focus, and the box goes with it.
        app.escape()
        app.escape()
        app.show_snapshot(snapshot)
        assert app.pinned is None
        assert app._picker is None or app._picker.rect is None
        assert stackpick.rows(snapshot.view, None) == []
    finally:
        client.stop()
        embedded.stop()
        app.client = None
