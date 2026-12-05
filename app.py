"""Entrypoint for `uvicorn app:app` and Vercel's FastAPI zero-config runtime."""
from safepay.web import app  # noqa: F401
