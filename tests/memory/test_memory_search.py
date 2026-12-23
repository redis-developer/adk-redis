"""Managed search filters, paging and scores through the real SDK transport."""

import json
from types import SimpleNamespace

from google.adk.memory.base_memory_service import SearchMemoryResponse
from google.genai import _transformers
from google.genai import Client as GeminiClient
import httpx
import pytest

from adk_redis import MemorySearchPage
from adk_redis import RedisLongTermMemoryService
from adk_redis import RedisLongTermMemoryServiceConfig
from adk_redis.memory._search import search_request
from adk_redis.tools.memory import MemoryToolConfig
from adk_redis.tools.memory import SearchMemoryTool
from tests.memory.test_hybrid_memory import connection as connection
from tests.memory.test_hybrid_memory import hit as hit
from tests.memory.test_hybrid_memory import NAMESPACE_ID
from tests.memory.test_hybrid_memory import transport as transport

_errors = pytest.importorskip("redis_agent_memory.errors")

FILTERS = {
    "topics": {"in": ["travel"], "ne": "private"},
    "memoryType": {"eq": "travel_profile"},
    "sessionId": {"in": ["session-1", "session-2"]},
    "createdAt": {"gte": "2026-12-01T00:00:00Z"},
    "attributes": {
        "diet": {"list": ["vegetarian"]},
        "budget": {"number": 40},
        "accessible": {"boolean": True},
        "city": {"string": "Paris"},
    },
}


@pytest.mark.parametrize("hybrid", [False, True])
@pytest.mark.parametrize("consumer", ["service", "tool"])
async def test_filters_cursor_and_scores_survive_sdk(
    connection, transport, hit, hybrid, consumer
):
  hit["score"] = 0.0
  hit["attributes"] = {"budget": 40}
  transport[1].extend(
      [
          httpx.Response(
              200, json={"items": [hit], "nextCursor": "opaque-page-2"}
          ),
          httpx.Response(200, json={"items": []}),
      ]
  )
  options = {"query": "travel", "filters": FILTERS, "limit": 1}
  if consumer == "service":
    service = RedisLongTermMemoryService(
        RedisLongTermMemoryServiceConfig(**connection, hybrid=hybrid)
    )
    first = await service.search_memory_page(
        app_name="app", user_id="alice", **options
    )
    assert isinstance(first, MemorySearchPage)
    assert first.memories[0].custom_metadata["score"] == 0.0
    assert first.memories[0].custom_metadata["attributes"] == {"budget": 40}
    assert ("hybrid_score" in first.memories[0].custom_metadata) == hybrid
    assert first.next_cursor == "opaque-page-2"
    second = await service.search_memory_page(
        app_name="app", user_id="alice", cursor=first.next_cursor, **options
    )
    assert second.memories == [] and second.next_cursor is None
  else:
    tool = SearchMemoryTool(
        config=MemoryToolConfig(**connection, hybrid=hybrid)
    )
    options["filters"] = json.dumps(FILTERS)
    context = SimpleNamespace(user_id="alice")
    first = await tool.run_async(
        args={**options, "user_id": "mallory"}, tool_context=context
    )
    assert first["status"] == "success", first
    assert first["memories"][0]["score"] == 0.0
    assert ("hybrid_score" in first["memories"][0]) == hybrid
    assert first["next_cursor"] == "opaque-page-2"
    second = await tool.run_async(
        args={**options, "cursor": first["next_cursor"]}, tool_context=context
    )
    assert second["memories"] == [] and second["next_cursor"] is None
  bodies = [json.loads(request.content) for request in transport[0]]
  assert bodies[1] == {**bodies[0], "cursor": "opaque-page-2"}
  assert bodies[0]["filter"] == {
      **FILTERS,
      "op": "ALL",
      "ownerId": {"eq": "alice"},
      "namespaceId": {"eq": NAMESPACE_ID},
  }
  assert bodies[0].get("hybrid", False) == hybrid


async def test_filter_only_sort_no_threshold_or_fabricated_score(
    connection, transport, hit
):
  del hit["hybridScore"]
  transport[1].append(httpx.Response(200, json={"items": [hit]}))
  service = RedisLongTermMemoryService(
      RedisLongTermMemoryServiceConfig(**connection, similarity_threshold=0.5)
  )
  page = await service.search_memory_page(
      app_name="app",
      user_id="alice",
      filters={"topics": {"all": ["travel"]}},
      sort_by="updatedAt",
      sort_order="ASC",
  )
  body = json.loads(transport[0][0].content)
  assert body["sortBy"] == "updatedAt" and body["sortOrder"] == "ASC"
  assert "query" not in body and "minScore" not in body
  assert "score" not in page.memories[0].custom_metadata
  assert "hybrid_score" not in page.memories[0].custom_metadata


@pytest.mark.parametrize("consumer", ["service", "tool"])
async def test_empty_page_keeps_continuation(connection, transport, consumer):
  transport[1].append(
      httpx.Response(200, json={"items": [], "nextCursor": "continue"})
  )
  if consumer == "service":
    service = RedisLongTermMemoryService(
        RedisLongTermMemoryServiceConfig(**connection)
    )
    page = await service.search_memory_page(app_name="app", user_id="alice")
    assert page.memories == [] and page.next_cursor == "continue"
  else:
    tool = SearchMemoryTool(
        config=MemoryToolConfig(**connection, default_owner_id="alice")
    )
    result = await tool.run_async(args={})
    assert result == {
        "status": "success",
        "memories": [],
        "count": 0,
        "next_cursor": "continue",
    }
  assert len(transport[0]) == 1


async def test_adk_interface_keeps_response_type_and_semantic_score(
    connection, transport, hit
):
  hit["score"] = 0.9
  service = RedisLongTermMemoryService(
      RedisLongTermMemoryServiceConfig(**connection)
  )
  result = await service.search_memory(
      app_name="app", user_id="alice", query="travel"
  )
  assert type(result) is SearchMemoryResponse
  assert result.memories[0].custom_metadata["score"] == 0.9


@pytest.mark.parametrize(
    "options",
    [
        {"filters": {"ownerId": {"eq": "bob"}}},
        {"filters": {"namespaceId": {"eq": "other"}}},
        {"filters": {"op": "ANY"}},
        {"filters": {"unnamespaced": True}},
        {"filters": {"memory_type": {"eq": "semantic"}}},
        {"filters": {"topics": {"equals": "travel"}}},
        {"filters": {"topics": {"in": "travel"}}},
        {"filters": {"topics": {"in": []}}},
        {"filters": {"createdAt": {"gte": "2026-12-01"}}},
        {"filters": {"attributes": {"budget": {"number": True}}}},
        {"filters": {"attributes": {"budget": {"number": float("nan")}}}},
        {"filters": {"attributes": {"budget": {"number": 1, "string": "1"}}}},
        {"filters": {"attributes": {"budget": {"gt": 1}}}},
        {"filters": "[]"},
        {"filters": "{"},
        {"query": ""},
        {"query": " "},
        {"query": 42},
        {"limit": 0},
        {"limit": 101},
        {"limit": True},
        {"limit": 1.5},
        {"cursor": ""},
        {"cursor": 123},
        {"sort_by": "text"},
        {"sort_order": "ascending"},
        {"sort_order": "ASC"},
        {"query": "travel", "sort_by": "createdAt"},
        {"query": "travel", "sort_order": "ASC"},
    ],
)
async def test_bad_options_rejected_before_network(
    connection, transport, options
):
  service = RedisLongTermMemoryService(
      RedisLongTermMemoryServiceConfig(**connection)
  )
  with pytest.raises(ValueError):
    await service.search_memory_page(app_name="app", user_id="alice", **options)
  tool = SearchMemoryTool(
      config=MemoryToolConfig(**connection, default_owner_id="alice")
  )
  result = await tool.run_async(args=options)
  assert result["status"] == "error"
  assert transport[0] == []


def test_hybrid_requires_query_and_rejects_threshold():
  with pytest.raises(ValueError, match="Hybrid query"):
    search_request(query=None, limit=1, hybrid=True)
  with pytest.raises(ValueError, match="threshold"):
    search_request(query="travel", limit=1, hybrid=True, min_score=0.5)


@pytest.mark.parametrize("hybrid", [False, True])
def test_gemini_accepts_search_declaration(hybrid):
  declaration = SearchMemoryTool(
      config=MemoryToolConfig(hybrid=hybrid)
  )._get_declaration()
  assert ("query" in declaration.parameters.required) == hybrid
  schema = declaration.parameters.model_dump(exclude_none=True)
  with GeminiClient(api_key="unused") as client:
    _transformers.process_schema(schema, client._api_client)
  assert "filters" in schema["properties"]
  assert "user_id" not in schema["properties"]


async def test_invalid_cursor_is_an_error_not_an_empty_page(
    connection, transport
):
  transport[1].extend(
      [
          httpx.Response(
              400,
              json={
                  "type": "about:blank",
                  "title": "Invalid cursor",
                  "status": 400,
                  "detail": "Invalid cursor",
              },
          ),
          httpx.Response(
              400,
              json={
                  "type": "about:blank",
                  "title": "Invalid cursor",
                  "status": 400,
                  "detail": "Invalid cursor",
              },
          ),
      ]
  )
  service = RedisLongTermMemoryService(
      RedisLongTermMemoryServiceConfig(**connection)
  )
  with pytest.raises(_errors.AgentMemoryError) as error:
    await service.search_memory_page(
        app_name="app", user_id="alice", cursor="invalid"
    )
  assert error.value.status_code == 400
  tool = SearchMemoryTool(
      config=MemoryToolConfig(**connection, default_owner_id="alice")
  )
  result = await tool.run_async(args={"cursor": "invalid"})
  assert result["status"] == "error"
  assert "memories" not in result


async def test_missing_owner_and_unsupported_backend_fail_before_network(
    connection, transport
):
  service = RedisLongTermMemoryService(
      RedisLongTermMemoryServiceConfig(**connection)
  )
  with pytest.raises(ValueError, match="user_id"):
    await service.search_memory_page(app_name="app", user_id="")
  with pytest.warns(DeprecationWarning):
    legacy = RedisLongTermMemoryService(
        RedisLongTermMemoryServiceConfig(backend="opensource-agent-memory")
    )
  with pytest.raises(ValueError, match="requires backend"):
    await legacy.search_memory_page(app_name="app", user_id="alice")
  with pytest.warns(DeprecationWarning):
    tool = SearchMemoryTool(
        config=MemoryToolConfig(backend="opensource-agent-memory")
    )
  result = await tool.run_async(
      args={"query": "travel", "filters": {"topics": {"eq": "travel"}}}
  )
  assert result["status"] == "error" and "require backend" in result["message"]
  assert "filters" not in tool._get_declaration().parameters.properties
  assert tool._get_declaration().parameters.required == ["query"]
  assert transport[0] == []
