"""Live filter-only, semantic and hybrid pagination in isolated namespaces."""

from contextlib import AsyncExitStack
import uuid

from google.adk.memory.memory_entry import MemoryEntry
from google.genai import types
import pytest

from adk_redis import RedisLongTermMemoryService
from adk_redis import RedisLongTermMemoryServiceConfig
from adk_redis.tools.memory import MemoryToolConfig
from adk_redis.tools.memory import SearchMemoryTool
from tests.integration.conftest import delete_test_memory
from tests.integration.conftest import iris_client
from tests.integration.conftest import REDIS_AGENT_MEMORY_API_KEY
from tests.integration.conftest import REDIS_AGENT_MEMORY_STORE_ID
from tests.integration.conftest import REDIS_AGENT_MEMORY_URL
from tests.integration.conftest import REQUIRES_REDIS_AGENT_MEMORY

pytestmark = REQUIRES_REDIS_AGENT_MEMORY
_CONNECTION = {
    "api_base_url": REDIS_AGENT_MEMORY_URL,
    "api_key": REDIS_AGENT_MEMORY_API_KEY,
    "store_id": REDIS_AGENT_MEMORY_STORE_ID,
}


@pytest.mark.parametrize("mode", ["filter", "semantic", "hybrid"])
async def test_scoped_filtered_pages(
    unique_namespace: str,
    unique_user_id: str,
    iris_cleanup: AsyncExitStack,
    mode: str,
):
  async with iris_client() as client:
    response = await client.create_namespace_async(
        request={"name": unique_namespace.replace("_", "-"), "scope": "SHARED"}
    )
    other = await client.create_namespace_async(
        request={
            "name": unique_namespace.replace("_", "-") + "-other",
            "scope": "SHARED",
        }
    )
  namespace_id = response.namespace.namespace_id
  service = RedisLongTermMemoryService(
      RedisLongTermMemoryServiceConfig(
          **_CONNECTION, default_namespace=namespace_id, hybrid=mode == "hybrid"
      )
  )
  expected = set()
  for index, (owner, topics, session, namespace) in enumerate(
      [
          (unique_user_id, ["travel"], "session-1", namespace_id),
          (unique_user_id, ["travel"], "session-1", namespace_id),
          (unique_user_id, ["travel"], "session-1", namespace_id),
          (unique_user_id + "-other", ["travel"], "session-1", namespace_id),
          (unique_user_id, ["food"], "session-1", namespace_id),
          (unique_user_id, ["travel"], "session-2", namespace_id),
          (
              unique_user_id,
              ["travel"],
              "session-1",
              other.namespace.namespace_id,
          ),
      ]
  ):
    memory_id = "search-test-" + uuid.uuid4().hex
    iris_cleanup.push_async_callback(delete_test_memory, memory_id)
    await service.add_memory(
        app_name="app",
        user_id=owner,
        custom_metadata={"namespace": namespace},
        memories=[
            MemoryEntry(
                id=memory_id,
                content=types.Content(
                    parts=[
                        types.Part(
                            text=f"Synthetic travel preference {index}: train journeys to Paris."
                        )
                    ]
                ),
                custom_metadata={
                    "topics": topics,
                    "session_id": session,
                },
            )
        ],
    )
    if index < 3:
      expected.add(memory_id)

  options = {
      "limit": 1,
      "filters": {
          "topics": {"eq": "travel"},
          "memoryType": {"eq": "semantic"},
          "sessionId": {"eq": "session-1"},
          "createdAt": {"gte": "2020-01-01T00:00:00Z"},
      },
  }
  if mode == "filter":
    options.update(sort_by="createdAt", sort_order="ASC")
  else:
    options["query"] = "travel preference train Paris"

  # Exercise the service first page and tool continuation against the same cursor.
  first = await service.search_memory_page(
      app_name="app", user_id=unique_user_id, **options
  )
  assert len(first.memories) == 1 and first.next_cursor
  seen = [first.memories[0].id]
  scores = [first.memories[0].custom_metadata]
  cursor = first.next_cursor
  tool = SearchMemoryTool(
      config=MemoryToolConfig(
          **_CONNECTION,
          default_namespace=namespace_id,
          default_owner_id=unique_user_id,
          hybrid=mode == "hybrid",
      )
  )
  cursors = set()
  for _ in range(10):
    assert cursor not in cursors
    cursors.add(cursor)
    page = await tool.run_async(args={**options, "cursor": cursor})
    assert page["status"] == "success", page
    seen.extend(item["id"] for item in page["memories"])
    scores.extend(page["memories"])
    cursor = page["next_cursor"]
    if cursor is None:
      break
  assert cursor is None
  assert len(seen) == len(set(seen)) == 3
  assert set(seen) == expected
  if mode == "semantic":
    assert all(0 <= item["score"] <= 1 for item in scores)
  elif mode == "hybrid":
    assert all(item["hybrid_score"] > 0 for item in scores)
  else:
    assert all(
        "score" not in item and "hybrid_score" not in item for item in scores
    )
