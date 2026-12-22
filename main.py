"""Sandbox entrypoint for predicted-crypto-race-01.

Copies the bind receipt PREDICTED.json to /output/PREDICTED.json.
Runs offline with the Python standard library only; no secrets, no network.
The live trading bot is bot.py and runs on the entrant's own machine.
"""

from pathlib import Path
import shutil
import sys


def find_receipt() -> Path:
    here = Path(__file__).resolve().parent
    candidates = [
        Path("/bot/PREDICTED.json"),
        here / "PREDICTED.json",
        Path.cwd() / "PREDICTED.json",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError("PREDICTED.json not found in /bot, script dir, or cwd")


def main() -> int:
    source = find_receipt()
    output_dir = Path("/output")
    output_dir.mkdir(parents=True, exist_ok=True)
    target = output_dir / "PREDICTED.json"
    data = source.read_bytes()
    if not data:
        raise ValueError("PREDICTED.json is empty")
    target.write_bytes(data)
    if target.read_bytes() != data:
        raise IOError("copied PREDICTED.json differs from source")
    print(f"copied {source} -> {target} ({len(data)} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
