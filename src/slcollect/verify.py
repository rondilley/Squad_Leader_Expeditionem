"""The check of a collected game: the save file lines, played again through the core.

The C collector (`collector/`) keeps each game whose key, form, and bounds are good, in
`DIR/incoming/`. The collector host has no rules core, so the workstation plays each game
again on a copy of DIR (`verify_directory`, `sl-cli collect verify`):

    DIR/games/<game_id>.jsonl        a game whose replay gives each recorded hash
    DIR/unverified/<game_id>.jsonl   a game whose replay does not (another package version)
    DIR/refused/<game_id>.jsonl      a game that is not a save file or not a scenario
    DIR/verified.jsonl               one line for each checked game, with the result

A game from a package with other rules or another board gives another hash, so the check
finds it. The header comes from the network, so the check reads it with limits (security
review, 2026-11-28). The board is always the board of the scenario: a header names no file.
The seed is an integer of 0 to 2**63-1, and the switches are a small object of short texts. A
game with no command is not kept. A replay stops at `REPLAY_CPU_SECONDS` of processor time
(`GameTooCostly`), so a game made to find a slow path of the rules cannot hold the check.
"""

from __future__ import annotations

import json
import threading
import time
from collections import OrderedDict
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from slcore.commands import Command
from slhost.savegame import SaveFileError, check_lines
from slhost.server import SOURCE_HUMAN, SOURCE_ROUTE

# The sources of a decision of a person: a command, and the steps of a move to a far hex.
HUMAN_SOURCES = frozenset({SOURCE_HUMAN, SOURCE_ROUTE})
# The engines of the last scenarios, because the build of a board takes seconds. Each engine
# is approximately 100 to 200 MB.
ENGINE_LIMIT = 8
# The processor time of one replay. A real game of 20,000 commands uses approximately 20 s.
REPLAY_CPU_SECONDS = 60.0
# The replay reads the clock of the thread after each group of this many commands.
CLOCK_EVERY = 32
MAX_SEED = 2**63 - 1
MAX_SWITCHES = 32
MAX_SWITCH_TEXT = 64


@dataclass(frozen=True)
class GameCheck:
    game_id: str
    scenario: str
    commands: int
    human_commands: int
    verified: bool
    game_over: bool
    result: str
    reason: str


class GameRejected(ValueError):
    """An upload that the collector does not keep: not a save file, or not a scenario of the collector."""


class GameTooCostly(GameRejected):
    """A replay that used more than `REPLAY_CPU_SECONDS` of processor time."""


def human_count(lines: list[dict[str, Any]]) -> int:
    return sum(1 for line in lines if line.get("source") in HUMAN_SOURCES)


class Verifier:
    """Plays uploaded games again. One engine for each recent scenario, shared by the threads."""

    def __init__(self, scenarios: frozenset[str]) -> None:
        self.scenarios = scenarios
        self._engines: OrderedDict[tuple[str, str | None], Any] = OrderedDict()
        self._lock = threading.Lock()
        self._build_lock = threading.Lock()

    def _engine(self, scenario: str) -> Any:
        from slagents.registry import build_engine

        board = None  # the board of the scenario; a header from the network names no board file
        key = (scenario, board)
        with self._lock:
            if key in self._engines:
                self._engines.move_to_end(key)
                return self._engines[key]
        # One build at a time: five uploads of one new scenario make one engine, not five.
        with self._build_lock:
            with self._lock:
                if key in self._engines:
                    return self._engines[key]
            engine = build_engine(scenario, board)
        with self._lock:
            self._engines[key] = engine
            while len(self._engines) > ENGINE_LIMIT:
                self._engines.popitem(last=False)
        return engine

    def check(self, game: list[dict[str, Any]]) -> GameCheck:
        """The result of the replay. A game that is not a save file is a `GameRejected`; a replay
        that does not agree is `verified` False. A game with no decision of a person is kept
        (computer against computer, owner 2026-11-27), and `human_commands` is 0."""
        try:
            header, lines = check_lines(game, "the uploaded game")
        except SaveFileError as exc:
            raise GameRejected(str(exc)) from exc
        game_id = str(header["game_id"])
        scenario = str(header["scenario"])
        if scenario not in self.scenarios:
            raise GameRejected(f"the scenario {scenario!r} is not a scenario of this collector")
        if not lines:
            raise GameRejected("the game has no command")
        seed = header["seed"]
        if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed <= MAX_SEED:
            raise GameRejected("the seed is not an integer of 0 to 2**63-1")
        switches = header.get("switches") or None
        if switches is not None and not (
            isinstance(switches, dict)
            and len(switches) <= MAX_SWITCHES
            and all(isinstance(k, str) and isinstance(v, str) and len(k) <= MAX_SWITCH_TEXT and len(v) <= MAX_SWITCH_TEXT for k, v in switches.items())
        ):
            raise GameRejected("the switches are not a small object of short texts")
        humans = human_count(lines)
        engine = self._engine(scenario)
        board_name = header.get("board_name")
        if board_name is not None and board_name != engine.board.name:
            return GameCheck(game_id, scenario, len(lines), humans, False, False, "", "the game has a different board")
        try:
            state = engine.new_game(seed, switches)
        except (TypeError, ValueError, KeyError, AttributeError) as exc:
            raise GameRejected(f"the header does not start a game: {type(exc).__name__}") from exc
        start = time.thread_time()
        for index, line in enumerate(lines):
            if index % CLOCK_EVERY == 0 and time.thread_time() - start > REPLAY_CPU_SECONDS:
                raise GameTooCostly(f"the replay used more than {REPLAY_CPU_SECONDS:.0f} s of processor time at command {index}")
            if state.game_over:
                return GameCheck(game_id, scenario, len(lines), humans, False, True, state.result, f"command {index} is after the end of the game")
            frame = engine.legal_commands(state)
            try:
                command_id = str(line.get("command_id") or Command.from_payload(line["payload"]).id)
            except (KeyError, TypeError, ValueError, AttributeError) as exc:
                return GameCheck(game_id, scenario, len(lines), humans, False, False, "", f"command {index} has no valid payload: {type(exc).__name__}")
            legal = frame.by_id(command_id)
            if legal is None:
                return GameCheck(game_id, scenario, len(lines), humans, False, False, "", f"command {index} is not legal in the replay")
            state, _ = engine.apply(state, legal.command, frame)
            if engine.hash_state(state) != line["hash"]:
                return GameCheck(game_id, scenario, len(lines), humans, False, False, "", f"command {index} gives another hash")
        return GameCheck(game_id, scenario, len(lines), humans, True, bool(state.game_over), str(state.result or ""), "")



def scenario_names() -> frozenset[str]:
    """The scenarios that the package can play: each scenario file of `sldata`."""
    from importlib import resources

    folder = resources.files("sldata").joinpath("scenarios")
    return frozenset(p.name[: -len(".json")] for p in folder.iterdir() if p.name.endswith(".json"))


def verify_directory(data: Path, log=print) -> dict[str, int]:
    """Play again each game of `data/incoming` that changed since its last check, and put a
    copy in games/, unverified/, or refused/. Gives the counts."""
    incoming = Path(data) / "incoming"
    verifier = Verifier(scenario_names())
    counts = {"verified": 0, "unverified": 0, "refused": 0, "same": 0}
    record = Path(data) / "verified.jsonl"
    for path in sorted(incoming.glob("*.jsonl")):
        text = path.read_text(encoding="utf-8")
        targets = {part: Path(data) / part / path.name for part in ("games", "unverified", "refused")}
        if any(t.exists() and t.read_text(encoding="utf-8") == text for t in targets.values()):
            counts["same"] += 1
            continue
        try:
            game = [json.loads(line) for line in text.splitlines() if line.strip()]
            result = verifier.check(game)
            part = "games" if result.verified else "unverified"
            row = {**asdict(result), "folder": part}
        except (GameRejected, ValueError, SaveFileError) as exc:
            part = "refused"
            row = {"game_id": path.stem, "folder": part, "reason": str(exc)}
        for other in targets.values():
            other.unlink(missing_ok=True)
        targets[part].parent.mkdir(parents=True, exist_ok=True)
        targets[part].write_text(text, encoding="utf-8")
        with record.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({**row, "checked": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}, sort_keys=True) + "\n")
        counts["verified" if part == "games" else part] += 1
        log(f"{path.stem}: {part}" + (f" ({row.get('reason')})" if row.get("reason") else ""))
    return counts
