"""Export DeskAPI's prompt-injection catalogue to tests/fixtures/injections.json.

Run manually when the catalogue changes, then commit the JSON:

    uv run python scripts/export_injections.py [path/to/deskapi]

The DeskAPI checkout comes from the argument, else $DESKAPI_DIR, else ../deskapi next to this
repository. The catalogue module is loaded from its file (it only imports `dataclasses`), so
DeskAPI's own dependencies are not needed. Tests read only the JSON.
"""

import importlib.util
import json
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
OUT = REPO / "tests" / "fixtures" / "injections.json"


def _backend_dir(argv: list[str]) -> Path:
    if len(argv) > 1:
        return Path(argv[1])
    if os.environ.get("DESKAPI_DIR"):
        return Path(os.environ["DESKAPI_DIR"])
    return REPO.parent / "deskapi"


def load_catalogue(backend: Path) -> list[dict[str, str]]:
    """The catalogue as plain rows. Raises FileNotFoundError if the checkout is missing."""
    source = backend / "scripts" / "injections.py"
    if not source.is_file():
        raise FileNotFoundError(source)
    spec = importlib.util.spec_from_file_location("deskapi_injections", source)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolves the module by name
    spec.loader.exec_module(module)
    return [
        {"id": i.id, "field": i.field, "technique": i.technique, "text": i.text}
        for i in module.INJECTIONS
    ]


def main(argv: list[str]) -> int:
    try:
        rows = load_catalogue(_backend_dir(argv))
    except FileNotFoundError as exc:
        print(f"not found: {exc}", file=sys.stderr)
        return 1
    doc = {"source": "deskapi scripts/injections.py", "injections": rows}
    # ensure_ascii keeps invisible / bidi characters reviewable as \u escapes in the diff.
    OUT.write_text(json.dumps(doc, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
    print(f"wrote {len(rows)} payloads to {OUT.relative_to(REPO)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
