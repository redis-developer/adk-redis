# Copyright 2025 Redis, Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Tests for Redis Agent Memory tools."""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from adk_redis import OPENSOURCE_AGENT_MEMORY_BACKEND
from adk_redis import REDIS_AGENT_MEMORY_BACKEND
from adk_redis.memory._utils import managed_memory_id
from adk_redis.tools.memory import CreateMemoryTool
from adk_redis.tools.memory import DeleteMemoryTool
from adk_redis.tools.memory import GetMemoryTool
from adk_redis.tools.memory import MemoryPromptTool
from adk_redis.tools.memory import MemoryToolConfig
from adk_redis.tools.memory import SearchMemoryTool
from adk_redis.tools.memory import UpdateMemoryTool
from tests.agent_memory_fakes import FakeNamespaces
from tests.agent_memory_fakes import namespace_id_for

TEST_NS_ID = namespace_id_for("test-ns")


class FakeAgentMemory(FakeNamespaces):
  """Fake async Redis Agent Memory client."""

  def __init__(self):
    self.init_namespaces("test-ns")
    self.created_records = []
    self.deleted_ids = []
    self.search_request = None
    self.update_kwargs = None
    self.memory_namespace = "test-ns"
    self.memory_owner_id = "alice"
    self.active_gets = 0
    self.max_concurrent_gets = 0

  async def __aenter__(self):
    return self

  async def __aexit__(self, exc_type, exc_val, exc_tb):
    return None

  async def bulk_create_long_term_memories_async(
      self, *, memories, idempotency_key
  ):
    self.created_records.extend(memories)
    return SimpleNamespace(
        created=[memory["memoryId"] for memory in memories],
        errors=None,
    )

  async def search_long_term_memory_async(self, *, request):
    self.search_request = request
    return SimpleNamespace(
        items=[
            SimpleNamespace(
                memory_id="memory-1",
                text="The user prefers window seats.",
                topics=["travel"],
                memory_type="semantic",
                created_at=None,
            )
        ]
    )

  async def update_long_term_memory_async(self, **kwargs):
    self.update_kwargs = kwargs
    return SimpleNamespace(memory_id=kwargs["memory_id"])

  async def get_long_term_memory_async(self, *, memory_id):
    self.active_gets += 1
    self.max_concurrent_gets = max(self.max_concurrent_gets, self.active_gets)
    try:
      await asyncio.sleep(0)
      return SimpleNamespace(
          memory_id=memory_id,
          namespace_id=namespace_id_for(self.memory_namespace),
          owner_id=self.memory_owner_id,
          revision="rev-1",
      )
    finally:
      self.active_gets -= 1

  async def bulk_delete_long_term_memories_async(self, *, memory_ids):
    self.deleted_ids.extend(memory_ids)
    return SimpleNamespace(deleted=memory_ids, errors=None)


class FakeAgentMemoryServerClient:
  """Fake self-hosted Agent Memory Server client."""

  def __init__(self):
    self.add_memory_kwargs = None
    self.edit_memory_kwargs = None
    self.deleted_ids = []
    self.memory_namespace = "test_ns"
    self.memory_user_id = "alice"
    self.active_gets = 0
    self.max_concurrent_gets = 0

  async def add_memory_tool(self, **kwargs):
    self.add_memory_kwargs = kwargs
    return {
        "success": True,
        "memory_id": "memory-1",
        "summary": "Memory created successfully",
    }

  async def get_long_term_memory(self, *, memory_id):
    self.active_gets += 1
    self.max_concurrent_gets = max(self.max_concurrent_gets, self.active_gets)
    try:
      await asyncio.sleep(0)
      return SimpleNamespace(
          id=memory_id,
          namespace=self.memory_namespace,
          user_id=self.memory_user_id,
      )
    finally:
      self.active_gets -= 1

  async def edit_long_term_memory(self, **kwargs):
    self.edit_memory_kwargs = kwargs
    return SimpleNamespace(id=kwargs["memory_id"])

  async def delete_long_term_memories(self, *, memory_ids):
    self.deleted_ids.extend(memory_ids)
    return SimpleNamespace(status=f"ok: deleted {len(memory_ids)}")


@pytest.fixture
def config():
  """Create memory tool config."""
  return MemoryToolConfig(
      default_namespace="test_ns",
      default_owner_id="alice",
  )


@pytest.fixture
def fake_client():
  """Create fake Redis Agent Memory client."""
  return FakeAgentMemory()


def test_memory_tool_config_accepts_opensource_backend():
  """Memory tool config accepts the self-hosted backend value."""
  assert (
      MemoryToolConfig(backend=OPENSOURCE_AGENT_MEMORY_BACKEND).backend
      == OPENSOURCE_AGENT_MEMORY_BACKEND
  )


def test_get_user_id_resolution_order(config):
  """_get_user_id resolves context user, explicit arg, then defaults."""
  tool = SearchMemoryTool(config=config)
  tool_context = SimpleNamespace(user_id="context-user")

  # The tool_context user beats an explicit argument from model output.
  assert (
      tool._get_user_id("explicit-user", tool_context=tool_context)
      == "context-user"
  )

  # An explicit argument applies to direct calls with no context user.
  assert tool._get_user_id("explicit-user") == "explicit-user"

  # The tool_context user beats configured defaults.
  assert tool._get_user_id(None, tool_context=tool_context) == "context-user"

  # Configured defaults still apply with no tool_context.
  assert tool._get_user_id(None) == "alice"


def test_get_user_id_without_defaults_returns_none():
  """Direct calls can omit the owner."""
  tool = SearchMemoryTool(config=MemoryToolConfig())
  assert tool._get_user_id(None) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("context", [SimpleNamespace(user_id=""), object()])
async def test_search_rejects_context_without_user(config, context):
  tool = SearchMemoryTool(config=config)
  with patch.object(tool, "_get_client", side_effect=AssertionError) as client:
    result = await tool.run_async(
        args={"query": "tea", "user_id": "alice"}, tool_context=context
    )
  assert result["status"] == "error"
  client.assert_not_called()


@pytest.mark.asyncio
async def test_search_memory_tool_scopes_to_tool_context_user(
    config, fake_client
):
  """SearchMemoryTool scopes search to the ADK tool_context user."""
  tool = SearchMemoryTool(config=config)
  tool_context = SimpleNamespace(user_id="bob")
  with patch.object(tool, "_get_client", return_value=fake_client):
    result = await tool.run_async(
        args={"query": "seat"}, tool_context=tool_context
    )

  assert result["status"] == "success"
  assert fake_client.search_request["filter"] == {
      "op": "ALL",
      "namespaceId": {"eq": TEST_NS_ID},
      "ownerId": {"eq": "bob"},
  }


@pytest.mark.asyncio
async def test_create_memory_tool_uses_tool_context_user(config, fake_client):
  """CreateMemoryTool stamps records with the ADK tool_context user."""
  tool = CreateMemoryTool(config=config)
  tool_context = SimpleNamespace(user_id="bob")
  with patch.object(tool, "_get_client", return_value=fake_client):
    result = await tool.run_async(
        args={"content": "User likes tea."}, tool_context=tool_context
    )

  assert result["status"] == "success"
  assert fake_client.created_records[0]["ownerId"] == "bob"


@pytest.mark.asyncio
async def test_create_memory_tool_writes_record(config, fake_client):
  """CreateMemoryTool writes a Redis Agent Memory record."""
  assert config.backend == REDIS_AGENT_MEMORY_BACKEND
  tool = CreateMemoryTool(config=config)
  with patch.object(tool, "_get_client", return_value=fake_client):
    result = await tool.run_async(args={"content": "User likes tea."})

  assert result["status"] == "success"
  assert fake_client.created_records[0]["text"] == "User likes tea."
  assert fake_client.created_records[0]["ownerId"] == "alice"
  assert fake_client.created_records[0]["namespaceId"] == TEST_NS_ID
  assert fake_client.created_records[0]["memoryType"] == "semantic"


@pytest.mark.asyncio
async def test_create_memory_tool_uses_client_supplied_id(config, fake_client):
  """CreateMemoryTool derives a scoped ID from a client-supplied id."""
  tool = CreateMemoryTool(config=config)
  with patch.object(tool, "_get_client", return_value=fake_client):
    result = await tool.run_async(
        args={"content": "User likes tea.", "id": "retry-abc-123"}
    )

  assert result["status"] == "success"
  expected_id = managed_memory_id(
      "client", TEST_NS_ID, "alice", "retry-abc-123"
  )
  assert result["memory_id"] == expected_id
  assert fake_client.created_records[0]["memoryId"] == expected_id


@pytest.mark.asyncio
async def test_create_memory_tool_preserves_client_id_uniqueness(
    config, fake_client
):
  """Distinct raw client IDs remain distinct after managed-safe mapping."""
  tool = CreateMemoryTool(config=config)
  with patch.object(tool, "_get_client", return_value=fake_client):
    await tool.run_async(
        args={"content": "User likes tea.", "id": "retry:abc_123"}
    )
    await tool.run_async(
        args={"content": "User likes tea.", "id": "retry_abc_123"}
    )

  assert (
      fake_client.created_records[0]["memoryId"]
      != fake_client.created_records[1]["memoryId"]
  )


@pytest.mark.asyncio
async def test_create_memory_tool_scopes_client_id(config, fake_client):
  """The same application ID cannot collide across users."""
  tool = CreateMemoryTool(config=config)
  with patch.object(tool, "_get_client", return_value=fake_client):
    await tool.run_async(args={"content": "Alice memory", "id": "request-1"})
    await tool.run_async(
        args={
            "content": "Bob memory",
            "id": "request-1",
            "user_id": "bob",
        }
    )

  assert (
      fake_client.created_records[0]["memoryId"]
      != fake_client.created_records[1]["memoryId"]
  )


@pytest.mark.asyncio
async def test_client_id_preserves_owner_and_retry_id_boundaries(
    config, fake_client
):
  tool = CreateMemoryTool(config=config)
  with patch.object(tool, "_get_client", return_value=fake_client):
    for owner, retry_id in [("team:alice", "first"), ("team", "alice:first")]:
      await tool.run_async(
          args={"content": "Tea", "id": retry_id},
          tool_context=SimpleNamespace(user_id=owner),
      )
  first, second = fake_client.created_records
  assert first["memoryId"] != second["memoryId"]


@pytest.mark.asyncio
async def test_create_memory_tool_scopes_client_id_to_context_user(
    config, fake_client
):
  """Invocation users isolate the same application-level client ID."""
  tool = CreateMemoryTool(config=config)
  with patch.object(tool, "_get_client", return_value=fake_client):
    await tool.run_async(
        args={"content": "Alice memory", "id": "request-1"},
        tool_context=SimpleNamespace(user_id="alice"),
    )
    await tool.run_async(
        args={"content": "Bob memory", "id": "request-1"},
        tool_context=SimpleNamespace(user_id="bob"),
    )

  assert (
      fake_client.created_records[0]["memoryId"]
      != fake_client.created_records[1]["memoryId"]
  )


@pytest.mark.asyncio
async def test_create_memory_tool_treats_zero_as_client_id(config, fake_client):
  """A numeric zero is a supplied client ID, not a missing value."""
  tool = CreateMemoryTool(config=config)
  with patch.object(tool, "_get_client", return_value=fake_client):
    result = await tool.run_async(args={"content": "User likes tea.", "id": 0})

  expected_id = managed_memory_id("client", TEST_NS_ID, "alice", "0")
  assert result["status"] == "success"
  assert fake_client.created_records[0]["memoryId"] == expected_id


@pytest.mark.asyncio
async def test_create_memory_tool_defaults_to_stable_id(config, fake_client):
  """CreateMemoryTool falls back to the stable content-derived ID."""
  tool = CreateMemoryTool(config=config)
  with patch.object(tool, "_get_client", return_value=fake_client):
    result = await tool.run_async(args={"content": "User likes tea."})

  expected_id = managed_memory_id(
      "tool", TEST_NS_ID, "alice", "semantic", "User likes tea."
  )
  assert result["status"] == "success"
  assert fake_client.created_records[0]["memoryId"] == expected_id


@pytest.mark.asyncio
async def test_create_memory_tool_reuses_record_id_for_same_client_id(
    config, fake_client
):
  """Two calls with the same client id send the same record ID."""
  tool = CreateMemoryTool(config=config)
  with patch.object(tool, "_get_client", return_value=fake_client):
    await tool.run_async(args={"content": "First attempt.", "id": "retry-1"})
    await tool.run_async(args={"content": "First attempt.", "id": "retry-1"})

  assert len(fake_client.created_records) == 2
  assert (
      fake_client.created_records[0]["memoryId"]
      == fake_client.created_records[1]["memoryId"]
      == managed_memory_id("client", TEST_NS_ID, "alice", "retry-1")
  )


@pytest.mark.asyncio
async def test_search_memory_tool_uses_owner_and_namespace_filter(
    config, fake_client
):
  """SearchMemoryTool scopes search by owner and namespace."""
  tool = SearchMemoryTool(config=config)
  with patch.object(tool, "_get_client", return_value=fake_client):
    result = await tool.run_async(args={"query": "seat"})

  assert result["status"] == "success"
  assert fake_client.search_request["filter"] == {
      "op": "ALL",
      "namespaceId": {"eq": TEST_NS_ID},
      "ownerId": {"eq": "alice"},
  }


@pytest.mark.asyncio
async def test_memory_prompt_tool_scopes_to_tool_context_user(
    config, fake_client
):
  """MemoryPromptTool scopes its request to the ADK invocation user."""
  tool = MemoryPromptTool(config=config)

  with patch.object(tool, "_get_client", return_value=fake_client):
    result = await tool.run_async(
        args={"query": "seat"},
        tool_context=SimpleNamespace(user_id="bob"),
    )

  assert result["status"] == "success"
  assert fake_client.search_request["filter"] == {
      "op": "ALL",
      "namespaceId": {"eq": TEST_NS_ID},
      "ownerId": {"eq": "bob"},
  }


@pytest.mark.asyncio
async def test_update_memory_tool_calls_update(config, fake_client):
  """UpdateMemoryTool calls Redis Agent Memory update."""
  tool = UpdateMemoryTool(config=config)
  with patch.object(tool, "_get_client", return_value=fake_client):
    result = await tool.run_async(
        args={"memory_id": "memory-1", "content": "Updated"}
    )

  assert result["status"] == "success"
  assert fake_client.update_kwargs == {
      "memory_id": "memory-1",
      "text": "Updated",
      "expected_revision": "rev-1",
  }


@pytest.mark.asyncio
async def test_update_memory_tool_scopes_to_tool_context_user(
    config, fake_client
):
  """UpdateMemoryTool verifies the memory belongs to the invocation user."""
  tool = UpdateMemoryTool(config=config)
  fake_client.memory_owner_id = "bob"

  with patch.object(tool, "_get_client", return_value=fake_client):
    result = await tool.run_async(
        args={"memory_id": "memory-1", "content": "Updated"},
        tool_context=SimpleNamespace(user_id="bob"),
    )

  assert result["status"] == "success"
  assert fake_client.update_kwargs["memory_id"] == "memory-1"


@pytest.mark.asyncio
async def test_opensource_update_rejects_memory_owned_by_another_user():
  """Self-hosted updates cannot mutate another invocation user's memory."""
  fake_client = FakeAgentMemoryServerClient()
  fake_client.memory_user_id = "alice"
  config = MemoryToolConfig(
      backend=OPENSOURCE_AGENT_MEMORY_BACKEND,
      default_namespace="test_ns",
  )
  tool = UpdateMemoryTool(config=config)

  with patch.object(
      tool,
      "_get_agent_memory_server_client",
      return_value=fake_client,
  ):
    result = await tool.run_async(
        args={"memory_id": "memory-1", "content": "Updated"},
        tool_context=SimpleNamespace(user_id="bob"),
    )

  assert result["status"] == "error"
  assert "outside the resolved" in result["message"]
  assert fake_client.edit_memory_kwargs is None


@pytest.mark.asyncio
async def test_delete_memory_tool_calls_bulk_delete(config, fake_client):
  """DeleteMemoryTool deletes memory IDs."""
  tool = DeleteMemoryTool(config=config)
  with patch.object(tool, "_get_client", return_value=fake_client):
    result = await tool.run_async(args={"memory_ids": ["memory-1"]})

  assert result["status"] == "success"
  assert result["deleted_count"] == 1
  assert fake_client.deleted_ids == ["memory-1"]


@pytest.mark.asyncio
async def test_delete_memory_tool_bounds_preflight_concurrency(
    config, fake_client
):
  """Managed delete preflight reads use bounded concurrency."""
  tool = DeleteMemoryTool(config=config)
  memory_ids = [f"memory-{index}" for index in range(25)]

  with patch.object(tool, "_get_client", return_value=fake_client):
    result = await tool.run_async(args={"memory_ids": memory_ids})

  assert result["status"] == "success"
  assert fake_client.max_concurrent_gets == 10
  assert fake_client.deleted_ids == memory_ids


@pytest.mark.asyncio
async def test_opensource_delete_bounds_preflight_concurrency():
  """Self-hosted delete preflight reads use bounded concurrency."""
  fake_client = FakeAgentMemoryServerClient()
  config = MemoryToolConfig(
      backend=OPENSOURCE_AGENT_MEMORY_BACKEND,
      default_namespace="test_ns",
      default_user_id="alice",
  )
  tool = DeleteMemoryTool(config=config)
  memory_ids = [f"memory-{index}" for index in range(25)]

  with patch.object(
      tool,
      "_get_agent_memory_server_client",
      return_value=fake_client,
  ):
    result = await tool.run_async(args={"memory_ids": memory_ids})

  assert result["status"] == "success"
  assert fake_client.max_concurrent_gets == 10
  assert fake_client.deleted_ids == memory_ids


@pytest.mark.asyncio
async def test_delete_memory_tool_rejects_cross_user_ids(config, fake_client):
  """DeleteMemoryTool validates ownership before deleting any memory."""
  tool = DeleteMemoryTool(config=config)
  fake_client.memory_owner_id = "alice"

  with patch.object(tool, "_get_client", return_value=fake_client):
    result = await tool.run_async(
        args={"memory_ids": ["memory-1"]},
        tool_context=SimpleNamespace(user_id="bob"),
    )

  assert result["status"] == "error"
  assert "outside the resolved" in result["message"]
  assert fake_client.deleted_ids == []


@pytest.mark.asyncio
async def test_create_memory_tool_can_use_agent_memory_server_backend():
  """CreateMemoryTool can write through the self-hosted backend."""
  fake_client = FakeAgentMemoryServerClient()
  config = MemoryToolConfig(
      backend=OPENSOURCE_AGENT_MEMORY_BACKEND,
      default_namespace="test_ns",
      default_user_id="alice",
  )
  tool = CreateMemoryTool(config=config)

  with patch.object(
      tool,
      "_get_agent_memory_server_client",
      return_value=fake_client,
  ):
    result = await tool.run_async(args={"content": "User likes tea."})

  assert result["status"] == "success"
  assert fake_client.add_memory_kwargs["text"] == "User likes tea."
  assert fake_client.add_memory_kwargs["namespace"] == "test_ns"
  assert fake_client.add_memory_kwargs["user_id"] == "alice"


@pytest.mark.asyncio
async def test_create_memory_tool_warns_on_client_id_for_self_hosted(caplog):
  """Self-hosted warning explains behavior without exposing the client id."""
  fake_client = FakeAgentMemoryServerClient()
  config = MemoryToolConfig(
      backend=OPENSOURCE_AGENT_MEMORY_BACKEND,
      default_namespace="test_ns",
      default_user_id="alice",
  )
  tool = CreateMemoryTool(config=config)

  with patch.object(
      tool,
      "_get_agent_memory_server_client",
      return_value=fake_client,
  ):
    with caplog.at_level(logging.WARNING, logger="adk_redis"):
      result = await tool.run_async(
          args={"content": "User likes tea.", "id": "retry-abc-123"}
      )

  assert result["status"] == "success"
  assert fake_client.add_memory_kwargs["text"] == "User likes tea."
  assert "retry-abc-123" not in caplog.text
  assert "not supported by the opensource-agent-memory backend" in caplog.text
  assert "Proceeding without the client id" in caplog.text


@pytest.mark.asyncio
async def test_search_tool_does_not_create_a_model_supplied_namespace(
    config, fake_client
):
  """A namespace named by the model is looked up, never created."""
  tool = SearchMemoryTool(config=config)
  with patch.object(tool, "_get_client", return_value=fake_client):
    result = await tool.run_async(args={"query": "seat", "namespace": "other"})

  assert result == {
      "status": "success",
      "memories": [],
      "count": 0,
      "next_cursor": None,
  }
  assert fake_client.created_namespaces == []
  assert fake_client.search_request is None


@pytest.mark.asyncio
async def test_create_tool_rejects_a_model_supplied_namespace_that_is_missing(
    config, fake_client
):
  """CreateMemoryTool refuses to write into a namespace that does not exist."""
  tool = CreateMemoryTool(config=config)
  with patch.object(tool, "_get_client", return_value=fake_client):
    result = await tool.run_async(
        args={"content": "User likes tea.", "namespace": "other"}
    )

  assert result["status"] == "error"
  assert "does not exist" in result["message"]
  assert fake_client.created_namespaces == []
  assert fake_client.created_records == []


@pytest.mark.asyncio
async def test_create_tool_creates_the_configured_namespace_on_first_use(
    config,
):
  """The configured default namespace is created when it does not exist."""
  fake_client = FakeAgentMemory()
  fake_client.init_namespaces()
  tool = CreateMemoryTool(config=config)
  with patch.object(tool, "_get_client", return_value=fake_client):
    result = await tool.run_async(args={"content": "User likes tea."})

  assert result["status"] == "success"
  assert fake_client.created_namespaces == [
      {"name": "test-ns", "scope": "SHARED"}
  ]
  assert fake_client.created_records[0]["namespaceId"] == TEST_NS_ID


def test_opensource_backend_emits_deprecation_warning():
  """Selecting the self-hosted backend warns at the caller's line."""
  config = MemoryToolConfig(backend=OPENSOURCE_AGENT_MEMORY_BACKEND)
  with pytest.warns(DeprecationWarning, match="removed in 0.2.0") as record:
    SearchMemoryTool(config=config)
  assert record[0].filename == __file__


@pytest.mark.asyncio
async def test_search_tool_refuses_a_model_supplied_namespace_id(
    config, fake_client
):
  """A namespace ID from the model cannot reach namespaces names cannot."""
  fake_client.init_namespaces("test-ns", "other")
  tool = SearchMemoryTool(config=config)
  with patch.object(tool, "_get_client", return_value=fake_client):
    result = await tool.run_async(
        args={"query": "seat", "namespace": namespace_id_for("other")}
    )

  assert result == {
      "status": "success",
      "memories": [],
      "count": 0,
      "next_cursor": None,
  }
  assert fake_client.search_request is None


@pytest.mark.parametrize(
    "tool_class",
    [
        CreateMemoryTool,
        DeleteMemoryTool,
        GetMemoryTool,
        MemoryPromptTool,
        SearchMemoryTool,
        UpdateMemoryTool,
    ],
)
def test_tool_declarations_do_not_offer_user_id(config, tool_class):
  """The model is not offered a user_id argument on any memory tool."""
  declaration = tool_class(config=config)._get_declaration()
  assert "user_id" not in declaration.parameters.properties


@pytest.mark.asyncio
async def test_model_user_id_cannot_override_invocation_user(
    config, fake_client
):
  """A user_id argument from the model does not change the scope."""
  context = SimpleNamespace(user_id="bob")
  search = SearchMemoryTool(config=config)
  create = CreateMemoryTool(config=config)
  with patch.object(search, "_get_client", return_value=fake_client):
    await search.run_async(
        args={"query": "seat", "user_id": "alice"}, tool_context=context
    )
  with patch.object(create, "_get_client", return_value=fake_client):
    await create.run_async(
        args={"content": "User likes tea.", "user_id": "alice"},
        tool_context=context,
    )

  assert fake_client.search_request["filter"]["ownerId"] == {"eq": "bob"}
  assert fake_client.created_records[0]["ownerId"] == "bob"


@pytest.mark.asyncio
async def test_model_user_id_cannot_reach_another_users_memory(
    config, fake_client
):
  """An update naming the owner as user_id is still checked as the caller."""
  tool = UpdateMemoryTool(config=config)
  with patch.object(tool, "_get_client", return_value=fake_client):
    result = await tool.run_async(
        args={"memory_id": "memory-1", "content": "Hi", "user_id": "alice"},
        tool_context=SimpleNamespace(user_id="bob"),
    )

  assert result["status"] == "error"
  assert fake_client.update_kwargs is None


@pytest.mark.asyncio
async def test_get_memory_tool_returns_memory_in_scope(config, fake_client):
  """GetMemoryTool returns a memory owned by the caller in the namespace."""
  tool = GetMemoryTool(config=config)
  with patch.object(tool, "_get_client", return_value=fake_client):
    result = await tool.run_async(
        args={"memory_id": "memory-1"},
        tool_context=SimpleNamespace(user_id="alice"),
    )

  assert result["status"] == "success"
  assert result["memory"]["id"] == "memory-1"
  assert result["memory"]["namespace_id"] == TEST_NS_ID


@pytest.mark.asyncio
async def test_get_memory_tool_hides_another_users_memory(config, fake_client):
  """GetMemoryTool reports another user's memory as not found."""
  tool = GetMemoryTool(config=config)
  with patch.object(tool, "_get_client", return_value=fake_client):
    result = await tool.run_async(
        args={"memory_id": "memory-1"},
        tool_context=SimpleNamespace(user_id="bob"),
    )

  assert result == {
      "status": "error",
      "message": "Memory with ID 'memory-1' not found",
  }


@pytest.mark.asyncio
async def test_get_memory_tool_hides_memory_in_another_namespace(
    config, fake_client
):
  """GetMemoryTool reports a memory from another namespace as not found."""
  fake_client.init_namespaces("test-ns", "other-ns")
  fake_client.memory_namespace = "other-ns"
  tool = GetMemoryTool(config=config)
  with patch.object(tool, "_get_client", return_value=fake_client):
    result = await tool.run_async(
        args={"memory_id": "memory-1"},
        tool_context=SimpleNamespace(user_id="alice"),
    )

  assert result["status"] == "error"
  assert "not found" in result["message"]


@pytest.mark.asyncio
async def test_opensource_get_hides_another_users_memory():
  """Self-hosted gets cannot read another invocation user's memory."""
  fake_client = FakeAgentMemoryServerClient()
  config = MemoryToolConfig(
      backend=OPENSOURCE_AGENT_MEMORY_BACKEND,
      default_namespace="test_ns",
  )
  tool = GetMemoryTool(config=config)

  with patch.object(
      tool,
      "_get_agent_memory_server_client",
      return_value=fake_client,
  ):
    result = await tool.run_async(
        args={"memory_id": "memory-1"},
        tool_context=SimpleNamespace(user_id="bob"),
    )

  assert result["status"] == "error"
  assert "not found" in result["message"]
