from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from repo_cartographer.analyzer import build_demo_repo_map, clone_and_analyze_github
from repo_cartographer.config import Settings
from repo_cartographer.narrator import ArchitectureNarrator
from repo_cartographer.store import MapStore

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger(__name__)

TEMPLATES_DIR = Path(__file__).parent / "templates"


class MapGithubRequest(BaseModel):
    repo: str


class AskMapRequest(BaseModel):
    question: str
    focused_node_id: str | None = None


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or Settings()
    store = MapStore(cfg.db_path)
    narrator = ArchitectureNarrator(cfg)
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        store.init()
        logger.info("Cartographer SQLite ready at %s", cfg.db_path)
        yield

    app = FastAPI(title="repo-cartographer", version="0.1.0", lifespan=lifespan)
    app.state.settings = cfg
    app.state.store = store
    app.state.narrator = narrator

    gate_cookie_name = "cartographer_gate"
    gate_bypass_prefixes = ("/api/health", "/unlock")

    def _expected_gate_token() -> str:
        return hmac.new(
            cfg.site_passcode.encode("utf-8"),
            b"repo-cartographer-access-gate-v1",
            hashlib.sha256,
        ).hexdigest()

    @app.middleware("http")
    async def passcode_gate_middleware(request: Request, call_next):
        if not cfg.passcode_enabled:
            return await call_next(request)
        path = request.url.path
        if any(path == p or path.startswith(p + "/") for p in gate_bypass_prefixes):
            return await call_next(request)
        cookie_val = request.cookies.get(gate_cookie_name, "")
        if hmac.compare_digest(cookie_val, _expected_gate_token()):
            return await call_next(request)
        if path.startswith("/api/"):
            return JSONResponse({"detail": "Passcode required"}, status_code=401)
        next_target = path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse(url=f"/unlock?next={next_target}", status_code=303)

    @app.get("/unlock", response_class=HTMLResponse)
    async def unlock_page(
        request: Request,
        next: str = Query(default="/"),
        error: int = Query(default=0),
    ) -> HTMLResponse:
        safe_next = next if next.startswith("/") and not next.startswith("//") else "/"
        return templates.TemplateResponse(
            request=request,
            name="unlock.html",
            context={"next_url": safe_next, "error": bool(error)},
        )

    @app.post("/unlock")
    async def unlock_submit(
        request: Request,
        passcode: str = Form(...),
        next: str = Form("/"),
    ) -> RedirectResponse:
        safe_next = next if next.startswith("/") and not next.startswith("//") else "/"
        if not cfg.passcode_enabled or hmac.compare_digest(passcode.strip(), cfg.site_passcode.strip()):
            resp = RedirectResponse(url=safe_next, status_code=303)
            is_https = (
                request.url.scheme == "https"
                or request.headers.get("x-forwarded-proto", "").lower() == "https"
            )
            resp.set_cookie(
                key=gate_cookie_name,
                value=_expected_gate_token(),
                max_age=60 * 60 * 24 * 30,
                httponly=True,
                samesite="lax",
                secure=is_https,
            )
            return resp
        return RedirectResponse(url=f"/unlock?error=1&next={safe_next}", status_code=303)

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(
            request=request,
            name="index.html",
            context={
                "llm_configured": cfg.llm_configured,
                "llm_model": cfg.llm_model,
            },
        )

    @app.get("/api/health")
    async def api_health() -> dict[str, Any]:
        maps = store.list_maps(limit=100)
        return {
            "status": "ok",
            "llm_configured": cfg.llm_configured,
            "passcode_enabled": cfg.passcode_enabled,
            "model": cfg.llm_model,
            "maps_count": len(maps),
        }

    @app.get("/api/maps")
    async def api_list_maps() -> list[dict[str, Any]]:
        return store.list_maps(limit=25)

    @app.get("/api/maps/{map_id}")
    async def api_get_map(map_id: int) -> dict[str, Any]:
        item = store.get_map(map_id)
        if not item:
            raise HTTPException(status_code=404, detail="Map not found")
        return item

    @app.delete("/api/maps/{map_id}")
    async def api_delete_map(map_id: int) -> dict[str, bool]:
        if not store.delete_map(map_id):
            raise HTTPException(status_code=404, detail="Map not found")
        return {"deleted": True}

    @app.post("/api/maps/demo")
    async def api_map_demo() -> dict[str, Any]:
        graph = await asyncio.to_thread(build_demo_repo_map)
        brief, model_used = await narrator.generate_brief(graph)
        map_id = store.save_map(graph=graph, brief=brief, model_used=model_used)
        item = store.get_map(map_id)
        assert item is not None
        return item

    @app.post("/api/maps/github")
    async def api_map_github(body: MapGithubRequest) -> dict[str, Any]:
        try:
            graph = await asyncio.to_thread(
                clone_and_analyze_github,
                body.repo,
                max_files=cfg.max_files,
                timeout_seconds=cfg.clone_timeout_seconds,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        brief, model_used = await narrator.generate_brief(graph)
        map_id = store.save_map(graph=graph, brief=brief, model_used=model_used)
        item = store.get_map(map_id)
        assert item is not None
        return item

    @app.post("/api/maps/{map_id}/ask")
    async def api_ask_map(map_id: int, body: AskMapRequest) -> dict[str, Any]:
        item = store.get_map(map_id)
        if not item:
            raise HTTPException(status_code=404, detail="Map not found")
        q = body.question.strip()
        if not q:
            raise HTTPException(status_code=400, detail="Question cannot be empty.")
        answer, tokens = await narrator.answer_question(
            item["graph"],
            q,
            focused_node_id=body.focused_node_id,
        )
        return store.add_qa(map_id=map_id, question=q, answer=answer, total_tokens=tokens)

    return app


app = create_app()


def run() -> None:
    cfg = Settings()
    uvicorn.run(
        "repo_cartographer.main:app",
        host=cfg.app_host,
        port=cfg.app_port,
        reload=False,
    )


if __name__ == "__main__":
    run()
