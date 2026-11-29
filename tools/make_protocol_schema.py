"""Write the shared protocol schema from `slhost.protocol` (Slice 9 item 5).

`src/slhost/protocol.py` is the one source of the message names, the error codes, the
terminal codes, the statuses, the controllers, the seat names, and the field names of
each message. This tool writes `src/slhost/protocol_schema.json` from `protocol.schema()`:
the schema as JSON, for a reader in any language.

Run it after a change to `protocol.py`:

    python tools/make_protocol_schema.py

`--check` writes nothing. It gives exit code 1 when a file is not current.
`tests/arch/test_protocol_schema.py` does the same comparison.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from slhost import protocol  # noqa: E402

JSON_PATH = ROOT / "src" / "slhost" / "protocol_schema.json"


def json_text() -> str:
    return json.dumps(protocol.schema(), indent=2, sort_keys=False) + "\n"


def rendered() -> dict[Path, str]:
    """The text of each generated file, keyed by its path."""
    return {JSON_PATH: json_text()}


def stale(files: dict[Path, str]) -> list[Path]:
    """The generated files that are missing or different from `files`."""
    out = []
    for path, text in files.items():
        try:
            current = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            out.append(path)
            continue
        if current != text:
            out.append(path)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="write nothing; exit 1 if a file is not current")
    args = parser.parse_args(argv)
    files = rendered()
    if args.check:
        old = stale(files)
        for path in old:
            print(f"ERROR: {path.relative_to(ROOT)} is not current; run python tools/make_protocol_schema.py")
        return 1 if old else 0
    for path, text in files.items():
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        except OSError as exc:
            print(f"ERROR: cannot write {path}: {exc}", file=sys.stderr)
            return 2
        print(f"wrote {path.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
