"""用真实 JavaClient 和 HTTP 替身验证分类，防止底层偷偷重试或透出响应。"""

import asyncio
import socket
import ssl
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from unittest.mock import patch

import httpx
import pytest

from app.tools.java_client import (
    InternalAuthError,
    JavaClient,
    JavaClientError,
    ToolContractError,
    ToolTransportError,
)


async def _request(result, method="POST", *, describe=False):
    requests = []

    def handle(request):
        requests.append(request)
        if isinstance(result, BaseException):
            raise result
        return result

    # 只替换连接池构造，避免每个用例都初始化系统证书库。
    async with httpx.AsyncClient(
        base_url="http://mock", transport=httpx.MockTransport(handle), trust_env=False
    ) as client:
        with patch("app.tools.java_client.httpx.AsyncClient", return_value=client):
            java = JavaClient()
        try:
            if describe:
                return await java.describe_status(1)
            return await (java.classes(1) if method == "POST" else java.list_domains(1))
        finally:
            assert [r.method for r in requests] == [method]


@pytest.mark.parametrize("method", ["POST", "GET"])
@pytest.mark.parametrize("code", [400, 429, 500, 502, 503, 504])
async def test_http_status_and_retry_after_are_metadata_only(code, method, caplog):
    response = httpx.Response(code, headers={"Retry-After": "2"}, text="private-body")
    with pytest.raises(ToolTransportError) as caught:
        await _request(response, method)
    error = caught.value
    assert (error.kind, error.status_code) == ("http", code)
    if code in {429, 503}:
        assert error.retry_after == 2
    assert "private-body" not in str(error) + caplog.text


@pytest.mark.parametrize(
    "raw, expected",
    [
        (None, None), ("", None), ("-1", None), ("2.5", None), ("NaN", None),
        ("invalid", None), ("0", 0), ("Wed, 21 Oct 2015 07:28:00 GMT", 0),
    ],
)
async def test_invalid_retry_after_differs_from_zero_delay(raw, expected):
    headers = {} if raw is None else {"Retry-After": raw}
    with pytest.raises(ToolTransportError) as caught:
        await _request(httpx.Response(429, headers=headers))
    assert caught.value.retry_after == expected


async def test_retry_after_http_date():
    target = datetime.now(UTC).replace(microsecond=0) + timedelta(minutes=2)
    before = datetime.now(UTC)
    date = format_datetime(target, usegmt=True)
    with pytest.raises(ToolTransportError) as caught:
        await _request(httpx.Response(503, headers={"Retry-After": date}))
    after = datetime.now(UTC)
    delay = caught.value.retry_after
    assert (target - after).total_seconds() <= delay <= (target - before).total_seconds()


@pytest.mark.parametrize(
    "error, cause, kind",
    [
        (httpx.ConnectTimeout, None, "connect_timeout"),
        (httpx.ReadTimeout, None, "read_timeout"),
        (httpx.WriteTimeout, None, "write_timeout"),
        (httpx.PoolTimeout, None, "pool_timeout"),
        (httpx.ReadError, ConnectionResetError(), "connection_reset"),
        (httpx.ConnectError, ConnectionRefusedError(), "connect_error"),
        (httpx.ConnectError, socket.gaierror(socket.EAI_AGAIN, "temporary"), "connect_error"),
        (httpx.ConnectError, ssl.SSLCertVerificationError(), "unknown"),
        (httpx.ConnectError, None, "unknown"),
        (httpx.ReadError, None, "unknown"),
    ],
)
async def test_transport_classification_preserves_cause_without_leaking(error, cause, kind, caplog):
    source = error("private-network-details")
    source.__cause__ = cause
    with pytest.raises(ToolTransportError) as caught:
        await _request(source)
    assert caught.value.kind == kind
    assert caught.value.status_code is None
    assert caught.value.__cause__ is source
    assert "private-network-details" not in str(caught.value) + caplog.text


@pytest.mark.parametrize("method", ["POST", "GET"])
@pytest.mark.parametrize(
    "body, kind",
    [
        (b"private-body", "invalid_json"),
        (b'{"ok":true,"note":"private-body"}', "invalid_dto"),
        (b'{"ok":true,"truncated":false,"data":["private-body"]}', "invalid_dto"),
    ],
)
async def test_invalid_response_is_a_contract_error(body, kind, method, caplog):
    with pytest.raises(ToolContractError) as caught:
        await _request(httpx.Response(200, content=body), method)
    assert caught.value.kind == kind
    assert caught.value.__cause__ is not None
    assert "private-body" not in str(caught.value) + caplog.text


@pytest.mark.parametrize("code, exception", [
    (401, InternalAuthError), (503, ToolTransportError), (200, ToolContractError),
])
async def test_status_is_checked_before_reading_malformed_gzip(code, exception):
    response = httpx.Response(
        code,
        headers={"Content-Encoding": "gzip", "Retry-After": "2"},
        stream=httpx.ByteStream(b"not-gzip"),
    )
    with pytest.raises(exception) as caught:
        await _request(response)
    assert response.is_closed
    assert response.is_stream_consumed == (code == 200)
    if code == 503:
        assert caught.value.status_code == 503 and caught.value.retry_after == 2
    if code == 200:
        assert caught.value.kind == "invalid_encoding"


async def test_deep_json_is_a_contract_error_and_closes_response():
    response = httpx.Response(200, stream=httpx.ByteStream(b"[" * 5000 + b"]" * 5000))
    with pytest.raises(ToolContractError) as caught:
        await _request(response)
    assert caught.value.kind == "invalid_json"
    assert isinstance(caught.value.__cause__, RecursionError)
    assert response.is_closed


async def test_cancel_during_response_read_closes_stream():
    class InterruptedStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"{"
            raise asyncio.CancelledError

    response = httpx.Response(200, stream=InterruptedStream())
    with pytest.raises(asyncio.CancelledError):
        await _request(response)
    assert response.is_closed


@pytest.mark.parametrize("payload, error", [
    ([], ToolContractError),
    ({"code": 0, "data": {"invalid": "private-body"}}, ToolContractError),
    ({"code": 1, "message": "private-body"}, JavaClientError),
])
async def test_non_envelope_description_status_errors_are_safe(payload, error):
    with pytest.raises(error) as caught:
        await _request(httpx.Response(200, json=payload), "GET", describe=True)
    assert "private-body" not in str(caught.value)


@pytest.mark.parametrize("method", ["POST", "GET"])
async def test_business_failure_remains_an_envelope(method):
    body = {"ok": False, "truncated": False, "note": "类不存在"}
    result = await _request(httpx.Response(200, json=body), method)
    assert result.ok is False and result.note == body["note"]


async def test_auth_failure_is_fatal(caplog):
    with pytest.raises(InternalAuthError) as caught:
        await _request(httpx.Response(401, text="private-body"))
    assert "private-body" not in str(caught.value) + caplog.text


@pytest.mark.parametrize("error", [asyncio.CancelledError(), AttributeError()])
async def test_unrelated_exceptions_propagate(error):
    with pytest.raises(type(error)):
        await _request(error)
