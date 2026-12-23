"""Regressions for summaries, hook writes, failures, and structured memories."""

import asyncio
from datetime import datetime
from datetime import timezone
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from google.adk.events.event import Event
from google.adk.events.event_actions import EventActions
from google.adk.memory.memory_entry import MemoryEntry
from google.adk.sessions.base_session_service import GetSessionConfig
from google.adk.sessions.session import Session
from google.genai import _transformers
from google.genai import Client as GeminiClient
from google.genai import types
import pytest

from adk_redis import MemoryWriteError
from adk_redis import RedisLongTermMemoryService
from adk_redis import RedisLongTermMemoryServiceConfig
from adk_redis import RedisSessionMemoryService
from adk_redis import RedisSessionMemoryServiceConfig
from adk_redis.tools.memory import CreateMemoryTool
from adk_redis.tools.memory import GetMemoryTool
from adk_redis.tools.memory import MemoryPromptTool
from adk_redis.tools.memory import MemoryToolConfig
from adk_redis.tools.memory import SearchMemoryTool
from adk_redis.tools.memory import UpdateMemoryTool

NS = "ns_" + "a" * 32
NOW = datetime(2026, 12, 23, tzinfo=timezone.utc)
ATTRIBUTES = {"diet": ["vegetarian"], "budget": 40, "accessible": True}


class Client:
  """Open client with individually controllable SDK responses."""

  def __init__(self):
    self.bulk_create_long_term_memories_async = AsyncMock(
        return_value=SimpleNamespace(created=["memory-1"], errors=[])
    )
    self.search_long_term_memory_async = AsyncMock(
        return_value=SimpleNamespace(items=[])
    )
    self.add_session_event_async = AsyncMock()
    self.get_session_memory_async = AsyncMock(
        return_value=SimpleNamespace(events=[])
    )
    self.list_sessions_async = AsyncMock(
        return_value=SimpleNamespace(items=[], next_cursor=None)
    )
    self.delete_session_memory_async = AsyncMock()
    self.get_long_term_memory_async = AsyncMock()
    self.upsert_long_term_memory_async = AsyncMock(
        return_value=SimpleNamespace(memory_id="memory-1")
    )

  async def __aenter__(self):
    return self

  async def __aexit__(self, *args):
    return None


@pytest.fixture
def client(monkeypatch):
  client = Client()
  for cls in (
      RedisLongTermMemoryService,
      RedisSessionMemoryService,
      CreateMemoryTool,
      GetMemoryTool,
      SearchMemoryTool,
      MemoryPromptTool,
      UpdateMemoryTool,
  ):
    monkeypatch.setattr(cls, "_get_client", lambda self: client)
  return client


@pytest.fixture
def memories():
  return RedisLongTermMemoryService(
      RedisLongTermMemoryServiceConfig(default_namespace=NS)
  )


@pytest.fixture
def sessions():
  return RedisSessionMemoryService(
      RedisSessionMemoryServiceConfig(default_namespace=NS)
  )


@pytest.fixture
def config():
  return MemoryToolConfig(default_namespace=NS, default_owner_id="alice")


@pytest.fixture
def session():
  return Session(
      id="chat", app_name="app", user_id="alice", state={"before": True}
  )


@pytest.fixture
def event():
  return Event(
      id="turn-1",
      author="user",
      timestamp=NOW.timestamp(),
      content=types.Content(
          role="user", parts=[types.Part(text="I prefer vegetarian meals")]
      ),
      actions=EventActions(
          state_delta={"diet": "vegetarian", "temp:scratch": True}
      ),
  )


@pytest.fixture
def record():
  return SimpleNamespace(
      memory_id="memory-1",
      text="Travel preferences",
      owner_id="alice",
      namespace_id=NS,
      memory_type="trip_preference",
      attributes=ATTRIBUTES,
      topics=["travel"],
      session_id="chat",
      revision="rev-1",
      created_at=NOW,
  )


def sdk_error(status):
  error = RuntimeError(f"HTTP {status}")
  error.status_code = status
  return error


async def test_summary_is_context_before_retained_turns(
    client, sessions, memories
):
  client.get_session_memory_async.return_value = SimpleNamespace(
      summary=SimpleNamespace(
          text="The user needs vegetarian meals.",
          summarized_up_to_event_id="old-9",
          updated_at=NOW,
      ),
      events=[
          SimpleNamespace(
              event_id="new-10",
              role="USER",
              created_at=NOW,
              content=[{"text": "Find a restaurant"}],
              metadata={},
          )
      ],
  )
  session = await sessions.get_session(
      app_name="app", user_id="alice", session_id="chat"
  )
  assert [e.content.parts[0].text for e in session.events] == [
      "Summary of earlier conversation:\nThe user needs vegetarian meals.",
      "Find a restaurant",
  ]
  again = await sessions.get_session(
      app_name="app", user_id="alice", session_id="chat"
  )
  assert again.events[0].id == session.events[0].id
  await memories.add_session_to_memory(session)
  records = client.bulk_create_long_term_memories_async.call_args.kwargs[
      "memories"
  ]
  assert len(records) == 1
  assert "Find a restaurant" in records[0]["text"]


async def test_summary_only_session_and_explicit_zero_event_limit(
    client, sessions
):
  client.get_session_memory_async.return_value = SimpleNamespace(
      summary=SimpleNamespace(
          text="Earlier decisions",
          summarized_up_to_event_id="old",
          updated_at=NOW,
      ),
      events=[],
  )
  result = await sessions.get_session(
      app_name="app", user_id="alice", session_id="chat"
  )
  assert len(result.events) == 1
  empty = await sessions.get_session(
      app_name="app",
      user_id="alice",
      session_id="chat",
      config=GetSessionConfig(num_recent_events=0),
  )
  assert empty.events == []


async def test_failed_append_is_visible_and_retry_keeps_identity(
    client, sessions, session, event
):
  client.add_session_event_async.side_effect = [sdk_error(503), None, None]
  before = session.model_dump()
  with pytest.raises(RuntimeError, match="503"):
    await sessions.append_event(session, event)
  assert session.model_dump() == before
  assert event.actions.state_delta["temp:scratch"] is True
  await sessions.append_event(session, event)
  await sessions.append_event(session, event)
  calls = [
      call.kwargs for call in client.add_session_event_async.call_args_list
  ]
  assert len(calls) == 2
  assert calls[0] == calls[1]
  assert calls[0]["idempotency_key"]
  assert "temp:scratch" not in calls[0]["metadata"]["state_delta"]
  assert len(session.events) == 1
  assert session.state["diet"] == "vegetarian"
  assert session.state["temp:scratch"] is True


async def test_append_key_is_bound_to_session_and_event(
    client, sessions, session, event
):
  await sessions.append_event(session, event)
  other = session.model_copy(deep=True, update={"id": "other", "events": []})
  await sessions.append_event(other, event)
  await sessions.append_event(
      session, event.model_copy(update={"id": "turn-2"})
  )
  assert (
      len(
          {
              call.kwargs["idempotency_key"]
              for call in client.add_session_event_async.call_args_list
          }
      )
      == 3
  )


@pytest.mark.parametrize("operation", ["get", "list", "delete", "list_item"])
async def test_session_errors_are_not_missing_or_empty(
    client, sessions, operation
):
  error = sdk_error(403)
  if operation == "get":
    client.get_session_memory_async.side_effect = error
    action = sessions.get_session(
        app_name="app", user_id="alice", session_id="chat"
    )
  elif operation == "delete":
    client.delete_session_memory_async.side_effect = error
    action = sessions.delete_session(
        app_name="app", user_id="alice", session_id="chat"
    )
  else:
    if operation == "list_item":
      client.list_sessions_async.return_value = SimpleNamespace(
          items=[SimpleNamespace(session_id="chat")], next_cursor=None
      )
      client.get_session_memory_async.side_effect = error
    else:
      client.list_sessions_async.side_effect = error
    action = sessions.list_sessions(app_name="app", user_id="alice")
  with pytest.raises(RuntimeError, match="403"):
    await action


async def test_session_missing_remains_distinct_from_failure(client, sessions):
  client.get_session_memory_async.side_effect = sdk_error(404)
  client.delete_session_memory_async.side_effect = sdk_error(404)
  result = await sessions.get_session(
      app_name="app", user_id="alice", session_id="chat"
  )
  assert result.events == []
  await sessions.delete_session(
      app_name="app", user_id="alice", session_id="chat"
  )


async def test_batch_partial_failure_reports_successful_ids(client, memories):
  errors = [SimpleNamespace(memory_id="bad", status=422)]
  client.bulk_create_long_term_memories_async.return_value = SimpleNamespace(
      created=["good"], errors=errors
  )
  with pytest.raises(MemoryWriteError) as failure:
    await memories.add_memory(
        app_name="app",
        user_id="alice",
        memories=[
            MemoryEntry(
                id=id, content=types.Content(parts=[types.Part(text=id)])
            )
            for id in ("good", "bad")
        ],
    )
  assert failure.value.created_ids == ["good"]
  assert failure.value.errors == errors


@pytest.mark.parametrize("operation", ["search", "write", "events"])
async def test_memory_errors_propagate(client, memories, event, operation):
  error = sdk_error(401)
  client.search_long_term_memory_async.side_effect = error
  client.bulk_create_long_term_memories_async.side_effect = error
  with pytest.raises(RuntimeError, match="401"):
    if operation == "search":
      await memories.search_memory(
          app_name="app", user_id="alice", query="travel"
      )
    elif operation == "events":
      await memories.add_events_to_memory(
          app_name="app", user_id="alice", events=[event]
      )
    else:
      await memories.add_memory(
          app_name="app",
          user_id="alice",
          memories=[
              MemoryEntry(
                  content=types.Content(parts=[types.Part(text="travel")])
              )
          ],
      )


async def test_batch_keys_and_custom_fields_survive_retry(client, memories):
  entry = MemoryEntry(
      content=types.Content(parts=[types.Part(text="Travel preferences")]),
      custom_metadata={
          "memory_type": "trip_preference",
          "attributes": ATTRIBUTES,
      },
  )
  for _ in range(2):
    await memories.add_memory(app_name="app", user_id="alice", memories=[entry])
  calls = client.bulk_create_long_term_memories_async.call_args_list
  assert calls[0] == calls[1]
  assert calls[0].kwargs["idempotency_key"]
  assert calls[0].kwargs["memories"][0]["attributes"] == ATTRIBUTES
  assert calls[0].kwargs["memories"][0]["memoryType"] == "trip_preference"


async def test_tool_keys_preserve_insert_only_and_explicit_retry(
    client, config
):
  tool = CreateMemoryTool(config=config)
  args = {
      "content": "Travel preferences",
      "memory_type": "trip_preference",
      "attributes": ATTRIBUTES,
  }
  for _ in range(2):
    assert (await tool.run_async(args=args))["status"] == "success"
  calls = client.bulk_create_long_term_memories_async.call_args_list
  assert (
      calls[0].kwargs["idempotency_key"] != calls[1].kwargs["idempotency_key"]
  )
  for _ in range(2):
    await tool.run_async(args={**args, "idempotency_key": "retry-1"})
  calls = client.bulk_create_long_term_memories_async.call_args_list
  assert calls[2] == calls[3]
  assert calls[2].kwargs["memories"][0]["attributes"] == ATTRIBUTES
  assert calls[2].kwargs["memories"][0]["memoryType"] == "trip_preference"


async def test_tool_invocation_identity_controls_replay_key(client, config):
  tool = CreateMemoryTool(config=config)
  context = SimpleNamespace(
      user_id="alice", invocation_id="run", function_call_id="call"
  )
  for key in ("model-controlled-1", "model-controlled-2"):
    await tool.run_async(
        args={"content": "Tea", "idempotency_key": key}, tool_context=context
    )
  calls = client.bulk_create_long_term_memories_async.call_args_list
  assert calls[0] == calls[1]
  assert "idempotency_key" not in tool._get_declaration().parameters.properties


@pytest.mark.parametrize("hybrid", [False, True])
async def test_structured_results_reach_service_tools_and_prompt(
    client, memories, config, record, hybrid
):
  payload = vars(record).copy()
  if hybrid:
    payload["hybrid_score"] = 0.03
    # The real SDK returns a Pydantic record; this mapping uses accepted aliases.
  client.search_long_term_memory_async.return_value = {"items": [payload]}
  memories._config.hybrid = hybrid
  config.hybrid = hybrid
  result = await memories.search_memory(
      app_name="app", user_id="alice", query="travel"
  )
  assert result.memories[0].custom_metadata["attributes"] == ATTRIBUTES
  searched = await SearchMemoryTool(config=config).run_async(
      args={"query": "travel"}
  )
  assert searched["memories"][0]["attributes"] == ATTRIBUTES
  prompt = await MemoryPromptTool(config=config).run_async(
      args={"query": "travel"}
  )
  assert '"budget": 40' in prompt["enriched_prompt"]
  client.get_long_term_memory_async.return_value = record
  fetched = await GetMemoryTool(config=config).run_async(
      args={"memory_id": "memory-1"}
  )
  assert fetched["memory"]["attributes"] == ATTRIBUTES


async def test_attribute_update_preserves_fields_and_checks_revision(
    client, config, record
):
  client.get_long_term_memory_async.return_value = record
  result = await UpdateMemoryTool(config=config).run_async(
      args={"memory_id": "memory-1", "attributes": {"budget": 50}}
  )
  assert result["status"] == "success"
  assert client.upsert_long_term_memory_async.call_args.kwargs == {
      "memory_id": "memory-1",
      "text": record.text,
      "owner_id": "alice",
      "namespace_id": NS,
      "memory_type": "trip_preference",
      "session_id": "chat",
      "topics": ["travel"],
      "attributes": {"budget": 50},
      "expected_revision": "rev-1",
  }


@pytest.mark.parametrize("failure", ["owner", "namespace", "revision", "stale"])
async def test_attribute_update_cannot_bypass_scope_or_revision(
    client, config, record, failure
):
  if failure == "owner":
    record.owner_id = "bob"
  elif failure == "namespace":
    record.namespace_id = "ns_" + "b" * 32
  elif failure == "revision":
    record.revision = None
  else:
    client.upsert_long_term_memory_async.side_effect = sdk_error(412)
  client.get_long_term_memory_async.return_value = record
  result = await UpdateMemoryTool(config=config).run_async(
      args={"memory_id": "memory-1", "attributes": {}}
  )
  assert result["status"] == "error"
  if failure != "stale":
    client.upsert_long_term_memory_async.assert_not_awaited()


async def test_json_encoded_attributes_work_with_gemini_tool_schema(
    client, config
):
  tool = CreateMemoryTool(config=config)
  with GeminiClient(api_key="test-only") as gemini:
    for tool_type in (CreateMemoryTool, UpdateMemoryTool):
      schema = (
          tool_type(config=config)
          ._get_declaration()
          .parameters.model_dump(exclude_none=True, by_alias=True)
      )
      # The Developer API rejects free-form additionalProperties schemas.
      _transformers.process_schema(schema, gemini._api_client)
  result = await tool.run_async(
      args={
          "content": "Profile",
          "memory_type": "trip_preference",
          "attributes": json.dumps(ATTRIBUTES),
      }
  )
  assert result["status"] == "success"
  assert (
      client.bulk_create_long_term_memories_async.call_args.kwargs["memories"][
          0
      ]["attributes"]
      == ATTRIBUTES
  )


@pytest.mark.parametrize("attributes", ["[1,2]", [1, 2], "not JSON"])
async def test_invalid_attributes_fail_before_writing(
    client, config, attributes
):
  result = await CreateMemoryTool(config=config).run_async(
      args={"content": "Profile", "attributes": attributes}
  )
  assert result["status"] == "error"
  client.bulk_create_long_term_memories_async.assert_not_awaited()


async def test_known_replay_rejects_changed_payload_and_preserves_local_containers(
    client, sessions, session, event
):
  original_state, original_history = session.state, session.events
  await sessions.append_event(session, event)
  assert session.state is original_state
  assert session.events is original_history
  changed = event.model_copy(deep=True)
  changed.content.parts[0].text = "Changed turn"
  with pytest.raises(ValueError, match="different content"):
    await sessions.append_event(session, changed)
  assert client.add_session_event_async.await_count == 1
  assert len(session.events) == 1


async def test_overlapping_appends_do_not_lose_committed_events_or_state(
    client, sessions, session, event
):
  both_started = asyncio.Event()
  started = 0

  async def persist(**kwargs):
    nonlocal started
    started += 1
    if started == 2:
      both_started.set()
    await asyncio.wait_for(both_started.wait(), timeout=2)

  client.add_session_event_async.side_effect = persist
  other = event.model_copy(
      deep=True,
      update={
          "id": "turn-2",
          "actions": EventActions(state_delta={"seat": "aisle"}),
      },
  )
  await asyncio.gather(
      sessions.append_event(session, event),
      sessions.append_event(session, other),
  )
  assert {item.id for item in session.events} == {"turn-1", "turn-2"}
  assert session.state["diet"] == "vegetarian"
  assert session.state["seat"] == "aisle"
