"""Token-free loopback API used by the automatic Chrome extension."""

import re
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .downloader import DownloadError, Downloader
from .media import is_media_candidate, media_content_type
from .paths import normalize_url, resource_path, subfolder_path, website_folder
from .store import Store


class SessionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    page_url: str = Field(min_length=1, max_length=16384)
    title: str = Field(default="", max_length=500)


class ResourceInput(BaseModel):
    url: str = Field(min_length=1, max_length=16384)
    page_url: str = Field(default="", max_length=16384)
    kind: str = Field(default="other", max_length=40)
    source: str = Field(default="dom", max_length=40)


class BatchInput(BaseModel):
    resources: list[ResourceInput] = Field(min_length=1, max_length=300)
    base_url: str = Field(default="", max_length=16384)


def create_app(output_root: Path, database: Path, concurrency: int = 4,
               max_bytes: int = 250 * 1024 * 1024, port: int = 8765,
               transport: httpx.AsyncBaseTransport | None = None, subfolder: str = "") -> FastAPI:
    output_root = output_root.resolve()
    configured_parent = subfolder_path(output_root, subfolder)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        output_root.mkdir(parents=True, exist_ok=True)
        store = Store(database)
        store.rebase_sessions(configured_parent)
        downloader = Downloader(store, max_bytes, concurrency, transport, f"http://127.0.0.1:{port}")
        app.state.store = store
        app.state.downloader = downloader
        await downloader.start()
        try:
            yield
        finally:
            await downloader.stop()
            store.close()

    app = FastAPI(title="Calier", version="1.3.0", lifespan=lifespan,
                  docs_url="/docs", redoc_url=None)
    app.add_middleware(CORSMiddleware, allow_origin_regex=r"chrome-extension://[a-p]{32}",
                       allow_methods=["GET", "POST", "PUT", "OPTIONS"],
                       allow_headers=["X-Calier-Client", "Content-Type"],
                       expose_headers=["Content-Disposition"])
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "[::1]", "testserver"])

    @app.middleware("http")
    async def validate_origin(request: Request, call_next):
        origin = request.headers.get("origin")
        # Reject ordinary websites even if they can reach loopback.
        if origin and not re.fullmatch(r"chrome-extension://[a-p]{32}", origin):
            return Response("Only Chrome extension origins are allowed.", status_code=403)
        # A non-secret custom header prevents ordinary forms/simple web requests
        # from issuing API commands. Local clients and the extension need no token.
        if request.url.path.startswith("/api/") and request.method != "OPTIONS":
            if request.headers.get("x-calier-client") != "extension":
                return Response("Missing Calier client header.", status_code=403)
        if request.headers.get("access-control-request-private-network") == "true" and request.method == "OPTIONS":
            response = await call_next(request)
            response.headers["Access-Control-Allow-Private-Network"] = "true"
            return response
        return await call_next(request)

    def get_session(session_id: str):
        session = app.state.store.session(session_id)
        if session is None:
            raise HTTPException(404, "Capture session not found.")
        return session

    @app.get("/health")
    async def health():
        return {"name": "Calier", "version": "1.3.0", "status": "ok"}

    @app.get("/api/info")
    async def info():
        return {"output_root": str(output_root), "subfolder": subfolder,
                "max_file_bytes": max_bytes, "concurrency": concurrency}

    @app.post("/api/sessions", status_code=201)
    async def create_session(body: SessionInput, response: Response):
        if body.id and (existing := app.state.store.session(body.id)):
            response.status_code = 200
            return existing
        try:
            page_url = normalize_url(body.page_url)
            folder = website_folder(configured_parent, page_url)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        session_id = body.id or uuid4().hex
        return app.state.store.create_session(page_url, body.title, folder, session_id)

    @app.post("/api/sessions/{session_id}/resources")
    async def enqueue(session_id: str, body: BatchInput):
        session = get_session(session_id)
        valid, rejected, ignored = [], [], 0
        for index, resource in enumerate(body.resources):
            try:
                base_url = normalize_url(body.base_url or resource.page_url or session["page_url"], session["page_url"])
                url = normalize_url(resource.url, base_url)
                app.state.downloader.check_target(url)
                if not is_media_candidate(url, resource.kind):
                    ignored += 1
                    continue
                page_url = normalize_url(resource.page_url or session["page_url"], base_url)
                valid.append({"url": url, "page_url": page_url, "kind": resource.kind, "source": resource.source})
            except (ValueError, DownloadError) as exc:
                rejected.append({"index": index, "error": str(exc)})
        accepted, duplicates = app.state.store.enqueue(session_id, valid)
        app.state.downloader.notify()
        return {"accepted": len(accepted), "duplicates": duplicates, "ignored": ignored, "rejected": rejected}

    @app.get("/api/sessions/{session_id}")
    async def status(session_id: str, limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0)):
        get_session(session_id)
        return app.state.store.snapshot(session_id, limit, offset)

    @app.post("/api/sessions/{session_id}/retry")
    async def retry(session_id: str):
        get_session(session_id)
        count = app.state.store.retry(session_id)
        app.state.downloader.notify()
        return {"retried": count}

    @app.get("/api/sessions/{session_id}/manifest")
    async def manifest(session_id: str):
        get_session(session_id)
        return Response(app.state.store.manifest(session_id), media_type="application/json",
                        headers={"Content-Disposition": f'attachment; filename="calier-{session_id}.json"'})

    @app.get("/api/sessions/{session_id}/browser-fallbacks")
    async def browser_fallbacks(session_id: str):
        get_session(session_id)
        return app.state.store.browser_fallbacks(session_id)

    @app.post("/api/sessions/{session_id}/uploads")
    async def begin_upload(session_id: str, body: ResourceInput):
        session = get_session(session_id)
        try:
            url = body.url
            if url.startswith("blob:"):
                if not re.fullmatch(r"blob:null/[0-9a-f-]{36}", url):
                    normalize_url(url[5:])
            elif url.startswith("data:"):
                if not re.fullmatch(r"data:(?:image|video)/[\w.+-]+;sha256=[0-9a-f]{64}", url):
                    raise ValueError("Invalid inline media reference.")
            else:
                url = normalize_url(url)
                app.state.downloader.check_target(url)
            if not is_media_candidate(url, body.kind):
                raise ValueError("Only image and video uploads are supported.")
            page_url = normalize_url(body.page_url or session["page_url"])
        except (ValueError, DownloadError) as exc:
            raise HTTPException(422, str(exc)) from exc
        job = app.state.store.begin_upload(session_id, {"url": url, "page_url": page_url,
            "kind": body.kind, "source": body.source})
        if job["status"] in {"queued", "downloading"}:
            raise HTTPException(409, "URL download is still in progress.")
        return job

    @app.put("/api/sessions/{session_id}/uploads/{job_id}")
    async def receive_upload(session_id: str, job_id: str, request: Request):
        session = get_session(session_id)
        job = app.state.store.job(job_id)
        if not job or job["session_id"] != session_id:
            raise HTTPException(404, "Media upload not found.")
        if job["status"] == "completed":
            return job
        if job["status"] != "receiving":
            raise HTTPException(409, "Media upload is not ready.")
        content_type = media_content_type(request.headers.get("content-type", ""), job["url"])
        if content_type is None:
            app.state.store.update(job_id, status="skipped", error=None)
            raise HTTPException(415, "Only image and video bodies are supported.")
        destination = resource_path(Path(session["folder"]), job["url"], content_type)
        temporary = destination.with_name(destination.name + "." + job_id + ".part")
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            size = 0
            with temporary.open("wb") as output:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > max_bytes:
                        raise HTTPException(413, "Media exceeds the configured file size limit.")
                    output.write(chunk)
            if not size:
                raise HTTPException(422, "Media body is empty.")
            temporary.replace(destination)
            app.state.store.update(job_id, status="completed", path=str(destination),
                                   bytes=size, content_type=content_type, error=None)
        except BaseException:
            app.state.store.update(job_id, status="failed", error="Browser media transfer was interrupted.")
            raise
        finally:
            temporary.unlink(missing_ok=True)
        return app.state.store.job(job_id)

    return app
