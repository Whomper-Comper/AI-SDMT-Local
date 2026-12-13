"""FastAPI backend for the local Discord chat browser (bound to 127.0.0.1)."""
from __future__ import annotations

import os
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Iterator

from fastapi import Body, Depends, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from ..colab import exporter
from ..pipeline.archive import archive_files, is_archive_file
from ..storage import db

STATIC = Path(__file__).parent / "static"
LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1"}


def project_root() -> Path:
    env = os.environ.get("DISCORD_AI_ROOT")
    return Path(env).resolve() if env else Path(__file__).resolve().parents[3]


class Jobs:
    """Tiny in-process background job tracker."""

    def __init__(self) -> None:
        self.items: dict[str, dict] = {}
        self.lock = threading.Lock()

    def start(self, kind: str, label: str, fn) -> str:
        job_id = uuid.uuid4().hex[:10]
        job = {"id": job_id, "kind": kind, "label": label, "status": "running", "progress": {},
               "result": None, "error": None, "started": time.time(), "finished": None}
        with self.lock:
            self.items[job_id] = job

        def update(progress: Any) -> None:
            job["progress"] = progress if isinstance(progress, dict) else {"message": str(progress)}

        def run() -> None:
            try:
                job["result"] = fn(update)
                job["status"] = "done"
            except Exception as exc:  # surfaced to the UI
                job["status"] = "error"
                job["error"] = str(exc)
            finally:
                job["finished"] = time.time()

        threading.Thread(target=run, daemon=True, name=f"job-{job_id}").start()
        return job_id

    def all(self) -> list[dict]:
        with self.lock:
            return sorted(self.items.values(), key=lambda j: j["started"], reverse=True)[:30]


class ChannelPatch(BaseModel):
    name: str | None = None
    category: str | None = None
    notes: str | None = None
    excluded: bool | None = None


class UserPatch(BaseModel):
    allowlisted: bool | None = None
    excluded: bool | None = None
    notes: str | None = None


class BulkBody(BaseModel):
    action: str
    rids: list[int] | None = None
    filters: dict | None = None
    value: int | None = None


class ImportBody(BaseModel):
    path: str
    force: bool = False


class NameBody(BaseModel):
    name: str
    description: str = ""


class ItemBody(BaseModel):
    item_type: str
    item_id: str
    mode: str = "include"


class ChannelTagBody(BaseModel):
    channel_id: str
    on: bool = True


class ExportBody(BaseModel):
    name: str = "discord_run"
    channel_ids: list[str] = Field(default_factory=list)
    collection_id: int | None = None
    allow_user_ids: list[str] = Field(default_factory=list)
    exclude_user_ids: list[str] = Field(default_factory=list)
    target_user_id: str | None = None
    tag_ids: list[int] = Field(default_factory=list)
    starred_only: bool = False
    date_from: str | None = None
    date_to: str | None = None
    mode: str = "hybrid"
    validation_percent: float = 5.0
    sample_rate: float = 1.0
    gpu_preset: str = "colab_t4"
    model_id: str | None = None
    transfer_mode: str = "drive"
    drive_dir: str | None = None
    drive_subdir: str = "discord_ai_trainer"
    epochs: float = 1.0


def create_app(root: Path | None = None) -> FastAPI:
    root = Path(root) if root else project_root()
    data_dir = root / "data"
    db_path = Path(os.environ.get("DISCORD_AI_DB") or data_dir / "catalog.sqlite3")
    raw_dir = data_dir / "raw"
    exports_dir = data_dir / "colab_exports"
    jobs = Jobs()
    app = FastAPI(title="Discord AI Trainer", docs_url=None, redoc_url=None, openapi_url=None)

    def get_conn() -> Iterator[sqlite3.Connection]:
        conn = db.connect(db_path)
        try:
            yield conn
        finally:
            conn.close()

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        host = (request.headers.get("host") or "").rsplit(":", 1)[0] if not (request.headers.get("host") or "").startswith("[") \
            else "[::1]"
        if host not in LOCAL_HOSTS:
            return JSONResponse({"detail": "Local access only"}, status_code=403)
        origin = request.headers.get("origin")
        if request.method not in ("GET", "HEAD", "OPTIONS") and origin:
            origin_host = re.sub(r"^https?://", "", origin).rsplit(":", 1)[0]
            if origin_host not in LOCAL_HOSTS:
                return JSONResponse({"detail": "Cross-origin request blocked"}, status_code=403)
        return await call_next(request)

    # ---- misc ------------------------------------------------------------
    @app.get("/api/health")
    def health():
        return {"ok": True, "app": "discord-ai-trainer"}

    @app.get("/api/stats")
    def get_stats(conn: sqlite3.Connection = Depends(get_conn)):
        result = db.stats(conn)
        known = {r[0] for r in conn.execute("SELECT path FROM sources")}
        pending = {}
        for label, folder in (("by_user", data_dir / "by_user"), ("raw", raw_dir)):
            if folder.is_dir():
                pending[label] = sum(1 for f in archive_files(folder) if str(f.resolve()) not in known)
        result["pending_import"] = pending
        result["paths"] = {"root": str(root), "db": str(db_path), "raw": str(raw_dir),
                           "by_user": str(data_dir / "by_user"), "exports": str(exports_dir)}
        return result

    @app.get("/api/presets")
    def presets():
        return {"presets": exporter.PRESETS, "defaults": exporter.DEFAULT_MODEL}

    # ---- import & jobs -----------------------------------------------------
    def start_import(path: Path, force: bool = False) -> str:
        def run(update):
            conn = db.connect(db_path)
            try:
                return db.import_path(conn, path, progress=update, force=force)
            finally:
                conn.close()
        return jobs.start("import", f"Import {path.name}", run)

    @app.post("/api/import/path")
    def import_path(body: ImportBody):
        path = Path(body.path.strip().strip('"')).expanduser()
        if not path.exists():
            raise HTTPException(404, f"Path not found: {path}")
        return {"job_id": start_import(path, body.force)}

    @app.post("/api/import/upload")
    async def import_upload(files: list[UploadFile] = File(...)):
        raw_dir.mkdir(parents=True, exist_ok=True)
        saved = []
        for upload in files:
            name = re.sub(r"[^\w.\- ]+", "_", Path(upload.filename or "upload").name).strip() or "upload"
            if not is_archive_file(Path(name)):
                raise HTTPException(400, f"Unsupported file type: {name}")
            target = raw_dir / name
            counter = 2
            while target.exists():
                if name.lower().endswith(".gz"):
                    inner = Path(name[:-3])
                    target = raw_dir / f"{inner.stem}_{counter}{inner.suffix}.gz"
                else:
                    target = raw_dir / f"{Path(name).stem}_{counter}{Path(name).suffix}"
                counter += 1
            with target.open("wb") as handle:
                while chunk := await upload.read(1024 * 1024):
                    handle.write(chunk)
            saved.append(target)
        return {"saved": [str(p) for p in saved], "job_id": start_import(raw_dir)}

    @app.get("/api/jobs")
    def list_jobs():
        return jobs.all()

    @app.get("/api/jobs/{job_id}")
    def get_job(job_id: str):
        job = jobs.items.get(job_id)
        if not job:
            raise HTTPException(404, "Unknown job")
        return job

    # ---- channels / users ---------------------------------------------------
    @app.get("/api/channels")
    def channels(q: str = "", conn: sqlite3.Connection = Depends(get_conn)):
        return db.list_channels(conn, q)

    @app.patch("/api/channels/{channel_id}")
    def patch_channel(channel_id: str, body: ChannelPatch, conn: sqlite3.Connection = Depends(get_conn)):
        db.update_channel(conn, channel_id, **body.model_dump())
        return {"ok": True}

    @app.post("/api/channels/{channel_id}/tags/{tag_id}")
    def channel_tag(channel_id: str, tag_id: int, on: bool = True, conn: sqlite3.Connection = Depends(get_conn)):
        db.set_channel_tag(conn, channel_id, tag_id, on)
        return {"ok": True}

    @app.get("/api/users")
    def users(q: str = "", page: int = 1, page_size: int = 100, flag: str = "",
              conn: sqlite3.Connection = Depends(get_conn)):
        return db.list_users(conn, q, page, min(page_size, 500), flag)

    @app.patch("/api/users/{user_id}")
    def patch_user(user_id: str, body: UserPatch, conn: sqlite3.Connection = Depends(get_conn)):
        db.update_user(conn, user_id, **body.model_dump())
        return {"ok": True}

    # ---- messages -------------------------------------------------------------
    def csv(value: str | None) -> list[str]:
        return [v for v in (value or "").split(",") if v]

    @app.get("/api/messages")
    def messages(channel_ids: str = "", author_ids: str = "", collection_id: int | None = None,
                 tag_id: int | None = None, q: str = "", date_from: str = "", date_to: str = "",
                 replies_only: bool = False, attachments_only: bool = False, starred_only: bool = False,
                 excluded: str = "any", sort: str = "asc", page: int = 1, page_size: int = 100,
                 conn: sqlite3.Connection = Depends(get_conn)):
        filters = {"channel_ids": csv(channel_ids), "author_ids": csv(author_ids), "collection_id": collection_id,
                   "tag_id": tag_id, "q": q, "date_from": date_from, "date_to": date_to,
                   "replies_only": replies_only, "attachments_only": attachments_only,
                   "starred_only": starred_only, "excluded": excluded}
        return db.search_messages(conn, filters, page, page_size, sort)

    @app.get("/api/messages/{rid}")
    def message(rid: int, conn: sqlite3.Connection = Depends(get_conn)):
        found = db.get_message(conn, rid)
        if not found:
            raise HTTPException(404, "Message not found")
        return found

    @app.get("/api/messages/{rid}/context")
    def context(rid: int, radius: int = 15, conn: sqlite3.Connection = Depends(get_conn)):
        found = db.message_context(conn, rid, min(radius, 100))
        if not found:
            raise HTTPException(404, "Message not found")
        return found

    @app.post("/api/messages/bulk")
    def bulk(body: BulkBody, conn: sqlite3.Connection = Depends(get_conn)):
        try:
            return {"changed": db.bulk_messages(conn, body.action, body.rids, body.filters, body.value)}
        except ValueError as exc:
            raise HTTPException(400, str(exc))

    # ---- tags / collections -----------------------------------------------------
    @app.get("/api/tags")
    def tags(conn: sqlite3.Connection = Depends(get_conn)):
        return db.list_tags(conn)

    @app.post("/api/tags")
    def add_tag(body: NameBody, conn: sqlite3.Connection = Depends(get_conn)):
        try:
            return {"id": db.create_tag(conn, body.name, body.description)}
        except ValueError as exc:
            raise HTTPException(400, str(exc))

    @app.delete("/api/tags/{tag_id}")
    def remove_tag(tag_id: int, conn: sqlite3.Connection = Depends(get_conn)):
        db.delete_tag(conn, tag_id)
        return {"ok": True}

    @app.get("/api/collections")
    def collections(conn: sqlite3.Connection = Depends(get_conn)):
        return db.list_collections(conn)

    @app.post("/api/collections")
    def add_collection(body: NameBody, conn: sqlite3.Connection = Depends(get_conn)):
        try:
            return {"id": db.create_collection(conn, body.name, body.description)}
        except ValueError as exc:
            raise HTTPException(400, str(exc))

    @app.delete("/api/collections/{collection_id}")
    def remove_collection(collection_id: int, conn: sqlite3.Connection = Depends(get_conn)):
        db.delete_collection(conn, collection_id)
        return {"ok": True}

    @app.post("/api/collections/{collection_id}/items")
    def add_item(collection_id: int, body: ItemBody, conn: sqlite3.Connection = Depends(get_conn)):
        try:
            db.collection_item(conn, collection_id, body.item_type, body.item_id, body.mode)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        return {"ok": True}

    @app.delete("/api/collections/{collection_id}/items")
    def remove_item(collection_id: int, item_type: str, item_id: str, conn: sqlite3.Connection = Depends(get_conn)):
        db.collection_item(conn, collection_id, item_type, item_id, remove=True)
        return {"ok": True}

    # ---- colab ---------------------------------------------------------------------
    @app.post("/api/colab/export")
    def colab_export(body: ExportBody):
        config = {k: v for k, v in body.model_dump().items() if v not in (None, [], "")}

        def run(update):
            conn = db.connect(db_path)
            try:
                return exporter.export_for_colab(conn, config, exports_dir, progress=update)
            finally:
                conn.close()
        return {"job_id": jobs.start("colab", f"Colab export {body.name}", run)}

    @app.get("/api/colab/exports")
    def colab_exports(conn: sqlite3.Connection = Depends(get_conn)):
        return db.list_exports(conn)

    def export_row(conn: sqlite3.Connection, export_id: int) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM exports WHERE id=?", (export_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Unknown export")
        return row

    @app.get("/api/colab/exports/{export_id}/download/{kind}")
    def colab_download(export_id: int, kind: str, conn: sqlite3.Connection = Depends(get_conn)):
        row = export_row(conn, export_id)
        column = {"notebook": "notebook_path", "zip": "zip_path"}.get(kind)
        if not column or not row[column] or not Path(row[column]).is_file():
            raise HTTPException(404, "File not available")
        return FileResponse(row[column], filename=Path(row[column]).name)

    @app.post("/api/colab/exports/{export_id}/open-folder")
    def colab_open_folder(export_id: int, conn: sqlite3.Connection = Depends(get_conn)):
        row = export_row(conn, export_id)
        folder = Path(row["output_dir"])
        if not folder.is_dir():
            raise HTTPException(404, "Folder no longer exists")
        if hasattr(os, "startfile"):
            os.startfile(str(folder))  # type: ignore[attr-defined]
        return {"opened": str(folder)}

    # ---- static ----------------------------------------------------------------------
    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app


app = create_app() if os.environ.get("DISCORD_AI_EAGER") else None
