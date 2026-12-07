"""In play, a click in the 3D window only chooses the focus, and a drag gives a command.
A click on a unit while another unit is in focus puts the clicked unit in focus, even
when its hex is a target of the first unit. Offscreen, with a host in the process."""

from __future__ import annotations

import pytest

pytest.importorskip("panda3d")

from tests.window3d.test_play3d import app, connect, wait_for  # noqa: E402,F401
from tests.window3d.test_unit_menu3d import _to_a_fire  # noqa: E402

from slcli.play import build_engine  # noqa: E402
from slhost.server import Host  # noqa: E402
from slwindow.choice import entries_for  # noqa: E402
from slwindow.overlay import units_in  # noqa: E402

SCENARIO = "lib01_grain_office"


def test_a_click_on_a_target_unit_changes_the_focus_and_a_drag_fires(app):
    host = Host(build_engine(SCENARIO), seed=1)
    firer = _to_a_fire(host)
    embedded, client = connect(app, host)
    try:
        snapshot = wait_for(client, lambda s: bool(s.legal))
        app.show_snapshot(snapshot)
        legal = list(snapshot.legal)
        home = next(u["hex"] for u in snapshot.view["units"] if u["id"] == firer)
        target = next(
            h
            for i in entries_for(legal, firer)
            for h in (legal[i]["payload"].get("hex"),)
            if h and h != home and units_in(snapshot.view, h)
        )
        for _ in range(8):
            if app.pinned == firer:
                break
            app.click(home)
        assert app.pinned == firer

        # The click on the target hex puts its top unit in focus and sends nothing.
        before = len(host.game.commands)
        app.click(target)
        assert len(host.game.commands) == before, "a click sends no command"
        assert app.pinned == int(units_in(snapshot.view, target)[0]["id"])

        # A drag of the firer to the target gives its fire command, or narrows the list
        # to its commands for that hex when it has more than one.
        chosen = entries_for(legal, firer, target)
        sent = app.drag_to(firer, target)
        assert app.pinned == firer
        if len(chosen) == 1:
            assert sent
            wait_for(client, lambda s: s.frame_id != snapshot.frame_id)
            assert host.game.commands[before]["payload"]["action"] in ("group_add", "group_add_weapon")
        else:
            assert not sent and app.chooser.unit == firer and app.chooser.hex == target

        # A drag back to its own hex gives nothing.
        assert app.drag_to(firer, home) is False
    finally:
        client.stop()
        embedded.stop()
        app.client = None


def test_the_press_and_release_of_the_mouse_select_or_drag(app):
    """The mouse path: a press and a release with no travel is a click, and a press, a
    travel, and a release on another hex is a drag. The test gives the pointer and the hex
    under it, because an offscreen window has no mouse."""
    host = Host(build_engine(SCENARIO), seed=1)
    firer = _to_a_fire(host)
    embedded, client = connect(app, host)
    place = {"pointer": (0.0, 0.0), "hex": None}
    app._pointer = lambda: place["pointer"]
    app.hex_under_pointer = lambda: place["hex"]
    # The test window is 320 pixels wide, so the panel goes narrow to leave a board.
    hud_width, app._hud_width = app._hud_width, 40
    try:
        snapshot = wait_for(client, lambda s: bool(s.legal))
        app.show_snapshot(snapshot)
        legal = list(snapshot.legal)
        home = next(u["hex"] for u in snapshot.view["units"] if u["id"] == firer)
        target = next(h for i in entries_for(legal, firer) for h in (legal[i]["payload"].get("hex"),) if h and h != home)
        stack = [int(u["id"]) for u in units_in(snapshot.view, home)]

        # A press and a release in one place: a click, which only chooses the focus.
        place.update(pointer=(-0.5, 0.0), hex=home)
        app.pinned = None
        before = len(host.game.commands)
        app._drag_start("mouse1")
        app._drag_stop("mouse1")
        assert app.pinned == stack[0]
        assert len(host.game.commands) == before, "a click sends no command"

        # A press on the firer, a travel, and a release on the target: a drag.
        app.pinned = firer
        before = len(host.game.commands)
        app._drag_start("mouse1")
        assert app._carry == firer, "the press holds the unit in focus"
        place.update(pointer=(0.2, 0.3), hex=target)
        app._follow_carry()
        app._drag_stop("mouse1")
        assert app._carry is None and app.pinned == firer
        if len(entries_for(legal, firer, target)) == 1:
            wait_for(client, lambda s: s.frame_id != snapshot.frame_id)
            assert len(host.game.commands) == before + 1
        else:
            assert app.chooser.hex == target
    finally:
        del app._pointer
        del app.hex_under_pointer
        app._hud_width = hud_width
        client.stop()
        embedded.stop()
        app.client = None
