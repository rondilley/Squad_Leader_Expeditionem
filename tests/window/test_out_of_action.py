"""A weapon out of action: the counter, the overlay, and the text (rules 18.1, 18.2, 38.1, 38.2).

A weapon that waits for a repair shows a dark band with brass print. A weapon that is out
for the game shows an oxblood band with cream print. In the Rally Phase, a hex where the
legal list names a repair gets a brass wash, and a weapon lost for the game leaves an
oxblood wash on the hex where the player last saw it. The tests read real views of the
host where a view is the input.
"""

from __future__ import annotations

import os
from types import SimpleNamespace

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")

import pygame
import pytest

from slcli.play import build_engine
from slcore import view
from slcore.commands import Command
from slhost.server import Host
from slwindow import counters, theme, unitinfo
from slwindow.overlay import TONE_LOST, TONE_REPAIR, Tracker, repair_shades


@pytest.fixture(scope="module")
def mmg():
    game = Host(build_engine("lib01_grain_office"), seed=1).game
    units = {u["id"]: u for u in view.build(game.state, game.engine.types, 0)["units"]}
    return dict(units[8], hex="C4")


@pytest.fixture(scope="module")
def armour():
    engine = build_engine("s04_armor_probe")
    state = engine.new_game(1)
    vehicle = next(u for u in state.units if u.kind == "vehicle" and engine.types[u.type_key].gun)
    return engine, state, vehicle


def _vehicle_view(engine, state, vehicle, **changes):
    state = state.with_unit(vehicle.with_(**changes))
    doc = view.build(state, engine.types, vehicle.player)
    return dict(next(u for u in doc["units"] if u["id"] == vehicle.id), hex="C4", facing=0)


def test_the_view_says_which_vehicle_weapon_is_out_and_which_is_out_for_the_game(armour):
    engine, state, vehicle = armour
    unit = _vehicle_view(engine, state, vehicle, mg_malfunction=True, disabled=True)
    assert (unit["malfunction"], unit["disabled"], unit["mg_malfunction"], unit["mg_disabled"]) == (False, True, True, False)
    # An infantry document is the one it was: no vehicle field goes in it.
    squad = next(u for u in view.build(state, engine.types, 0)["units"] if u["kind"] == "squad")
    assert "disabled" not in squad and "mg_malfunction" not in squad


def test_the_bands_of_each_state(mmg, armour):
    engine, state, vehicle = armour
    assert counters.out_of_action(mmg) == []
    assert counters.out_of_action(dict(mmg, malfunction=True)) == [("Repair 1", False)]
    assert counters.out_of_action(_vehicle_view(engine, state, vehicle)) == []
    assert counters.out_of_action(_vehicle_view(engine, state, vehicle, malfunction=True)) == [("Gun: repair 1", False)]
    both = _vehicle_view(engine, state, vehicle, malfunction=True, disabled=True, mg_malfunction=True)
    assert counters.out_of_action(both) == [("Gun out", True), ("MG: repair 1", False)]
    # A wreck has its own reverse, with no band.
    assert counters.out_of_action(dict(both, wreck=True)) == []


def _colours(draw, unit, size: int = 96) -> set:
    pygame.init()
    surface = pygame.Surface((size * 2, size * 2))
    surface.fill((92, 112, 72))
    font = pygame.font.Font(None, 14)
    draw(surface, unit, size, size, size, font, font, shadow=False)
    return {surface.get_at((x, y))[:3] for x in range(0, size * 2, 2) for y in range(0, size * 2, 2)}


def test_a_broken_weapon_shows_the_repair_band_and_a_lost_vehicle_gun_the_oxblood_band(mmg, armour):
    engine, state, vehicle = armour
    assert theme.OUT_REPAIR_BAND not in _colours(counters._counter, mmg)
    assert theme.OUT_REPAIR_BAND in _colours(counters._counter, dict(mmg, malfunction=True))
    plain = _colours(counters._vehicle, _vehicle_view(engine, state, vehicle))
    assert theme.OUT_REPAIR_BAND not in plain and theme.OUT_LOST_BAND not in plain
    broken = _colours(counters._vehicle, _vehicle_view(engine, state, vehicle, malfunction=True))
    assert theme.OUT_REPAIR_BAND in broken and theme.OUT_LOST_BAND not in broken
    lost = _colours(counters._vehicle, _vehicle_view(engine, state, vehicle, disabled=True))
    assert theme.OUT_LOST_BAND in lost and theme.OUT_REPAIR_BAND not in lost


def test_the_3d_texture_changes_when_a_vehicle_weapon_goes_out(armour):
    pytest.importorskip("panda3d")
    from slwindow3d.counters import _unit_key

    engine, state, vehicle = armour
    keys = {
        _unit_key(_vehicle_view(engine, state, vehicle, **changes))
        for changes in ({}, {"mg_malfunction": True}, {"disabled": True}, {"mg_disabled": True})
    }
    assert len(keys) == 4


def _snapshot(units, legal=(), log=()):
    return SimpleNamespace(view={"units": units}, legal=list(legal), log=list(log), active=0, phase="rally")


def test_a_hex_with_a_repair_in_the_legal_list_has_the_brass_wash():
    squad = {"id": 3, "kind": "squad", "hex": "C4", "carrier": None, "own": True}
    weapon = {"id": 8, "kind": "sw", "hex": "C4", "carrier": 3, "own": True, "malfunction": True}
    tank = {"id": 20, "kind": "vehicle", "hex": "F2", "carrier": None, "own": True, "malfunction": True}
    units = {3: squad, 8: weapon, 20: tank}
    legal = [
        {"id": "a", "payload": {"action": "repair", "weapon": 8}},
        {"id": "b", "payload": {"action": "afv_repair", "units": [20], "armament": "main"}},
        {"id": "c", "payload": {"action": "rally", "units": [3]}},
    ]
    assert sorted(repair_shades(legal, units)) == [("C4", TONE_REPAIR), ("F2", TONE_REPAIR)]
    overlay = Tracker().update(_snapshot(list(units.values()), legal), 1.0)
    assert overlay.shades.get("C4") == TONE_REPAIR and overlay.shades.get("F2") == TONE_REPAIR
    # With no repair in the legal list, no wash.
    assert TONE_REPAIR not in Tracker().update(_snapshot(list(units.values()), legal[2:]), 1.0).shades.values()


def test_a_weapon_lost_for_the_game_marks_the_hex_where_the_player_last_saw_it():
    squad = {"id": 3, "kind": "squad", "hex": "C4", "carrier": None, "own": True}
    weapon = {"id": 8, "kind": "sw", "hex": "C4", "carrier": 3, "own": True, "malfunction": True}
    tracker = Tracker()
    tracker.update(_snapshot([squad, weapon], log=[{"seq": 0, "kind": "phase", "data": {}}]), 1.0)
    tracker.update(_snapshot([squad, weapon]), 1.5)
    # Rule 18.2: a six removes the weapon, so the next view has no counter for it.
    log = [{"seq": 1, "kind": "weapon_removed", "data": {"weapon": 8, "die": 6}}]
    overlay = tracker.update(_snapshot([squad], log=log), 2.0)
    assert overlay.shades.get("C4") == TONE_LOST
    assert tracker.update(_snapshot([squad], log=log), 2.0 + 5.0).shades.get("C4") is None, "the wash goes after a few seconds"

    # A player who never saw the weapon (it was below a concealment counter) gets no mark.
    blind = Tracker()
    blind.update(_snapshot([], log=[{"seq": 0, "kind": "phase", "data": {}}]), 1.0)
    assert TONE_LOST not in blind.update(_snapshot([], log=log), 2.0).shades.values()


def test_a_vehicle_weapon_out_for_the_game_marks_the_hex_of_the_vehicle():
    tank = {"id": 20, "kind": "vehicle", "hex": "F2", "carrier": None, "own": True, "disabled": True}
    tracker = Tracker()
    tracker.update(_snapshot([tank], log=[{"seq": 0, "kind": "phase", "data": {}}]), 1.0)
    log = [{"seq": 1, "kind": "afv_disabled", "data": {"unit": 20, "weapon": "main", "die": 6}}]
    assert tracker.update(_snapshot([tank], log=log), 2.0).shades.get("F2") == TONE_LOST


def test_the_text_says_what_a_repair_can_do(mmg, armour):
    engine, state, vehicle = armour
    lines = unitinfo.state_lines(dict(mmg, malfunction=True))
    assert any("out of action until a repair" in line and "a 6 loses it for the game" in line for line in lines)
    unit = _vehicle_view(engine, state, vehicle, malfunction=True, mg_disabled=True)
    lines = unitinfo.state_lines(unit)
    assert any(line.startswith("The main gun is out of action until a repair.") for line in lines)
    assert "The machine guns are out of action for the rest of the game." in lines

    from slcore.frame import LegalCommand
    from slhost import annotate

    engine = build_engine("lib01_grain_office")
    game_state = engine.new_game(1)
    repair = Command("repair", weapon=8)
    label = annotate.command_label(game_state, LegalCommand(repair.id, repair), annotate.Names(), 0, frozenset())
    assert label.startswith("repair ") and label.endswith(" (a 1 repairs it, a 6 loses it for the game)")
    tank_repair = Command("afv_repair", units=(vehicle.id,), extra=(("armament", "main"),))
    label = annotate.command_label(state, LegalCommand(tank_repair.id, tank_repair), annotate.Names(), 0, frozenset())
    assert label.startswith("repair the main armament of ") and label.endswith("(a 1 repairs it, a 6 puts it out for the game)")


def test_the_menu_of_each_unit_that_can_repair_shows_the_repair():
    """Rule 18.2: an unbroken unit of the side in the hex of the weapon can repair it. The
    entry names only the weapon, so the menu finds its units from the view."""
    from slwindow import unitmenu

    view_doc = {
        "units": [
            {"id": 3, "kind": "squad", "type": "4-4-7", "hex": "C4", "carrier": None, "own": True},
            {"id": 4, "kind": "squad", "type": "4-4-7", "hex": "C4", "carrier": None, "own": True},
            {"id": 5, "kind": "squad", "type": "4-4-7", "hex": "D4", "carrier": None, "own": True},
            {"id": 8, "kind": "sw", "type": "MMG", "hex": "C4", "carrier": 3, "own": True, "malfunction": True},
            {"id": 9, "kind": "sw", "type": "LMG", "hex": "D4", "carrier": None, "own": True, "malfunction": True},
        ]
    }
    legal = [
        {"id": "a", "action": "repair", "payload": {"action": "repair", "weapon": 8}, "label": "repair MMG", "units": []},
        {"id": "b", "action": "repair", "payload": {"action": "repair", "weapon": 9}, "label": "repair LMG", "units": []},
    ]

    def commands(unit_id):
        return [r.index for r in unitmenu.rows(view_doc, legal, unit_id) if r.kind == unitmenu.ROW_COMMAND]

    assert commands(3) == [0], "the carrier repairs its weapon"
    assert commands(8) == [0], "the weapon itself"
    assert commands(4) == [], "a carried weapon is the work of its carrier"
    assert commands(5) == [1], "a unit in the hex of a weapon that no unit carries"
    assert commands(9) == [1]
