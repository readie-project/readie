"""Public proxy configuration keeps its rate limit, body and streaming controls."""

from pathlib import Path

import pytest

NGINX = Path(__file__).resolve().parents[2] / "nginx"


@pytest.mark.parametrize("config", ["nginx.local.conf", "nginx.prod.conf"])
def test_public_execution_keeps_rate_limit_body_and_stream_controls(
    config: str,
) -> None:
    text = (NGINX / config).read_text()
    assert "limit_req zone=playground" in text
    assert "client_max_body_size 32k;" in text
    assert "proxy_buffering off;" in text


def _server_block(text: str, server_name: str) -> str:
    """The text from one server_name directive to the next server block, or the file end."""
    start = text.index(f"server_name {server_name}")
    end = text.find("server {", start)
    return text[start:] if end == -1 else text[start:end]


def test_run_hostname_serves_only_its_endpoints_healthz_and_stats() -> None:
    text = (NGINX / "nginx.prod.conf").read_text()
    block = _server_block(text, "run.readie.org")
    assert "location = / {" in block
    assert "location = /healthz {" in block
    assert "location = /stats {" in block
    assert "grpc_pass" not in block
    assert "location / {\n            return 404;" in block
    # The root path is the endpoint, and the service route is /run.
    assert "proxy_pass http://playground/run;" in block
    assert "limit_req zone=playground" in block
    assert "client_max_body_size 32k;" in block
    assert "proxy_buffering off;" in block


def test_run_hostname_serves_stats_read_only_with_its_own_rate_limit() -> None:
    text = (NGINX / "nginx.prod.conf").read_text()
    assert "limit_req_zone $binary_remote_addr zone=stats:10m" in text
    block = _server_block(text, "run.readie.org")
    stats = block[block.index("location = /stats {") :]
    stats = stats[: stats.index("\n        }")]
    assert "proxy_pass http://playground/stats;" in stats
    assert "limit_req zone=stats" in stats
    assert "if ($request_method != GET)" in stats
    assert "return 405;" in stats


def test_router_block_serves_only_the_api_hostname() -> None:
    text = (NGINX / "nginx.prod.conf").read_text()
    assert "server_name api.readie.org;" in text


def test_run_hostname_also_serves_mcp_with_a_timeout_for_whole_executions() -> None:
    text = (NGINX / "nginx.prod.conf").read_text()
    block = _server_block(text, "run.readie.org")
    mcp = block[block.index("location = /mcp {") :]
    mcp = mcp[: mcp.index("}")]
    assert "proxy_pass http://playground/mcp;" in mcp
    assert "limit_req zone=playground" in mcp
    # Tool calls answer only when the execution ends.
    assert "proxy_read_timeout 1h;" in mcp


@pytest.mark.parametrize("config", ["nginx.local.conf", "nginx.prod.conf"])
def test_playground_prefix_serves_mcp_with_a_timeout_for_whole_executions(config: str) -> None:
    text = (NGINX / config).read_text()
    mcp = text[text.index("location = /playground/mcp {") :]
    mcp = mcp[: mcp.index("}")]
    assert "proxy_pass http://playground/mcp;" in mcp
    assert "limit_req zone=playground" in mcp
    assert "proxy_read_timeout 1h;" in mcp
