"""Trusted adapter feed runner with a durable cursor; no arbitrary URL API."""

import argparse
import json
import os
from time import sleep
from urllib.parse import urlparse
from uuid import uuid4

import httpx
from pydantic import Field, model_validator

from app.core.errors import ApiError
from app.restart import sources
from app.restart.business_schemas import SourceEvent
from app.restart.control import verify_current
from app.restart.database import lock_installation
from app.restart.models import Installation, now
from app.restart.schemas import StrictModel


class FeedPage(StrictModel):
    events: list[SourceEvent] = Field(max_length=1000)
    next_cursor: str | None = Field(default=None, max_length=1000)
    has_more: bool = False

    @model_validator(mode="after")
    def cursor(self):
        if self.has_more and not self.next_cursor:
            raise ValueError("A continuing feed needs a cursor.")
        return self


def poll_once(
    factory, settings, *, connection_id, feed_url, event_token, feed_token, transport=None
):
    # The URL is operator configuration, never a source event or model argument.
    parsed = urlparse(feed_url)
    if (
        parsed.username
        or parsed.password
        or parsed.fragment
        or parsed.scheme != "https"
        and not (
            settings.environment in {"local", "test"}
            and parsed.scheme == "http"
            and parsed.hostname in {"127.0.0.1", "localhost"}
        )
    ):
        raise ApiError(
            400,
            "SOURCE_FEED_CONFIG_INVALID",
            "Use a trusted HTTPS feed or an explicit local test peer.",
        )
    with factory.begin() as db:
        lock_installation(db)
        verify_current(db, settings)
        connection = sources.authenticate(db, connection_id, event_token)
        cursor = connection.cursor
    failure = None
    try:
        with (
            httpx.Client(
                timeout=30, transport=transport, follow_redirects=False, trust_env=False
            ) as client,
            client.stream(
                "GET",
                feed_url,
                params={"cursor": cursor} if cursor else {},
                headers={"Authorization": "Bearer " + feed_token},
            ) as response,
        ):
            if response.status_code != 200:
                raise ValueError("Source unavailable.")
            chunks, size = [], 0
            for chunk in response.iter_bytes():
                size += len(chunk)
                if size > settings.upload_max_bytes * 2:
                    raise ValueError("Source page exceeds configured bounds.")
                chunks.append(chunk)
            page = FeedPage.model_validate_json(b"".join(chunks))
        if page.has_more and page.next_cursor == cursor:
            raise ValueError("Source cursor made no progress.")
        for payload in page.events:
            if str(payload.connection_ref) != connection_id:
                raise ValueError("Feed connection differs.")
            key = "feed-" + sources.digest(settings, payload)
            with factory.begin() as db:
                sources.accept(db, settings, payload, event_token, key, str(uuid4()))
    except (httpx.HTTPError, ValueError, ApiError) as exc:
        failure = exc.code if isinstance(exc, ApiError) else "SOURCE_UNREACHABLE"
    with factory.begin() as db:
        lock_installation(db)
        verify_current(db, settings)
        row = sources.authenticate(db, connection_id, event_token)
        if row.cursor != cursor:
            raise ApiError(409, "SOURCE_CURSOR_CHANGED", "Another poll advanced this connection.")
        row.safe_error = failure
        if not failure:
            row.cursor, row.last_poll_success_at = page.next_cursor, now()
        row.revision += 1
        db.get(Installation, 1).revision += 1
    return {
        "succeeded": failure is None,
        "safe_error": failure,
        "has_more": page.has_more if not failure else False,
    }


def main():
    from app.restart.config import RestartSettings
    from app.restart.database import create_database, sessions, verify_database

    parser = argparse.ArgumentParser(description="Run an operator-configured source feed")
    parser.add_argument("--connection", required=True)
    parser.add_argument("--url-env", required=True)
    parser.add_argument("--event-token-env", required=True)
    parser.add_argument("--feed-token-env", required=True)
    parser.add_argument("--interval-seconds", type=int, default=30)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    if args.interval_seconds < 1:
        parser.error("The interval must be positive.")
    settings = RestartSettings()
    engine = create_database(settings)
    verify_database(engine, settings.instance_id)
    while True:
        result = poll_once(
            sessions(engine),
            settings,
            connection_id=args.connection,
            feed_url=os.environ.get(args.url_env, ""),
            event_token=os.environ.get(args.event_token_env, ""),
            feed_token=os.environ.get(args.feed_token_env, ""),
        )
        if args.once:
            print(json.dumps(result))
            return
        if not result["has_more"]:
            sleep(args.interval_seconds)


if __name__ == "__main__":
    main()
