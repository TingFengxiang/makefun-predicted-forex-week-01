"""Copy the opaque make.fun bind receipt into the sandbox output."""

import os
from pathlib import Path
import shutil
import sys


def main():
    try:
        source = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot")) / "PREDICTED.json"
        if source == Path("/bot/PREDICTED.json") and not source.exists():
            source = Path(__file__).resolve().with_name("PREDICTED.json")
        output = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
        output.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, output / source.name)
    except (OSError, ValueError) as exc:
        print(f"Receipt copy failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
