"""ASGI entry point: uvicorn featurestore.main:app (migrations run once in `serve` before workers start)."""
from .api import create_app

app = create_app(run_migrations=False)
