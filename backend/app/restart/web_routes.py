from typing import Annotated
from uuid import UUID

from fastapi import Depends, Header, Request

from app.restart import web
from app.restart.web_models import WebCapture
from app.restart.web_schemas import WebCaptureView, WebSaveCreate, WebSearchCreate, WebSearchView


def install_web_routes(router, settings, get_db, get_actor):
    DB = Annotated[object, Depends(get_db, scope="function")]
    Actor = Annotated[str, Depends(get_actor)]
    Key = Annotated[str | None, Header(alias="Idempotency-Key")]

    @router.post("/knowledge/web-searches", response_model=WebSearchView, status_code=201)
    def search(
        payload: WebSearchCreate, request: Request, actor_id: Actor, db: DB, key: Key = None
    ):
        row = web.search(db, settings, actor_id, str(request.state.request_id), payload, key)
        return web.search_view(db, actor_id, row)

    @router.get("/knowledge/web-searches/{search_id}", response_model=WebSearchView)
    def read(search_id: UUID, request: Request, actor_id: Actor, db: DB):
        web.employee(db, actor_id, str(request.state.request_id))
        return web.search_view(db, actor_id, web.owned_search(db, actor_id, str(search_id)))

    @router.post(
        "/knowledge/web-results/{result_id}/captures",
        response_model=WebCaptureView,
        status_code=201,
    )
    def save(
        result_id: UUID,
        payload: WebSaveCreate,
        request: Request,
        actor_id: Actor,
        db: DB,
        key: Key = None,
    ):
        row = web.save(
            db, settings, actor_id, str(request.state.request_id), str(result_id), payload, key
        )
        return web.capture_view(db, actor_id, row)

    @router.get("/knowledge/web-captures/{capture_id}", response_model=WebCaptureView)
    def capture(capture_id: UUID, request: Request, actor_id: Actor, db: DB):
        web.employee(db, actor_id, str(request.state.request_id))
        return web.capture_view(db, actor_id, db.get(WebCapture, str(capture_id)))
