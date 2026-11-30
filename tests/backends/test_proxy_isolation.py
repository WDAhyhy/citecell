"""本地后端环境代理隔离与重定向禁用回归测试（ARCH §12 / ADR-012，Part 2 #1）。"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from typing import Iterator

import pytest

from citecell.backends import OpenAICompatibleBackend
from citecell.interfaces import BackendError
from citecell.models import ChatMessage, ChatRequest

OK_RESPONSE = {
    "model": "local-test-model",
    "choices": [{"message": {"content": '{"fields": []}'}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 8, "completion_tokens": 3},
}
SECRET_DOC_TEXT = "机密采购标的金额：人民币伍佰万元整"


@contextmanager
def _local_http_server(
    status: int = 200,
    response_body: dict | None = OK_RESPONSE,
    extra_headers: dict[str, str] | None = None,
) -> Iterator[tuple[int, list[dict[str, str]]]]:
    """在 127.0.0.1 临时端口启动真实 HTTP 服务端，记录收到的每次请求。"""
    hits: list[dict[str, str]] = []
    payload = json.dumps(response_body or {}).encode("utf-8")
    hdrs = dict(extra_headers or {})

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b""
            hits.append(
                {
                    "path": self.path,
                    "host": self.headers.get("Host", ""),
                    "body": raw.decode("utf-8", errors="replace"),
                }
            )
            self.send_response(status)
            for k, v in hdrs.items():
                self.send_header(k, v)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_port, hits
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


def _clear_proxy_bypass(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "no_proxy",
        "NO_PROXY",
        "http_proxy",
        "HTTP_PROXY",
        "https_proxy",
        "HTTPS_PROXY",
        "all_proxy",
        "ALL_PROXY",
    ):
        monkeypatch.delenv(var, raising=False)


def _secret_request() -> ChatRequest:
    return ChatRequest(
        messages=[ChatMessage(role="user", content=SECRET_DOC_TEXT)],
        json_schema={"type": "object"},
        timeout_s=5.0,
    )


def test_local_backend_ignores_http_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_proxy_bypass(monkeypatch)
    with _local_http_server() as (proxy_port, proxy_hits), _local_http_server() as (
        backend_port,
        backend_hits,
    ):
        monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{proxy_port}")
        monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{proxy_port}")

        backend = OpenAICompatibleBackend(
            base_url=f"http://localhost:{backend_port}/v1",
            model="local-test-model",
            allow_remote_backend=False,
            max_transport_retries=0,
        )
        resp = asyncio.run(backend.chat(_secret_request()))

        assert resp.content == '{"fields": []}'
        assert len(backend_hits) == 1
        assert len(proxy_hits) == 0
        assert SECRET_DOC_TEXT in backend_hits[0]["body"]


def test_local_backend_ignores_all_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_proxy_bypass(monkeypatch)
    with _local_http_server() as (proxy_port, proxy_hits), _local_http_server() as (
        backend_port,
        backend_hits,
    ):
        monkeypatch.setenv("ALL_PROXY", f"http://127.0.0.1:{proxy_port}")
        monkeypatch.setenv("all_proxy", f"http://127.0.0.1:{proxy_port}")

        backend = OpenAICompatibleBackend(
            base_url=f"http://localhost:{backend_port}/v1",
            model="local-test-model",
            allow_remote_backend=False,
            max_transport_retries=0,
        )
        asyncio.run(backend.chat(_secret_request()))

        assert len(backend_hits) == 1
        assert len(proxy_hits) == 0


def test_allow_remote_backend_true_preserves_trust_env(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_proxy_bypass(monkeypatch)
    with _local_http_server() as (proxy_port, proxy_hits), _local_http_server() as (
        backend_port,
        backend_hits,
    ):
        monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{proxy_port}")
        monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{proxy_port}")

        backend = OpenAICompatibleBackend(
            base_url=f"http://localhost:{backend_port}/v1",
            model="local-test-model",
            allow_remote_backend=True,
            max_transport_retries=0,
        )
        resp = asyncio.run(backend.chat(_secret_request()))

        assert resp.content == '{"fields": []}'
        assert len(proxy_hits) == 1
        assert len(backend_hits) == 0


def test_redirects_are_never_followed(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_proxy_bypass(monkeypatch)
    with _local_http_server() as (target_port, target_hits), _local_http_server(
        status=307,
        response_body={"redirect": True},
        extra_headers={"Location": f"http://127.0.0.1:{target_port}/v1/chat/completions"},
    ) as (redirect_port, redirect_hits):
        backend = OpenAICompatibleBackend(
            base_url=f"http://localhost:{redirect_port}/v1",
            model="local-test-model",
            allow_remote_backend=False,
            max_transport_retries=0,
        )
        with pytest.raises(BackendError):
            asyncio.run(backend.chat(_secret_request()))

        assert len(redirect_hits) == 1
        assert len(target_hits) == 0
