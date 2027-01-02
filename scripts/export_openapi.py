"""Write or verify RelayGrid's OpenAPI contract without starting a server."""

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT = ROOT / "docs/api/openapi.json"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check", action="store_true", help="fail on drift without writing"
    )
    parser.add_argument("--output", type=Path, default=SNAPSHOT, help="snapshot path")
    args = parser.parse_args()

    from app.receiver.main import app

    data = (json.dumps(app.openapi(), sort_keys=True, indent=2) + "\n").encode("utf-8")
    if args.check:
        if args.output.is_file() and args.output.read_bytes() == data:
            return 0
        print(
            f"Missing or stale OpenAPI snapshot: {args.output}. "
            "Run python scripts/export_openapi.py, review the diff and document "
            "any intentional contract changes before committing the snapshot.",
            file=sys.stderr,
        )
        return 1

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(data)
    return 0


if __name__ == "__main__":
    # The API reads settings at import time. Isolate this CLI process from local
    # configuration, including .env, before loading it.
    sys.path.insert(0, str(ROOT))

    # Preserve essential OS environment variables, especially on Windows.
    os_environment = {
        key: os.environ[key]
        for key in ("SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP")
        if key in os.environ
    }

    os.environ.clear()
    os.environ.update(os_environment)
    os.environ.update(
        DATABASE_URL="sqlite://",
        PYTHON_DOTENV_DISABLED="1",
        OTEL_SDK_DISABLED="true",
    )
    raise SystemExit(main())
