"""Search and schema contracts exposed to employee MCP clients."""

import pytest

from .test_tool_access import (  # noqa: F401
    MCP_TOKEN,
    _catalog_response,
    _mk_response,
    identity_ctx,
    pooled_http,
    tool_access,
)


def _hit(name, similarity, *, path="/hr-mcp", rank=0.8):
    return {
        "server_path": path,
        "server_name": "人力资源",
        "tool_name": name,
        "description": "查询假期余额",
        "inputSchema": {"type": "object"},
        "similarity_score": similarity,
        "relevance_score": rank,
    }


async def test_default_search_requires_independent_similarity_and_is_compact(
    identity_ctx, pooled_http
):
    pooled_http.queue.append(_mk_response(200, {
        "tools": [
            _hit("qualified", 0.61, rank=0.6),
            _hit("qualified", None, rank=1.0),
            _hit("qualified", 0.65, path="/another-hr"),
            _hit("at_threshold", 0.60, rank=1.0),
            _hit("below_threshold", 0.59, rank=1.0),
        ],
        "servers": [{
            "path": "/hr-mcp",
            "matching_tools": [{"tool_name": "server_only", "relevance_score": 1.0}],
        }],
    }))

    result = await tool_access.search_registry_tools("我还剩多少假", ctx=identity_ctx)

    assert [(r["server_path"], r["tool_name"]) for r in result["results"]] == [
        ("another-hr", "qualified"), ("hr-mcp", "qualified"),
    ]
    first = result["results"][0]
    assert first["server_name"] == "人力资源"
    assert first["similarity_score"] == 0.65
    assert "inputSchema" not in first
    assert "schema_version" not in first


async def test_search_caps_results_at_one_hundred(identity_ctx, pooled_http):
    pooled_http.queue.append(_mk_response(200, {
        "tools": [_hit(f"tool-{i}", 0.80) for i in range(110)],
    }))

    result = await tool_access.search_registry_tools("查用量", ctx=identity_ctx)

    assert result["total_candidates"] == 110
    assert result["returned"] == 100
    assert result["truncated"] is True


async def test_requests_authorized_candidate_budget_and_can_include_schema(
    identity_ctx, pooled_http
):
    pooled_http.queue.append(_mk_response(200, {
        "tools": [_hit("qualified", 0.8)],
        "tool_candidates_truncated": True,
    }))

    result = await tool_access.search_registry_tools(
        "查假期", max_results=1, ctx=identity_ctx, include_schema=True
    )

    request = pooled_http.captured["kwargs"]
    assert request["headers"] == {"Authorization": f"Bearer {MCP_TOKEN}"}
    assert request["json"]["tool_candidate_limit"] > 100
    assert request["json"]["entity_types"] == ["mcp_tool"]
    assert result["truncated"] is True
    match = result["results"][0]
    assert match["inputSchema"] == {"type": "object"}
    assert match["schema_version"] == tool_access._schema_version(match["inputSchema"])


async def test_schema_lookup_uses_employee_catalog_only(identity_ctx, pooled_http):
    schema = {"type": "object", "properties": {"month": {"type": "integer"}}}
    pooled_http.queue.append(_catalog_response(schema))

    result = await tool_access.get_registry_tool_schema("hr-mcp", "query_employee", identity_ctx)

    assert result["inputSchema"] == schema
    assert result["schema_version"] == tool_access._schema_version(schema)
    assert pooled_http.captured["url"].endswith("/api/servers/hr-mcp")
    assert pooled_http.captured["kwargs"]["headers"] == {"Authorization": f"Bearer {MCP_TOKEN}"}


async def test_schema_lookup_rejects_unlisted_tool(identity_ctx, pooled_http):
    pooled_http.queue.append(_catalog_response({"type": "object"}))

    with pytest.raises(tool_access.ToolAccessError, match=r"\[not_found\]"):
        await tool_access.get_registry_tool_schema("hr-mcp", "restricted_tool", identity_ctx)


async def test_schema_lookup_excludes_security_blocked_tool(identity_ctx, pooled_http):
    pooled_http.queue.append(_mk_response(200, {
        "tool_list": [{
            "name": "blocked_tool", "inputSchema": {"type": "object"}, "blocked": True,
        }],
    }))

    with pytest.raises(tool_access.ToolAccessError, match=r"\[not_found\]"):
        await tool_access.get_registry_tool_schema("hr-mcp", "blocked_tool", identity_ctx)
