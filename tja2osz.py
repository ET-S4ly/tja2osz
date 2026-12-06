"""Run the converter directly from a source checkout."""

from pathlib import Path

from tja2osz.cli import console_main


if __name__ == "__main__":
    raise SystemExit(console_main(default_directory=Path(__file__).resolve().parent))
