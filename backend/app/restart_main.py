"""Run explicitly with uvicorn app.restart_main:app; never imports app.main."""

from app.restart.application import create_app

app = create_app()
