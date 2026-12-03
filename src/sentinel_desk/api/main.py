"""Production/local Uvicorn ASGI entrypoint (loads optional .env explicitly)."""

from __future__ import annotations

from dotenv import load_dotenv

from sentinel_desk.api.app import create_app

load_dotenv()
app = create_app()
