"""Compatibility import for the current application; no retired routes or schedules."""

from app.restart_main import app

__all__ = ["app"]
