"""Same-origin API and static website. Run with python -m uvicorn backend.app:app."""
from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import data, model
from .store import Store, token_hash

ROOT = Path(__file__).resolve().parent.parent
COOKIE = "datamind_session"
SESSION_LIFETIME = 7 * 24 * 60 * 60
MAX_FILE_BYTES = 10 * 1024 * 1024
PASSWORDS = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=2)
DUMMY_HASH = PASSWORDS.hash("datamind-dummy-timing-password")


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)


class Register(Input):
    name: str = Field(min_length=1, max_length=40)
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=8, max_length=128)


class Login(Input):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=128)


class Title(Input):
    title: str = Field(default="新建分析任务", min_length=1, max_length=80)


class Sheet(Input):
    sheet: str = Field(min_length=1, max_length=200)


class Analysis(Input):
    prompt: str = Field(min_length=1, max_length=2000)
    mode: Literal["local", "model"] = "local"
    operation: dict | None = None


class ModelConfig(Input):
    baseUrl: str = Field(min_length=1, max_length=2048)
    model: str = Field(min_length=1, max_length=200)
    apiKey: str = Field(min_length=1, max_length=4096)
    sendSample: bool = False


class RequestBoundary:
    """Bound request memory, reject cross-origin mutations, attach browser security headers."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}

        async def secured_send(message):
            if message["type"] == "http.response.start":
                extra = [(b"x-content-type-options", b"nosniff"), (b"referrer-policy", b"no-referrer"),
                         (b"x-frame-options", b"DENY"), (b"cache-control", b"no-store"),
                         (b"content-security-policy", b"default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'; form-action 'self'")]
                message["headers"] = list(message.get("headers", [])) + extra
            await send(message)

        if scope["method"] in {"POST", "PUT", "PATCH", "DELETE"}:
            origin = headers.get("origin")
            allowed_origin = os.environ.get("DATAMIND_ORIGIN") or f'{scope["scheme"]}://{headers.get("host", "")}'
            if headers.get("x-datamind") != "1" or (origin and origin != allowed_origin) or headers.get("sec-fetch-site") == "cross-site":
                return await JSONResponse({"error": "请求来源校验失败，请从本站页面操作。"}, status_code=403)(scope, receive, secured_send)
            maximum = MAX_FILE_BYTES if scope["path"].endswith("/import") else 20 * 1024
            content = bytearray()
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                content.extend(message.get("body", b""))
                if len(content) > maximum:
                    return await JSONResponse({"error": "文件不能超过 10 MB。" if maximum == MAX_FILE_BYTES else "请求内容过大。"}, status_code=413)(scope, receive, secured_send)
                if not message.get("more_body", False):
                    break
            used = False

            async def replay():
                nonlocal used
                if not used:
                    used = True
                    return {"type": "http.request", "body": bytes(content), "more_body": False}
                return await receive()

            return await self.app(scope, replay, secured_send)
        return await self.app(scope, receive, secured_send)


def create_app(directory: Path | str | None = None) -> FastAPI:
    app = FastAPI(title="DataMind API", docs_url=None, redoc_url=None, openapi_url=None)
    store = Store(Path(directory or os.environ.get("DATAMIND_DATA_DIR", ROOT / "data")))
    app.state.store = store
    keys: dict[str, dict] = {}
    locks: dict[str, threading.Lock] = {}
    state_lock = threading.Lock()
    rate_buckets: dict[str, list[float]] = {}
    app.add_middleware(RequestBoundary)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=os.environ.get("DATAMIND_HOSTS", "127.0.0.1,localhost,testserver").split(","))

    @app.exception_handler(HTTPException)
    async def http_error(request, exc):
        return JSONResponse({"error": str(exc.detail)}, status_code=exc.status_code)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        # Never serialize pydantic input values: these may contain passwords or API keys.
        return JSONResponse({"error": "提交的内容不符合要求，请检查必填项和字段长度。"}, status_code=422)

    @app.exception_handler(ValueError)
    async def value_error(request, exc):
        return JSONResponse({"error": str(exc)}, status_code=400)

    @app.exception_handler(model.ModelError)
    async def model_error(request, exc):
        return JSONResponse({"error": str(exc)}, status_code=getattr(exc, "status", 502) or 502)

    @app.exception_handler(Exception)
    async def unexpected_error(request, exc):
        return JSONResponse({"error": "服务器暂时无法完成请求，请重试。"}, status_code=500)

    def identity(request: Request):
        found = store.session(request.cookies.get(COOKIE, ""))
        if not found:
            with state_lock:
                keys.pop(token_hash(request.cookies.get(COOKIE, "")), None)
            raise HTTPException(401, "请先注册或登录账户。")
        return found

    def owned(task_id, user):
        task = store.get_task(task_id, user["id"])
        if task is None:
            raise HTTPException(404, "任务不存在或不属于当前账户。")
        return task

    def public_model(config):
        if not config:
            return None
        return {"configured": True, "baseUrl": config["baseUrl"], "model": config["model"], "sendSample": config["sendSample"]}

    def limit(key, attempts, window=60):
        current = time.monotonic()
        with state_lock:
            entries = [stamp for stamp in rate_buckets.get(key, []) if current - stamp < window]
            if len(entries) >= attempts:
                raise HTTPException(429, "操作过于频繁，请稍后再试。")
            rate_buckets[key] = entries + [current]
            if len(rate_buckets) > 2000:
                for item in list(rate_buckets):
                    if current - rate_buckets[item][-1] > 600:
                        del rate_buckets[item]

    @contextmanager
    def task_lock(task_id):
        with state_lock:
            lock = locks.setdefault(task_id, threading.Lock())
        if not lock.acquire(blocking=False):
            raise HTTPException(409, "这个任务正在处理，请等待本次操作完成。")
        try:
            yield
        finally:
            lock.release()

    def email_address(value):
        email = value.strip().lower()
        if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
            raise HTTPException(400, "请输入有效的邮箱地址。")
        return email

    def login_response(request, response, user):
        old = request.cookies.get(COOKIE)
        if old:
            store.end_session(old)
            with state_lock:
                keys.pop(token_hash(old), None)
        token = secrets.token_urlsafe(48)
        store.create_session(token, user["id"], SESSION_LIFETIME)
        response.set_cookie(COOKIE, token, max_age=SESSION_LIFETIME, httponly=True,
                            secure=os.environ.get("DATAMIND_SECURE_COOKIE") == "1",
                            samesite="strict", path="/")
        return {"user": {k: user[k] for k in ("id", "name", "email")}}

    @app.get("/api/health")
    def health():
        return {"ok": True}

    @app.get("/api/session")
    def session(request: Request):
        found = store.session(request.cookies.get(COOKIE, ""))
        if not found:
            with state_lock:
                keys.pop(token_hash(request.cookies.get(COOKIE, "")), None)
            return {"user": None, "model": None}
        user, key = found
        with state_lock:
            config = keys.get(key)
        return {"user": user, "model": public_model(config)}

    @app.post("/api/auth/register")
    def register(body: Register, request: Request, response: Response):
        limit("register:" + (request.client.host if request.client else "local"), 6, 300)
        name = body.name.strip()
        if not name:
            raise HTTPException(400, "请输入昵称。")
        email = email_address(body.email)
        password_hash = PASSWORDS.hash(body.password)
        try:
            user = store.create_user(name, email, password_hash)
        except sqlite3.IntegrityError:
            raise HTTPException(409, "该邮箱已注册，请直接登录。") from None
        return login_response(request, response, user)

    @app.post("/api/auth/login")
    def login(body: Login, request: Request, response: Response):
        email = email_address(body.email)
        limit("login:" + (request.client.host if request.client else "local"), 15, 300)
        user = store.find_user(email)
        try:
            valid = PASSWORDS.verify(user["password_hash"] if user else DUMMY_HASH, body.password)
        except VerificationError:
            valid = False
        if not valid or not user:
            raise HTTPException(401, "邮箱或密码不正确。")
        return login_response(request, response, user)

    @app.post("/api/auth/logout")
    def logout(request: Request, response: Response):
        token = request.cookies.get(COOKIE)
        if token:
            store.end_session(token)
            with state_lock:
                keys.pop(token_hash(token), None)
        response.delete_cookie(COOKIE, path="/", httponly=True, samesite="strict")
        return {"ok": True}

    @app.get("/api/tasks")
    def tasks(auth=Depends(identity)):
        return {"tasks": store.list_tasks(auth[0]["id"])}

    @app.post("/api/tasks")
    def new_task(body: Title, auth=Depends(identity)):
        title = body.title.strip()
        if not title:
            raise HTTPException(400, "请输入任务名称。")
        task_id = store.create_task(auth[0]["id"], title)
        return {"task": store.task_view(owned(task_id, auth[0]))}

    @app.get("/api/tasks/{task_id}")
    def get_task(task_id: str, auth=Depends(identity)):
        return {"task": store.task_view(owned(task_id, auth[0]))}

    @app.patch("/api/tasks/{task_id}")
    def rename_task(task_id: str, body: Title, auth=Depends(identity)):
        owned(task_id, auth[0])
        if not body.title.strip():
            raise HTTPException(400, "请输入任务名称。")
        with task_lock(task_id):
            store.rename(task_id, auth[0]["id"], body.title.strip())
        return {"task": store.task_view(owned(task_id, auth[0]))}

    def persist_import(task_id, user, filename, raw, sheet=None):
        with task_lock(task_id):
            owned(task_id, user)
            parsed = data.parse_file(raw, filename, sheet)
            profile = data.profile_table(parsed["table"])
            store.import_data(task_id, user["id"], filename, raw, parsed, profile)
            return {"task": store.task_view(owned(task_id, user))}

    @app.post("/api/tasks/{task_id}/import")
    async def import_file(task_id: str, request: Request, name: str, auth=Depends(identity)):
        owned(task_id, auth[0])
        filename = re.split(r"[/\\]", name)[-1]
        if not filename or len(filename) > 200 or any(ord(c) < 32 for c in filename):
            raise HTTPException(400, "文件名无效。")
        raw = await request.body()
        if not raw:
            raise HTTPException(400, "文件内容为空。")
        return await run_in_threadpool(persist_import, task_id, auth[0], filename, raw)

    @app.post("/api/tasks/{task_id}/sheet")
    def choose_sheet(task_id: str, body: Sheet, auth=Depends(identity)):
        task = owned(task_id, auth[0])
        if not task["original"]:
            raise HTTPException(400, "请先导入文件。")
        return persist_import(task_id, auth[0], task["filename"], task["original"], body.sheet)

    @app.post("/api/tasks/{task_id}/sample")
    def sample(task_id: str, auth=Depends(identity)):
        # The sample is a real workbook, including subsequent export and analysis.
        raw = data.export_table(data.sample_table(), "xlsx")
        return persist_import(task_id, auth[0], "2026_Q3_销售数据.xlsx", raw)

    @app.get("/api/sample")
    def public_sample():
        return {"table": data.sample_table()}

    @app.post("/api/model")
    def configure_model(body: ModelConfig, auth=Depends(identity)):
        config = model.validate_config(body.model_dump())
        with state_lock:
            keys[auth[1]] = config
        return {"model": public_model(config)}

    @app.delete("/api/model")
    def clear_model(auth=Depends(identity)):
        with state_lock:
            keys.pop(auth[1], None)
        return {"ok": True}

    def current_model(auth):
        with state_lock:
            config = keys.get(auth[1])
        if not config:
            raise HTTPException(400, "请先配置模型地址、模型名称和 API Key。")
        return dict(config)

    @app.post("/api/model/test")
    def test_model(auth=Depends(identity)):
        limit("model-test:" + auth[0]["id"], 5, 60)
        message = model.test_connection(current_model(auth))
        return {"ok": True, "message": message}

    @app.post("/api/tasks/{task_id}/analyze")
    def analyze(task_id: str, body: Analysis, auth=Depends(identity)):
        owned(task_id, auth[0])
        prompt = body.prompt.strip()
        if not prompt:
            raise HTTPException(400, "请输入分析需求。")
        with task_lock(task_id):
            task = owned(task_id, auth[0])
            if not task["table_json"]:
                raise HTTPException(400, "请先导入数据或载入示例。")
            table = json.loads(task["table_json"])
            config = None
            plan = None
            if body.mode == "model":
                limit("model-analysis:" + auth[0]["id"], 15, 300)
                config = current_model(auth)
                plan = model.plan_analysis(config, prompt, table, json.loads(task["profile_json"]))
                operation = plan["operation"]
            else:
                operation = body.operation if body.operation is not None else data.infer_operation(prompt, table)
            result = data.execute_operation(table, operation)
            result["steps"].insert(0, {"label": "分析方式", "detail": "模型生成处理方案，服务端计算数据。" if config else "本地工具直接计算，未调用模型 API。"})
            if plan:
                result["steps"].insert(1, {"label": "模型处理计划", "detail": plan["explanation"]})
            if config:
                try:
                    narrative = model.explain_result(config, prompt, result)
                    result["summary"] = result["summary"] + "\n\n模型解读：\n" + narrative
                except model.ModelError:
                    result["steps"].append({"label": "模型解读未完成", "detail": "计算已经完成，当前显示本地计算结论，可直接导出结果。"})
            store.add_run(task_id, auth[0]["id"], prompt, result)
            return {"task": store.task_view(owned(task_id, auth[0]))}

    @app.get("/api/tasks/{task_id}/runs/{run_id}")
    def history(task_id: str, run_id: str, auth=Depends(identity)):
        task = owned(task_id, auth[0])
        if not store.get_run(task_id, run_id):
            raise HTTPException(404, "该处理版本不存在。")
        return {"task": store.task_view(task, run_id)}

    @app.get("/api/tasks/{task_id}/export")
    def export(task_id: str, format: Literal["xlsx", "csv", "json", "html"] = "xlsx",
               source: Literal["original", "result"] = "result", runId: str | None = None, auth=Depends(identity)):
        task = owned(task_id, auth[0])
        if not task["table_json"]:
            raise HTTPException(400, "此任务还没有数据。")
        if source == "original":
            if format == "html":
                raise HTTPException(400, "HTML 报告适用于分析结果，请先运行分析。")
            table = json.loads(task["table_json"])
            # Original means the imported sheet's values; re-encode to prevent formula execution.
            output = data.export_table(table, format)
            label = "原始数据"
        else:
            chosen = runId or task["active_run_id"]
            run = store.get_run(task_id, chosen) if chosen else None
            if not run:
                raise HTTPException(400, "请先运行分析，再导出结果。")
            result = json.loads(run["result_json"])
            output = data.export_report(result, task["title"]) if format == "html" else data.export_table(result["table"], format)
            label = result["title"]
        mime = {"xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "csv": "text/csv; charset=utf-8", "json": "application/json; charset=utf-8", "html": "text/html; charset=utf-8"}[format]
        filename = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", task["title"] + "_" + label)[:120] + "." + format
        return Response(output, media_type=mime, headers={"Content-Disposition": f"attachment; filename=data.{format}; filename*=UTF-8''{quote(filename)}"})

    @app.get("/")
    def index():
        return FileResponse(ROOT / "public" / "index.html")

    @app.get("/styles.css")
    def css():
        return FileResponse(ROOT / "public" / "styles.css", media_type="text/css")

    @app.get("/app.js")
    def javascript():
        return FileResponse(ROOT / "public" / "app.js", media_type="text/javascript")

    @app.get("/favicon.svg")
    def favicon():
        return FileResponse(ROOT / "public" / "favicon.svg", media_type="image/svg+xml")

    return app


app = create_app()
