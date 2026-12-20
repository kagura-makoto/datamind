import io
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook

from backend import data, model
from backend.app import create_app


@pytest.fixture
def app(tmp_path):
    return create_app(tmp_path)


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        c.headers["X-DataMind"] = "1"
        yield c


def register(client, email="demo@example.com"):
    response = client.post("/api/auth/register", json={"name": "测试用户", "email": email, "password": "Password-12345"})
    assert response.status_code == 200, response.text
    return response.json()["user"]


def task(client, sample=True):
    response = client.post("/api/tasks", json={"title": "销售分析"})
    assert response.status_code == 200, response.text
    task_id = response.json()["task"]["id"]
    if sample:
        response = client.post(f"/api/tasks/{task_id}/sample", json={})
        assert response.status_code == 200, response.text
    return task_id


def test_account_password_and_session_isolation(client, app):
    user = register(client)
    assert client.get("/api/session").json()["user"] == user
    cookie = client.cookies.get("datamind_session")
    with sqlite3.connect(app.state.store.path) as db:
        saved = db.execute("SELECT password_hash FROM users").fetchone()[0]
        assert saved.startswith("$argon2id$")
        assert "Password-12345" not in saved
        assert cookie != db.execute("SELECT token_hash FROM sessions").fetchone()[0]
    own = task(client)
    with TestClient(app, headers={"X-DataMind": "1"}) as other:
        register(other, "other@example.com")
        assert other.get(f"/api/tasks/{own}").status_code == 404
        assert other.get(f"/api/tasks/{own}/export?source=original").status_code == 404
        assert other.post(f"/api/tasks/{own}/sample", json={}).status_code == 404
        assert other.get("/api/tasks").json() == {"tasks": []}
    assert client.post("/api/auth/logout", json={}).status_code == 200
    assert client.get("/api/tasks").status_code == 401
    assert client.post("/api/auth/login", json={"email": "demo@example.com", "password": "wrong"}).status_code == 401
    assert client.post("/api/auth/login", json={"email": "DEMO@example.com", "password": "Password-12345"}).status_code == 200
    assert client.get("/api/tasks").json()["tasks"][0]["id"] == own


def test_csrf_limits_and_validation_do_not_echo_secrets(client):
    assert client.post("/api/auth/register", json={"email": "x"}, headers={"X-DataMind": ""}).status_code == 403
    assert client.post("/api/auth/register", json={}, headers={"Origin": "https://evil.example"}).status_code == 403
    response = client.post("/api/auth/register", json={"name": "a", "email": "abc@example.com", "password": "secret"})
    assert response.status_code == 422
    assert "secret" not in response.text
    assert client.post("/api/auth/login", content=b"x" * 21000).status_code == 413
    register(client)
    session_response = client.post("/api/auth/login", json={"email": "demo@example.com", "password": "Password-12345"})
    cookie = session_response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie


def test_real_analysis_versions_export_and_restart(client, app):
    register(client)
    tid = task(client)
    response = client.post(f"/api/tasks/{tid}/analyze", json={"prompt": "按区域汇总销售额", "mode": "local", "operation": {"type": "group", "groupBy": "区域", "column": "销售额", "aggregate": "sum"}})
    assert response.status_code == 200, response.text
    view = response.json()["task"]
    result = view["result"]
    rows = result["table"]["rows"]
    assert sorted(row[1] for row in rows) == [21400, 29600, 34800, 42600]
    first_run = view["activeRunId"]
    response = client.post(f"/api/tasks/{tid}/analyze", json={"prompt": "检查数据质量", "mode": "local", "operation": {"type": "quality"}})
    assert response.status_code == 200, response.text
    assert len(response.json()["task"]["runs"]) == 2
    prior = client.get(f"/api/tasks/{tid}/runs/{first_run}").json()["task"]
    assert prior["result"]["table"]["rows"] == rows
    assert client.get(f"/api/tasks/{tid}/runs/no-such-run").status_code == 404
    xlsx = client.get(f"/api/tasks/{tid}/export?format=xlsx&runId={first_run}")
    assert xlsx.status_code == 200
    wb = load_workbook(io.BytesIO(xlsx.content), read_only=True)
    exported = list(wb.active.values)
    assert len(exported) == 5
    assert sum(row[1] for row in exported[1:]) == 128400
    wb.close()
    original = client.get(f"/api/tasks/{tid}/export?format=json&source=original")
    assert original.status_code == 200
    assert len(data.parse_file(original.content, "original.json")["table"]["rows"]) == 12
    report = client.get(f"/api/tasks/{tid}/export?format=html&runId={first_run}")
    assert report.status_code == 200 and "42600" in report.text.replace(",", "")
    restored = create_app(app.state.store.path.parent)
    with TestClient(restored, headers={"X-DataMind": "1"}) as c:
        c.cookies.update(client.cookies)
        assert c.get(f"/api/tasks/{tid}").status_code == 200
        assert len(c.get(f"/api/tasks/{tid}").json()["task"]["runs"]) == 2


def test_file_import_sheet_switch_and_preview_limits(client):
    register(client)
    tid = task(client, sample=False)
    wb = Workbook()
    wb.active.title = "订单"
    wb.active.append(["区域", "销售额"])
    wb.active.append(["华东", 10])
    sheet = wb.create_sheet("明细")
    sheet.append(["编号", "销售额"])
    for n in range(125):
        sheet.append([n, n + 1])
    buf = io.BytesIO()
    wb.save(buf)
    response = client.post(f"/api/tasks/{tid}/import?name=test.xlsx", content=buf.getvalue(), headers={"Content-Type": "application/octet-stream"})
    assert response.status_code == 200, response.text
    assert response.json()["task"]["dataset"]["sheets"] == ["订单", "明细"]
    response = client.post(f"/api/tasks/{tid}/sheet", json={"sheet": "明细"})
    assert response.status_code == 200, response.text
    dataset = response.json()["task"]["dataset"]
    assert dataset["rowCount"] == 125 and len(dataset["rows"]) == 100
    assert client.post(f"/api/tasks/{tid}/sheet", json={"sheet": "missing"}).status_code == 400
    assert client.get(f"/api/tasks/{tid}").json()["task"]["dataset"]["sheet"] == "明细"
    response = client.post(f"/api/tasks/{tid}/import?name=bad.xlsx", content=b"not a workbook")
    assert response.status_code == 400
    assert client.get(f"/api/tasks/{tid}").json()["task"]["dataset"]["rowCount"] == 125


def test_model_keys_are_session_only_and_pipeline_uses_tools(client, app, monkeypatch):
    register(client)
    tid = task(client)
    assert client.post(f"/api/tasks/{tid}/analyze", json={"prompt": "test", "mode": "model"}).status_code == 400
    secret = "sk-private-test-key"
    response = client.post("/api/model", json={"baseUrl": "https://api.example.com/v1", "model": "test-model", "apiKey": secret, "sendSample": False})
    assert response.status_code == 200, response.text
    assert secret not in response.text
    assert secret not in client.get("/api/session").text
    seen = []

    def plan(config, prompt, table, profile):
        seen.append(config["apiKey"])
        return {"operation": {"type": "group", "groupBy": "区域", "column": "销售额", "aggregate": "sum"}, "explanation": "汇总"}

    monkeypatch.setattr(model, "plan_analysis", plan)
    monkeypatch.setattr(model, "explain_result", lambda *args: "华东销售额最高。")
    response = client.post(f"/api/tasks/{tid}/analyze", json={"prompt": "按区域汇总", "mode": "model"})
    assert response.status_code == 200, response.text
    assert seen == [secret]
    assert "模型解读" in response.json()["task"]["result"]["summary"]
    with sqlite3.connect(app.state.store.path) as db:
        dump = "\n".join(db.iterdump())
        assert secret not in dump
    assert client.delete("/api/model").status_code == 200
    assert client.get("/api/session").json()["model"] is None
    client.post("/api/model", json={"baseUrl": "https://api.example.com/v1", "model": "test-model", "apiKey": secret})
    client.post("/api/auth/logout", json={})
    client.post("/api/auth/login", json={"email": "demo@example.com", "password": "Password-12345"})
    assert client.get("/api/session").json()["model"] is None
