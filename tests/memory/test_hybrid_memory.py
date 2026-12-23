"""Verify the current LTM wire contract and ADK hybrid recall surfaces."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from adk_redis import RedisLongTermMemoryService
from adk_redis import RedisLongTermMemoryServiceConfig
from adk_redis.memory import _hybrid
from adk_redis.memory import _iris
from adk_redis.tools.memory import MemoryPromptTool
from adk_redis.tools.memory import MemoryToolConfig
from adk_redis.tools.memory import SearchMemoryTool

pytest.importorskip("redis_iris.agent_memory")
_sdk = pytest.importorskip("redis_agent_memory")
_errors = pytest.importorskip("redis_agent_memory.errors")
NAMESPACE_ID = "ns_" + "a" * 32
OTHER_NAMESPACE_ID = "ns_" + "b" * 32


@pytest.fixture
def connection():
  return {
      "api_base_url": "https://memory.example",
      "api_key": "test-key",
      "store_id": "test-store",
      "default_namespace": NAMESPACE_ID,
  }


@pytest.fixture
def hit():
  return {
      "memoryId": "atlas-policy",
      "text": "Atlas Pro has a 30 day refund window.",
      "ownerId": "alice",
      "namespaceId": NAMESPACE_ID,
      "hybridScore": 0.032,
      "createdAt": "2026-12-23T12:00:00Z",
      "updatedAt": "2026-12-23T12:00:00Z",
  }


@pytest.fixture
def transport(monkeypatch, hit):
  requests = []
  responses = []

  def handle(request):
    requests.append(request)
    return (
        responses.pop(0)
        if responses
        else httpx.Response(200, json={"items": [hit]})
    )

  monkeypatch.setattr(
      _iris.iris_memory,
      "connect",
      lambda settings: _sdk.AgentMemory(
          server_url=settings.url,
          api_key=settings.api_key,
          store_id=settings.store_id,
          async_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
          retry_config=None,
      ),
  )
  return requests, responses


@pytest.fixture
async def sdk(connection, transport):
  service = RedisLongTermMemoryService(
      RedisLongTermMemoryServiceConfig(**connection)
  )
  async with service._agent_memory() as client:
    yield client


async def test_service_sends_hybrid_scope_and_keeps_score(
    connection, transport
):
  service = RedisLongTermMemoryService(
      RedisLongTermMemoryServiceConfig(**connection, hybrid=True)
  )
  response = await service.search_memory(
      app_name="app", user_id="alice", query="Atlas Pro refund"
  )
  request = transport[0][0]
  assert (
      request.url.path
      == "/iris/data/v1/agent-memory/stores/test-store/memories/search"
  )
  assert request.headers["Authorization"] == "Bearer test-key"
  assert json.loads(request.content) == {
      "query": "Atlas Pro refund",
      "hybrid": True,
      "limit": 10,
      "filter": {
          "namespaceId": {"eq": NAMESPACE_ID},
          "ownerId": {"eq": "alice"},
          "op": "ALL",
      },
  }
  memory = response.memories[0]
  assert memory.id == "atlas-policy"
  assert memory.custom_metadata["hybrid_score"] == 0.032
  assert "score" not in memory.custom_metadata
  assert memory.timestamp == "2026-12-23T12:00:00+00:00"


async def test_tool_uses_invocation_owner_and_distinct_scores(
    connection, transport, hit
):
  hit["score"] = 0.82
  config = MemoryToolConfig(**connection, hybrid=True, default_owner_id="bob")
  tool = SearchMemoryTool(config=config)
  result = await tool.run_async(
      args={"query": "Atlas Pro", "limit": 3, "user_id": "mallory"},
      tool_context=SimpleNamespace(user_id="alice"),
  )
  assert result["status"] == "success"
  assert result["memories"][0]["hybrid_score"] == 0.032
  assert result["memories"][0]["score"] == 0.82
  body = json.loads(transport[0][0].content)
  assert body["filter"]["ownerId"] == {"eq": "alice"}
  assert body["limit"] == 3
  assert "user_id" not in tool._get_declaration().parameters.properties


async def test_prompt_uses_hybrid_recall(connection, transport):
  tool = MemoryPromptTool(
      config=MemoryToolConfig(
          **connection, hybrid=True, default_owner_id="alice"
      )
  )
  result = await tool.run_async(
      args={"query": "Atlas Pro", "system_prompt": "Be helpful."}
  )
  assert result["status"] == "success"
  assert result["memories_used"] == 1
  assert "30 day refund" in result["enriched_prompt"]
  assert result["enriched_prompt"].startswith("Be helpful.")
  assert json.loads(transport[0][0].content)["hybrid"] is True


@pytest.mark.parametrize(
    "field,value", [("ownerId", "bob"), ("namespaceId", OTHER_NAMESPACE_ID)]
)
async def test_service_rejects_out_of_scope_hits(
    connection, transport, hit, field, value
):
  hit[field] = value
  service = RedisLongTermMemoryService(
      RedisLongTermMemoryServiceConfig(**connection, hybrid=True)
  )
  with pytest.raises(PermissionError):
    await service.search_memory(
        app_name="app", user_id="alice", query="Atlas Pro"
    )


async def test_missing_hybrid_score_is_not_silent_semantic_fallback(
    connection, transport, hit
):
  del hit["hybridScore"]
  tool = SearchMemoryTool(
      config=MemoryToolConfig(
          **connection, hybrid=True, default_owner_id="alice"
      )
  )
  result = await tool.run_async(args={"query": "Atlas Pro"})
  assert result["status"] == "error"
  assert "hybridScore" in result["message"]


async def test_retry_indexing_and_preserve_request(
    connection, transport, monkeypatch, sdk
):
  transport[1].append(httpx.Response(424, json={"message": "indexing"}))
  sleep = AsyncMock()
  monkeypatch.setattr(_hybrid.asyncio, "sleep", sleep)
  records = await _hybrid.search_hybrid_memories(
      agent_memory=sdk,
      namespace_id=NAMESPACE_ID,
      owner_id="alice",
      query="Atlas Pro",
      limit=2,
  )
  assert len(records) == 1
  assert len(transport[0]) == 2
  assert transport[0][0].content == transport[0][1].content
  sleep.assert_awaited_once_with(0.5)


@pytest.mark.parametrize("status,attempts", [(424, 4), (401, 1), (501, 1)])
async def test_errors_are_not_empty_success(
    connection, transport, monkeypatch, status, attempts
):
  transport[1].extend(
      httpx.Response(status, json={"message": "unavailable"})
      for _ in range(attempts)
  )
  monkeypatch.setattr(_hybrid.asyncio, "sleep", AsyncMock())
  service = RedisLongTermMemoryService(
      RedisLongTermMemoryServiceConfig(**connection, hybrid=True)
  )
  with pytest.raises(_errors.AgentMemoryError):
    await service.search_memory(
        app_name="app", user_id="alice", query="Atlas Pro"
    )
  assert len(transport[0]) == attempts


@pytest.mark.parametrize(
    "overrides",
    [
        {"owner_id": None},
        {"query": " "},
        {"query": "é" * 2049},
        {"limit": 101},
        {"limit": True},
    ],
)
async def test_invalid_request_never_reaches_server(
    connection, transport, overrides, sdk
):
  args = dict(
      agent_memory=sdk,
      namespace_id=NAMESPACE_ID,
      owner_id="alice",
      query="Atlas Pro",
      limit=10,
  )
  args.update(overrides)
  with pytest.raises(ValueError):
    await _hybrid.search_hybrid_memories(**args)
  assert not transport[0]


@pytest.mark.parametrize(
    "config_type", [MemoryToolConfig, RedisLongTermMemoryServiceConfig]
)
@pytest.mark.parametrize(
    "settings",
    [
        {"backend": "opensource-agent-memory"},
        {"distance_threshold": 0.0},
    ],
)
def test_invalid_hybrid_configuration(config_type, settings):
  with pytest.raises(ValueError):
    config_type(hybrid=True, **settings)


def test_hybrid_rejects_similarity_threshold():
  with pytest.raises(ValueError):
    RedisLongTermMemoryServiceConfig(hybrid=True, similarity_threshold=0.7)


async def test_namespace_name_uses_shared_resolver(connection, transport):
  connection["default_namespace"] = "team-memory"
  transport[1].append(
      httpx.Response(
          200,
          json={
              "items": [
                  {
                      "namespaceId": NAMESPACE_ID,
                      "name": "team-memory",
                      "path": "/team-memory",
                      "revision": "rev-1",
                      "rootId": NAMESPACE_ID,
                      "scope": "SHARED",
                      "state": "ACTIVE",
                      "createdAt": "2026-12-23T12:00:00Z",
                      "updatedAt": "2026-12-23T12:00:00Z",
                  }
              ]
          },
      )
  )
  tool = SearchMemoryTool(
      config=MemoryToolConfig(
          **connection, hybrid=True, default_owner_id="alice"
      )
  )
  result = await tool.run_async(args={"query": "Atlas Pro"})
  assert result["status"] == "success"
  assert transport[0][0].method == "GET"
  assert transport[0][0].url.path.endswith("/namespaces")
  assert json.loads(transport[0][1].content)["filter"]["namespaceId"] == {
      "eq": NAMESPACE_ID
  }


async def test_hybrid_does_not_create_missing_namespace(connection, transport):
  connection["default_namespace"] = "missing"
  transport[1].append(httpx.Response(200, json={"items": []}))
  service = RedisLongTermMemoryService(
      RedisLongTermMemoryServiceConfig(**connection, hybrid=True)
  )
  result = await service.search_memory(
      app_name="app", user_id="alice", query="Atlas Pro"
  )
  assert not result.memories
  assert len(transport[0]) == 1
  assert transport[0][0].method == "GET"
