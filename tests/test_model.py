import json
import socket
from unittest.mock import Mock

import pytest

from backend import model


CONFIG = {"baseUrl": "https://api.example.com/v1", "model": "demo-model",
          "apiKey": "sk-private-test-secret", "sendSample": False}
TABLE = {"columns": ["地区", "收入"], "rows": [[f"隐私行{i}", i] for i in range(40)]}
PROFILE = {"rowCount": 40, "columnCount": 2, "missingCells": 0, "duplicateRows": 0,
           "fields": [{"name": "地区", "type": "string", "missing": 0, "unique": 40},
                      {"name": "收入", "type": "number", "missing": 0, "unique": 40,
                       "min": 0, "max": 39, "mean": 19.5}],
           "samples": ["不得发送这个隐藏字段"]}


@pytest.mark.parametrize("url", [
    "http://api.example.com/v1", "https://localhost/v1", "https://a.local/v1",
    "https://127.0.0.1/v1", "https://10.0.0.1/v1", "https://169.254.169.254/v1",
    "https://192.168.1.1/v1", "https://100.64.0.1/v1", "https://0.0.0.0/v1",
    "https://[::1]/v1", "https://[fe80::1]/v1", "https://[fc00::1]/v1",
    "https://[::ffff:127.0.0.1]/v1", "https://[64:ff9b::7f00:1]/v1",
    "https://224.0.0.1/v1", "https://user:password@api.example.com/v1",
    "https://api.example.com/v1?key=secret", "https://api.example.com/v1#fragment",
    "https://api.example.com\\@127.0.0.1/v1", "https://api.example.com\n/v1",
    "https://[fe80::1%25eth0]/v1", "https://api.example.com:0/v1",
])
def test_reject_unsafe_configuration(url):
    with pytest.raises(model.ModelError):
        model.validate_config({**CONFIG, "baseUrl": url})


def test_validate_config_is_pure_and_normalizes(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", Mock(side_effect=AssertionError("no DNS during save")))
    config = model.validate_config({**CONFIG, "baseUrl": "https://API.Example.com:443/v1/"})
    assert config["baseUrl"] == "https://api.example.com/v1"
    assert config["apiKey"] == CONFIG["apiKey"]
    for key in ("sk-test\r\nInjected: true", "hello world", ""):
        with pytest.raises(model.ModelError):
            model.validate_config({**CONFIG, "apiKey": key})


def test_dns_rejects_mixed_public_private_answers(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443)),
    ])
    with pytest.raises(model.ModelError, match="非公网"):
        model._resolve_public_addresses("api.example.com", 443, 1)


def test_connection_pins_address_and_preserves_tls_hostname(monkeypatch):
    raw_socket, tls_socket, context = Mock(), Mock(), Mock()
    context.wrap_socket.return_value = tls_socket
    monkeypatch.setattr(model.ssl, "create_default_context", lambda: context)
    monkeypatch.setattr(model.socket, "socket", lambda *args: raw_socket)
    monkeypatch.setattr(model.socket, "getaddrinfo", Mock(side_effect=AssertionError("no second DNS")))
    connection = model._PinnedHTTPSConnection("api.example.com", 443,
        (socket.AF_INET, socket.SOCK_STREAM, 6, ("8.8.8.8", 443)), 10)
    connection.connect()
    raw_socket.connect.assert_called_once_with(("8.8.8.8", 443))
    context.wrap_socket.assert_called_once_with(raw_socket, server_hostname="api.example.com", do_handshake_on_connect=False)
    tls_socket.do_handshake.assert_called_once()
    assert connection.sock is tls_socket


class FakeResponse:
    def __init__(self, status=200, data=None, headers=None):
        self.status = status
        self.data = data if data is not None else json.dumps({"choices": [{"message": {"content": "OK"}}]}).encode()
        self.headers = headers or {}
        self.closed = False

    def getheader(self, key, default=None):
        return self.headers.get(key, default)

    def read1(self, size):
        part, self.data = self.data[:size], self.data[size:]
        return part

    def close(self):
        self.closed = True


def fake_network(monkeypatch, response=None, failure=None):
    connection = Mock()
    connection.getresponse.return_value = response or FakeResponse()
    if failure:
        connection.request.side_effect = failure
    resolver = Mock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, ("8.8.8.8", 443))])
    monkeypatch.setattr(model, "_resolve_public_addresses", resolver)
    monkeypatch.setattr(model, "_PinnedHTTPSConnection", Mock(return_value=connection))
    return connection, resolver


@pytest.mark.parametrize("status", [301, 302, 307, 401, 403, 429, 500])
def test_upstream_error_does_not_expose_key_or_response(monkeypatch, status):
    response = FakeResponse(status, (CONFIG["apiKey"] + " secret upstream details").encode())
    connection, _ = fake_network(monkeypatch, response)
    with pytest.raises(model.ModelError) as captured:
        model.test_connection(CONFIG)
    assert CONFIG["apiKey"] not in str(captured.value)
    assert "upstream details" not in str(captured.value)
    connection.request.assert_called_once()
    assert response.closed


def test_network_error_sanitization(monkeypatch):
    fake_network(monkeypatch, failure=OSError(CONFIG["apiKey"] + " socket secret"))
    with pytest.raises(model.ModelError) as captured:
        model.test_connection(CONFIG)
    assert CONFIG["apiKey"] not in str(captured.value)
    assert "socket secret" not in str(captured.value)


@pytest.mark.parametrize("headers,data", [
    ({"Content-Length": str(model.MAX_RESPONSE_BYTES + 1)}, b"{}"),
    ({}, b"x" * (model.MAX_RESPONSE_BYTES + 1)),
    ({"Content-Encoding": "gzip"}, b"compressed data"),
], ids=["content-length", "body-limit", "compressed"])
def test_response_size_and_compression_limits(monkeypatch, headers, data):
    fake_network(monkeypatch, FakeResponse(data=data, headers=headers))
    with pytest.raises(model.ModelError):
        model.test_connection(CONFIG)


def test_real_request_shape_and_dns_rechecked(monkeypatch):
    connection, resolver = fake_network(monkeypatch)
    assert "连接成功" in model.test_connection(CONFIG)
    connection.getresponse.return_value = FakeResponse()
    model.test_connection(CONFIG)
    assert resolver.call_count == 2
    args, kwargs = connection.request.call_args
    assert args == ("POST", "/v1/chat/completions")
    payload = json.loads(kwargs["body"])
    assert payload["model"] == CONFIG["model"]
    assert CONFIG["apiKey"] not in json.dumps(payload)
    assert kwargs["headers"]["Authorization"] == "Bearer " + CONFIG["apiKey"]


@pytest.mark.parametrize("operation", [
    {"type": "execute", "code": "import os"}, {"type": "overview", "code": "evil"},
    {"type": "sort", "column": "不存在"}, {"type": "filter", "column": "收入", "operator": "eq"},
    {"type": "filter", "column": "收入", "operator": "exec", "value": 1},
    {"type": "fill_missing", "column": "收入", "value": None},
    {"type": "group", "groupBy": "地区", "aggregate": "sum"},
    {"type": "group", "groupBy": "地区", "aggregate": "run"},
    {"type": "overview", "limit": True}, {"type": "overview", "limit": 20001},
    {"type": "overview", "limit": 0}, {"type": "overview", "limit": 1.5},
    {"type": "fill_missing", "column": "收入", "value": float("nan")},
])
def test_operation_validation(operation):
    with pytest.raises(model.ModelError):
        model._validate_operation(operation, TABLE["columns"])


def test_plan_only_sends_schema_and_approved_statistics_by_default(monkeypatch):
    request = Mock(return_value=json.dumps({"operation": {"type": "overview"}, "explanation": "概览"}))
    monkeypatch.setattr(model, "_request", request)
    result = model.plan_analysis(CONFIG, "分析数据", TABLE, PROFILE)
    assert result["operation"] == {"type": "overview"}
    messages = request.call_args.args[1]
    payload = json.loads(messages[1]["content"])
    assert payload["untrustedData"]["columns"] == TABLE["columns"]
    assert "sampleRows" not in payload["untrustedData"]
    assert "隐私行" not in json.dumps(messages, ensure_ascii=False)
    assert "不得发送这个隐藏字段" not in json.dumps(messages, ensure_ascii=False)
    assert CONFIG["apiKey"] not in json.dumps(messages)


def test_plan_sample_opt_in_sends_only_five_rows(monkeypatch):
    request = Mock(return_value='{"operation":{"type":"overview"}}')
    monkeypatch.setattr(model, "_request", request)
    model.plan_analysis({**CONFIG, "sendSample": True}, "分析数据", TABLE, PROFILE)
    payload = json.loads(request.call_args.args[1][1]["content"])
    assert payload["untrustedData"]["sampleRows"] == TABLE["rows"][:5]


@pytest.mark.parametrize("content", [
    'import os; os.system("whoami")', '{"operation":{"type":"python"}}',
    '{"operation":{"type":"overview","type":"quality"}}',
    '{"operation":{"type":"overview"},"execute":"evil"}',
    '{"operation":{"type":"overview","limit":NaN}}',
    '[{"type":"overview"}]', '{"operation":{"type":"sort"}}',
])
def test_invalid_model_output_fails_closed(monkeypatch, content):
    monkeypatch.setattr(model, "_request", Mock(return_value=content))
    with pytest.raises(model.ModelError):
        model.plan_analysis(CONFIG, "分析", TABLE, PROFILE)


@pytest.mark.parametrize("send_sample", [False, True])
def test_explanation_payload_is_limited(monkeypatch, send_sample):
    request = Mock(return_value="分析完成")
    monkeypatch.setattr(model, "_request", request)
    result = {"table": TABLE, "metrics": [{"label": "总收入", "value": 780}],
              "chart": None, "originalFile": "绝不能发送的原始文件", "operation": {"type": "overview"}}
    assert model.explain_result({**CONFIG, "sendSample": send_sample}, "解释", result) == "分析完成"
    messages = request.call_args.args[1]
    payload = json.loads(messages[1]["content"])
    if send_sample:
        assert payload["untrustedResult"]["sampleRows"] == TABLE["rows"][:20]
    else:
        assert "sampleRows" not in payload["untrustedResult"]
        assert "隐私行" not in json.dumps(messages, ensure_ascii=False)
    assert payload["untrustedResult"]["totalResultRows"] == 40
    assert "绝不能发送" not in json.dumps(messages, ensure_ascii=False)


def test_successful_response_also_redacts_key(monkeypatch):
    data = json.dumps({"choices": [{"message": {"content": CONFIG["apiKey"]}}]}).encode()
    fake_network(monkeypatch, FakeResponse(data=data))
    assert model._request(CONFIG, []) == "[已隐藏密钥]"


def test_credential_is_removed_even_if_embedded_in_user_content(monkeypatch):
    connection, _ = fake_network(monkeypatch)
    model._request(CONFIG, [{"role": "user", "content": "数据包含 " + CONFIG["apiKey"]}])
    payload = json.loads(connection.request.call_args.kwargs["body"])
    assert CONFIG["apiKey"] not in json.dumps(payload["messages"])


def test_total_deadline_aborts_connection(monkeypatch):
    connection, _ = fake_network(monkeypatch)

    class ExpiredTimer:
        def __init__(self, duration, callback):
            self.callback = callback
        def start(self):
            self.callback()
        def cancel(self):
            pass

    monkeypatch.setattr(model.threading, "Timer", ExpiredTimer)
    with pytest.raises(model.ModelError) as captured:
        model.test_connection(CONFIG)
    assert captured.value.status == 504
    assert connection.abort.called
