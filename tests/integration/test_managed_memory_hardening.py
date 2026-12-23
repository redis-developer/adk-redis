"""Live replay and structured attribute round trips in an isolated namespace."""

from contextlib import AsyncExitStack
import json
import os
import uuid

from google.adk.events.event import Event
from google.adk.memory.memory_entry import MemoryEntry
from google.genai import types
import pytest

from adk_redis import RedisLongTermMemoryService
from adk_redis import RedisLongTermMemoryServiceConfig
from adk_redis import RedisSessionMemoryService
from adk_redis import RedisSessionMemoryServiceConfig
from adk_redis.memory._utils import managed_memory_id
from adk_redis.tools.memory import CreateMemoryTool
from adk_redis.tools.memory import GetMemoryTool
from adk_redis.tools.memory import MemoryToolConfig
from adk_redis.tools.memory import UpdateMemoryTool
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


async def test_memory_service_and_tool_replays(
    unique_namespace: str, unique_user_id: str, iris_cleanup: AsyncExitStack
):
  async with iris_client() as client:
    response = await client.create_namespace_async(
        request={"name": unique_namespace.replace("_", "-"), "scope": "SHARED"}
    )
  namespace_id = response.namespace.namespace_id
  service = RedisLongTermMemoryService(
      RedisLongTermMemoryServiceConfig(
          **_CONNECTION, default_namespace=namespace_id
      )
  )
  config = MemoryToolConfig(
      **_CONNECTION,
      default_namespace=namespace_id,
      default_owner_id=unique_user_id,
  )
  memory_id = f"hardening-{uuid.uuid4().hex}"
  iris_cleanup.push_async_callback(delete_test_memory, memory_id)
  entry = MemoryEntry(
      id=memory_id,
      content=types.Content(
          parts=[types.Part(text="Synthetic travel preferences")]
      ),
  )
  for _ in range(2):
    await service.add_memory(
        app_name="app", user_id=unique_user_id, memories=[entry]
    )
  fetched = await GetMemoryTool(config=config).run_async(
      args={"memory_id": memory_id}
  )
  assert fetched["status"] == "success", fetched
  assert fetched["memory"]["content"] == "Synthetic travel preferences"

  tool = CreateMemoryTool(config=config)
  tool_id = managed_memory_id("client", namespace_id, unique_user_id, "retry")
  iris_cleanup.push_async_callback(delete_test_memory, tool_id)
  args = {
      "id": "retry",
      "content": "Synthetic retry test",
      "idempotency_key": "retry-1",
  }
  first = await tool.run_async(args=args)
  second = await tool.run_async(args=args)
  assert first["status"] == second["status"] == "success", (first, second)
  assert first["memory_id"] == second["memory_id"]
  conflict = await tool.run_async(args={**args, "content": "Changed payload"})
  assert conflict["status"] == "error"


async def test_known_event_replay_does_not_duplicate_server_history(
    unique_namespace: str, unique_user_id: str, iris_cleanup: AsyncExitStack
):
  service = RedisSessionMemoryService(
      RedisSessionMemoryServiceConfig(
          **_CONNECTION, default_namespace=unique_namespace
      )
  )
  session = await service.create_session(app_name="app", user_id=unique_user_id)
  iris_cleanup.push_async_callback(
      service.delete_session,
      app_name="app",
      user_id=unique_user_id,
      session_id=session.id,
  )
  event = Event(
      author="user",
      content=types.Content(
          role="user",
          parts=[types.Part(text="Synthetic retry-safe conversation")],
      ),
  )
  await service.append_event(session, event)
  await service.append_event(session, event)
  stored = await service.get_session(
      app_name="app", user_id=unique_user_id, session_id=session.id
  )
  assert [item.id for item in stored.events] == [event.id]


async def test_registered_custom_type_attributes_round_trip(
    unique_namespace: str, unique_user_id: str, iris_cleanup: AsyncExitStack
):
  memory_type = os.getenv("REDIS_AGENT_MEMORY_TEST_MEMORY_TYPE")
  attributes_json = os.getenv("REDIS_AGENT_MEMORY_TEST_ATTRIBUTES")
  if not memory_type or not attributes_json:
    pytest.skip(
        "Set a registered test custom type and valid JSON attributes to enable"
    )
  attributes = json.loads(attributes_json)
  config = MemoryToolConfig(
      **_CONNECTION,
      default_namespace=unique_namespace,
      default_owner_id=unique_user_id,
  )
  tool = CreateMemoryTool(config=config)
  created = await tool.run_async(
      args={
          "id": "custom",
          "content": "Synthetic custom profile",
          "memory_type": memory_type,
          "attributes": attributes,
      }
  )
  assert created["status"] == "success", created
  memory_id = created["memory_id"]
  iris_cleanup.push_async_callback(delete_test_memory, memory_id)
  fetched = await GetMemoryTool(config=config).run_async(
      args={"memory_id": memory_id}
  )
  assert fetched["memory"]["memory_type"] == memory_type
  assert fetched["memory"]["attributes"] == attributes
  updated = await UpdateMemoryTool(config=config).run_async(
      args={
          "memory_id": memory_id,
          "content": "Updated synthetic custom profile",
          "attributes": attributes,
      }
  )
  assert updated["status"] == "success", updated
  fetched = await GetMemoryTool(config=config).run_async(
      args={"memory_id": memory_id}
  )
  assert fetched["memory"]["attributes"] == attributes
  assert fetched["memory"]["content"] == "Updated synthetic custom profile"
