#!/bin/sh
set -eu

# Initialization and migrations stay explicit; startup cannot mutate a legacy DB.
exec uvicorn app.restart_main:app --host 0.0.0.0 --port 8000 --no-access-log
