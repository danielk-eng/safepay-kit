"""Vercel entrypoint: serves the FastAPI app."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from safepay.web import app  # noqa: E402,F401
