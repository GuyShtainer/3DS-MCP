"""Constants shared by the tests under tests/link/ (a plain module: never import from conftest). Throwaway key only."""

from pathlib import Path

HOST_DIR = Path(__file__).resolve().parents[2] / "rosalina-mcp" / "host"
KEY = bytes(range(32))
KEY_HEX = KEY.hex()
