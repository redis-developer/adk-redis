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

"""Redis session memory service for ADK."""

from __future__ import annotations

from contextlib import asynccontextmanager
from importlib import import_module
import logging
import time
from typing import Any, AsyncIterator, Literal
import uuid

from google.adk.events.event import Event
from google.adk.events.event_actions import EventActions
from google.adk.sessions.base_session_service import BaseSessionService
from google.adk.sessions.base_session_service import GetSessionConfig
from google.adk.sessions.base_session_service import ListSessionsResponse
from google.adk.sessions.session import Session
from google.genai import types
from pydantic import BaseModel
from pydantic import Field
from typing_extensions import override

from adk_redis.memory._backends import MemoryBackendName
from adk_redis.memory._backends import OPENSOURCE_AGENT_MEMORY_BACKEND
from adk_redis.memory._backends import REDIS_AGENT_MEMORY_BACKEND
from adk_redis.memory._backends import warn_if_deprecated_backend
from adk_redis.memory._iris import connect_managed_memory
from adk_redis.memory._iris import ManagedMemoryUnavailable
from adk_redis.memory._namespaces import is_namespace_id
from adk_redis.memory._namespaces import resolve_namespace_id
from adk_redis.memory._utils import extract_text_from_event
from adk_redis.memory._utils import is_not_found_error
from adk_redis.memory._utils import managed_memory_id
from adk_redis.memory._utils import managed_scope_digest
from adk_redis.memory._utils import read_field
from adk_redis.memory._utils import sanitize_managed_identifier
from adk_redis.memory._utils import timestamp_to_datetime

logger = logging.getLogger(__name__)

try:
  _agent_memory_client_module = import_module("agent_memory_client")
  _agent_memory_exceptions_module = import_module(
      "agent_memory_client.exceptions"
  )
  _agent_memory_models_module = import_module("agent_memory_client.models")
except ImportError:
  _MemoryAPIClient: Any = None
  _MemoryClientConfig: Any = None

  class _FallbackMemoryNotFoundError(Exception):
    """Fallback used when agent-memory-client is not installed."""

  _MemoryNotFoundError: Any = _FallbackMemoryNotFoundError
  _MemoryMessage: Any = None
  _MemoryStrategyConfig: Any = None
else:
  _MemoryAPIClient = _agent_memory_client_module.MemoryAPIClient
  _MemoryClientConfig = _agent_memory_client_module.MemoryClientConfig
  _MemoryNotFoundError = _agent_memory_exceptions_module.MemoryNotFoundError
  _MemoryMessage = _agent_memory_models_module.MemoryMessage
  _MemoryStrategyConfig = _agent_memory_models_module.MemoryStrategyConfig


class RedisSessionMemoryServiceConfig(BaseModel):
  """Configuration for Redis session memory service.

  Attributes:
      backend: Memory backend to use.
      api_base_url: Memory API base URL.
      api_key: Redis Agent Memory API key.
      store_id: Redis Agent Memory store ID.
      timeout: HTTP request timeout in seconds.
      timeout_ms: Optional SDK timeout in milliseconds.
      default_namespace: Shared root name or namespace ID for session isolation.
      model_name: Backward-compatible option retained from the previous client.
      context_window_max: Backward-compatible option retained from the
        previous client.
      extraction_strategy: Backward-compatible option retained from the
        previous client.
      extraction_strategy_config: Backward-compatible option retained from the
        previous client.
      session_ttl_seconds: Backward-compatible option retained from the
        previous client.
  """

  backend: MemoryBackendName = "redis-agent-memory"
  api_base_url: str = Field(default="http://localhost:8000")
  api_key: str | None = None
  store_id: str | None = None
  timeout: float = Field(default=30.0, gt=0.0)
  timeout_ms: int | None = Field(default=None, ge=1)
  default_namespace: str | None = None
  model_name: str | None = None
  context_window_max: int | None = Field(default=None, ge=1)
  extraction_strategy: Literal[
      "discrete", "summary", "preferences", "custom"
  ] = "discrete"
  extraction_strategy_config: dict[str, Any] = Field(default_factory=dict)
  session_ttl_seconds: int | None = Field(default=None, ge=1)


class RedisSessionMemoryService(BaseSessionService):
  """Session service backed by Redis memory backends.

  Redis Agent Memory stores session events by session ID. The self-hosted
  Agent Memory Server stores sessions in Working Memory. Returned ADK
  sessions keep the original caller-facing session ID for both backends.
  """

  def __init__(self, config: RedisSessionMemoryServiceConfig | None = None):
    """Initialize the Redis Agent Memory session service.

    Args:
        config: Configuration for the service. If None, defaults are used.
    """
    self._config = config or RedisSessionMemoryServiceConfig()
    warn_if_deprecated_backend(self._config.backend)

  def _get_client(self) -> Any:
    """Get a backend client for compatibility with existing tests."""
    if self._config.backend == OPENSOURCE_AGENT_MEMORY_BACKEND:
      return self._get_agent_memory_server_client()
    return connect_managed_memory(
        url=(
            self._config.api_base_url
            if "api_base_url" in self._config.model_fields_set
            else None
        ),
        api_key=self._config.api_key,
        store_id=self._config.store_id,
        timeout=self._config.timeout,
        timeout_ms=self._config.timeout_ms,
    )

  def _get_agent_memory_server_client(self) -> Any:
    """Get a self-hosted Agent Memory Server client."""
    if _MemoryAPIClient is None or _MemoryClientConfig is None:
      raise ImportError(
          "agent-memory-client package is required for the "
          "opensource-agent-memory backend. Install it with: "
          "pip install adk-redis[memory]"
      )

    client_config = _MemoryClientConfig(
        base_url=self._config.api_base_url,
        timeout=self._config.timeout,
        default_namespace=self._config.default_namespace,
        default_model_name=self._config.model_name,
        default_context_window_max=self._config.context_window_max,
    )
    return _MemoryAPIClient(client_config)

  @asynccontextmanager
  async def _agent_memory(self) -> AsyncIterator[Any]:
    """Yield a Redis Agent Memory client and close SDK resources."""
    client = self._get_client()
    if hasattr(client, "__aenter__"):
      async with client as agent_memory:
        yield agent_memory
    else:
      yield client

  def _get_namespace(self, app_name: str) -> str:
    """Get namespace from config or app_name."""
    namespace = self._config.default_namespace or app_name
    if self._config.backend == REDIS_AGENT_MEMORY_BACKEND and not (
        is_namespace_id(namespace)
    ):
      return sanitize_managed_identifier(namespace)
    return namespace

  async def _managed_namespace_id(
      self, agent_memory: Any, app_name: str, *, create: bool
  ) -> str | None:
    """Resolve the Redis Agent Memory namespace ID for an app."""
    return await resolve_namespace_id(
        agent_memory,
        name=self._get_namespace(app_name),
        create=create,
    )

  def _storage_session_id(
      self, *, namespace_id: str, user_id: str, session_id: str
  ) -> str:
    """Hash the immutable namespace ID, ADK user and session into 64 hex digits."""
    return managed_scope_digest(namespace_id, user_id, session_id)

  def _session_scope_from_response(
      self, response: object
  ) -> tuple[str, str] | None:
    """Read the original ADK user and session IDs from stored event metadata."""
    for redis_event in read_field(response, "events", []) or []:
      metadata = read_field(redis_event, "metadata")
      if not isinstance(metadata, dict):
        continue
      user_id = metadata.get("user_id")
      session_id = metadata.get("adk_session_id")
      if isinstance(user_id, str) and isinstance(session_id, str):
        return user_id, session_id
    return None

  def _event_role(self, event: Event) -> Any:
    """Map an ADK event to a Redis Agent Memory role."""
    content_role = event.content.role if event.content else None
    if event.author == "user" or content_role == "user":
      return "USER"
    if content_role == "system":
      return "SYSTEM"
    return "ASSISTANT"

  def _event_metadata(
      self,
      *,
      event: Event,
      app_name: str,
      user_id: str,
      session_id: str,
  ) -> dict[str, Any]:
    """Build portable metadata for an ADK event."""
    metadata: dict[str, Any] = {
        "source": "adk-redis",
        "namespace": self._get_namespace(app_name),
        "app_name": app_name,
        "user_id": user_id,
        "adk_session_id": session_id,
        "adk_event_id": event.id,
        "adk_author": event.author,
    }
    if event.actions and event.actions.state_delta:
      metadata["state_delta"] = dict(event.actions.state_delta)
    return metadata

  def _event_actor_id(self, session: Session, event: Event) -> str:
    """Return the Redis actor ID for an ADK event."""
    if event.author == "user":
      actor_id = session.user_id
    else:
      actor_id = event.author or session.app_name
    if self._config.backend == REDIS_AGENT_MEMORY_BACKEND:
      return sanitize_managed_identifier(actor_id)
    return actor_id

  def _build_agent_memory_server_strategy(self) -> Any:
    """Build the self-hosted memory extraction strategy config."""
    if _MemoryStrategyConfig is None:
      raise ImportError(
          "agent-memory-client package is required for memory strategies. "
          "Install it with: pip install adk-redis[memory]"
      )

    return _MemoryStrategyConfig(
        strategy=self._config.extraction_strategy,
        config=self._config.extraction_strategy_config,
    )

  def _event_to_agent_memory_server_message(self, event: Event) -> Any:
    """Convert an ADK event to a self-hosted memory message."""
    if _MemoryMessage is None:
      raise ImportError(
          "agent-memory-client package is required for memory messages. "
          "Install it with: pip install adk-redis[memory]"
      )

    text = extract_text_from_event(event)
    if not text:
      return None

    role = "user" if event.author == "user" else "assistant"
    return _MemoryMessage(
        role=role,
        content=text,
        created_at=timestamp_to_datetime(event.timestamp),
    )

  def _agent_memory_server_response_to_session(
      self,
      response: Any,
      app_name: str,
      user_id: str,
  ) -> Session:
    """Convert a self-hosted WorkingMemory response to an ADK Session."""
    events = []
    for message in getattr(response, "messages", None) or []:
      role_raw = getattr(message, "role", "")
      author = "user" if role_raw == "user" else app_name
      content_role = "user" if role_raw == "user" else "model"
      content = types.Content(
          role=content_role,
          parts=[types.Part(text=getattr(message, "content", ""))],
      )
      created_at = getattr(message, "created_at", None)
      timestamp = created_at.timestamp() if created_at else time.time()
      events.append(
          Event(
              author=author,
              content=content,
              timestamp=timestamp,
          )
      )

    return Session(
        id=getattr(response, "session_id"),
        app_name=app_name,
        user_id=user_id,
        events=events,
        state=getattr(response, "data", None) or {},
        last_update_time=time.time(),
    )

  async def _create_session_agent_memory_server(
      self,
      *,
      app_name: str,
      user_id: str,
      state: dict[str, Any] | None,
      session_id: str | None,
  ) -> Session:
    """Create a session in the self-hosted Agent Memory Server."""
    session_id = (
        session_id.strip()
        if session_id and session_id.strip()
        else str(uuid.uuid4())
    )
    namespace = self._get_namespace(app_name)
    client = self._get_agent_memory_server_client()

    created, working_memory = await client.get_or_create_working_memory(
        session_id=session_id,
        namespace=namespace,
        user_id=user_id,
        long_term_memory_strategy=self._build_agent_memory_server_strategy(),
    )

    if not created:
      logger.warning(
          "Session %s already exists in namespace %s, returning existing",
          session_id,
          namespace,
      )
      return self._agent_memory_server_response_to_session(
          working_memory,
          app_name,
          user_id,
      )

    if state or self._config.session_ttl_seconds:
      if state:
        working_memory.data = state
      if self._config.session_ttl_seconds:
        working_memory.ttl_seconds = self._config.session_ttl_seconds
      await client.put_working_memory(
          session_id=session_id,
          memory=working_memory,
          user_id=user_id,
      )

    logger.info("Created session %s in namespace %s", session_id, namespace)
    return Session(
        id=session_id,
        app_name=app_name,
        user_id=user_id,
        state=state or {},
        events=[],
        last_update_time=time.time(),
    )

  async def _get_session_agent_memory_server(
      self,
      *,
      app_name: str,
      user_id: str,
      session_id: str,
      config: GetSessionConfig | None,
  ) -> Session | None:
    """Retrieve a session from the self-hosted Agent Memory Server."""
    try:
      namespace = self._get_namespace(app_name)
      client = self._get_agent_memory_server_client()
      _, response = await client.get_or_create_working_memory(
          session_id=session_id,
          namespace=namespace,
          user_id=user_id,
          model_name=self._config.model_name,
          context_window_max=self._config.context_window_max,
      )
      session = self._agent_memory_server_response_to_session(
          response,
          app_name,
          user_id,
      )

      if config:
        if config.num_recent_events is not None:
          session.events = session.events[-config.num_recent_events :]
        if config.after_timestamp is not None:
          session.events = [
              event
              for event in session.events
              if event.timestamp >= config.after_timestamp
          ]

      return session

    except _MemoryNotFoundError:
      return None
    except Exception as e:
      logger.error("Failed to get session %s: %s", session_id, e)
      return None

  async def _list_sessions_agent_memory_server(
      self, *, app_name: str, user_id: str | None
  ) -> ListSessionsResponse:
    """List sessions from the self-hosted Agent Memory Server."""
    if user_id is None:
      raise ValueError("user_id is required for RedisSessionMemoryService")

    try:
      namespace = self._get_namespace(app_name)
      response = await self._get_agent_memory_server_client().list_sessions(
          namespace=namespace,
          user_id=user_id,
      )
      sessions = [
          Session(
              id=session_id,
              app_name=app_name,
              user_id=user_id,
              state={},
              events=[],
              last_update_time=time.time(),
          )
          for session_id in getattr(response, "sessions", []) or []
      ]
      return ListSessionsResponse(sessions=sessions)

    except Exception as e:
      logger.error("Failed to list sessions: %s", e)
      return ListSessionsResponse(sessions=[])

  async def _delete_session_agent_memory_server(
      self, *, app_name: str, user_id: str, session_id: str
  ) -> None:
    """Delete a session from the self-hosted Agent Memory Server."""
    try:
      await self._get_agent_memory_server_client().delete_working_memory(
          session_id=session_id,
          namespace=self._get_namespace(app_name),
          user_id=user_id,
      )
      logger.info("Deleted session %s", session_id)
    except Exception as e:
      logger.error("Failed to delete session %s: %s", session_id, e)

  async def _append_event_to_agent_memory_server(
      self, session: Session, event: Event
  ) -> None:
    """Append one ADK event to the self-hosted Agent Memory Server."""
    message = self._event_to_agent_memory_server_message(event)
    if not message:
      return

    await self._get_agent_memory_server_client().append_messages_to_working_memory(
        session_id=session.id,
        messages=[message],
        namespace=self._get_namespace(session.app_name),
        user_id=session.user_id,
    )

  def _managed_event_request(
      self, session: Session, event: Event, namespace_id: str
  ) -> dict[str, Any]:
    """Build the identical scoped request for each retry of an ADK event."""
    return {
        "session_id": self._storage_session_id(
            namespace_id=namespace_id,
            user_id=session.user_id,
            session_id=session.id,
        ),
        "idempotency_key": managed_memory_id(
            "session-event", namespace_id, session.user_id, session.id, event.id
        ),
        "namespace_id": namespace_id,
        "actor_id": self._event_actor_id(session, event),
        "role": self._event_role(event),
        "content": [{"text": extract_text_from_event(event).strip()}],
        "created_at": timestamp_to_datetime(event.timestamp),
        "metadata": self._event_metadata(
            event=event,
            app_name=session.app_name,
            user_id=session.user_id,
            session_id=session.id,
        ),
    }

  async def _append_event_to_redis(
      self, session: Session, event: Event
  ) -> bool:
    """Persist an event, returning False for a known local replay."""
    if (event.custom_metadata or {}).get("iris_session_summary"):
      return False
    if not extract_text_from_event(event).strip():
      return True
    async with self._agent_memory() as agent_memory:
      namespace_id = await self._managed_namespace_id(
          agent_memory, session.app_name, create=True
      )
      if namespace_id is None:
        raise RuntimeError("Could not resolve the session namespace")
      request = self._managed_event_request(session, event, namespace_id)
      for existing in session.events:
        if (
            existing.id == event.id
            and (existing.custom_metadata or {}).get("iris_namespace_id")
            == namespace_id
        ):
          if (
              self._managed_event_request(session, existing, namespace_id)
              != request
          ):
            raise ValueError(
                "An existing event ID cannot be reused with different content"
            )
          return False
      await agent_memory.add_session_event_async(**request)
      event.custom_metadata = {
          **(event.custom_metadata or {}),
          "iris_namespace_id": namespace_id,
      }
      return True

  def _event_text(self, event: object) -> str:
    """Extract text from a Redis Agent Memory session event."""
    content = read_field(event, "content", [])
    parts = []
    for item in content or []:
      text = read_field(item, "text", "")
      if text:
        parts.append(str(text))
    return "\n".join(parts)

  def _response_to_session(
      self,
      response: object,
      *,
      app_name: str,
      user_id: str,
      session_id: str,
  ) -> Session:
    """Convert a Redis Agent Memory session response to an ADK Session."""
    events = []
    state: dict[str, Any] = {}
    response_events = read_field(response, "events", []) or []
    summary = read_field(response, "summary")
    summary_text = read_field(summary, "text")
    if summary_text:
      updated_at = read_field(summary, "updated_at")
      events.append(
          Event(
              id=managed_memory_id(
                  "session-summary",
                  session_id,
                  read_field(summary, "summarized_up_to_event_id"),
                  summary_text,
              ),
              author=app_name,
              content=types.Content(
                  role="model",
                  parts=[
                      types.Part(
                          text=f"Summary of earlier conversation:\n{summary_text}"
                      )
                  ],
              ),
              timestamp=updated_at.timestamp() if updated_at else 0.0,
              custom_metadata={
                  "iris_session_summary": True,
                  "summarized_up_to_event_id": read_field(
                      summary, "summarized_up_to_event_id"
                  ),
              },
          )
      )

    for redis_event in response_events:
      text = self._event_text(redis_event).strip()
      if not text:
        continue

      role_raw = read_field(redis_event, "role", "")
      role = str(getattr(role_raw, "value", role_raw)).lower()
      author = "user" if role == "user" else app_name
      content_role = "user" if role == "user" else "model"
      content = types.Content(
          role=content_role,
          parts=[types.Part(text=text)],
      )
      created_at = read_field(redis_event, "created_at")
      timestamp = created_at.timestamp() if created_at else time.time()
      metadata = read_field(redis_event, "metadata", {}) or {}
      state_delta = metadata.get("state_delta")
      if isinstance(state_delta, dict):
        state.update(state_delta)

      events.append(
          Event(
              id=metadata.get("adk_event_id")
              or read_field(redis_event, "event_id"),
              author=metadata.get("adk_author") or author,
              actions=EventActions(
                  state_delta=state_delta
                  if isinstance(state_delta, dict)
                  else {}
              ),
              content=content,
              timestamp=timestamp,
              custom_metadata={
                  "iris_namespace_id": read_field(response, "namespace_id")
              },
          )
      )

    return Session(
        id=session_id,
        app_name=app_name,
        user_id=user_id,
        events=events,
        state=state,
        last_update_time=time.time(),
    )

  @override
  async def create_session(
      self,
      *,
      app_name: str,
      user_id: str,
      state: dict[str, Any] | None = None,
      session_id: str | None = None,
  ) -> Session:
    """Create a new ADK session object.

    Redis Agent Memory creates a stored session when the first event is
    appended, so this method returns the ADK session without writing a marker
    event.
    """
    if self._config.backend == OPENSOURCE_AGENT_MEMORY_BACKEND:
      return await self._create_session_agent_memory_server(
          app_name=app_name,
          user_id=user_id,
          state=state,
          session_id=session_id,
      )

    session_id = (
        session_id.strip()
        if session_id and session_id.strip()
        else str(uuid.uuid4())
    )
    return Session(
        id=session_id,
        app_name=app_name,
        user_id=user_id,
        state=state or {},
        events=[],
        last_update_time=time.time(),
    )

  @override
  async def get_session(
      self,
      *,
      app_name: str,
      user_id: str,
      session_id: str,
      config: GetSessionConfig | None = None,
  ) -> Session | None:
    """Retrieve an ADK session from Redis Agent Memory."""
    if self._config.backend == OPENSOURCE_AGENT_MEMORY_BACKEND:
      return await self._get_session_agent_memory_server(
          app_name=app_name,
          user_id=user_id,
          session_id=session_id,
          config=config,
      )

    # A missing namespace or session has no events until the first append.
    response = None
    try:
      async with self._agent_memory() as agent_memory:
        namespace_id = await self._managed_namespace_id(
            agent_memory, app_name, create=False
        )
        if namespace_id is not None:
          response = await agent_memory.get_session_memory_async(
              session_id=self._storage_session_id(
                  namespace_id=namespace_id,
                  user_id=user_id,
                  session_id=session_id,
              )
          )
    except ManagedMemoryUnavailable:
      raise
    except Exception as e:
      if not is_not_found_error(e):
        logger.error("Failed to get session %s: %s", session_id, e)
        raise

    session = self._response_to_session(
        response,
        app_name=app_name,
        user_id=user_id,
        session_id=session_id,
    )

    if config:
      if config.num_recent_events is not None:
        session.events = (
            session.events[-config.num_recent_events :]
            if config.num_recent_events > 0
            else []
        )
      if config.after_timestamp is not None:
        session.events = [
            event
            for event in session.events
            if event.timestamp >= config.after_timestamp
        ]

    return session

  @override
  async def list_sessions(
      self, *, app_name: str, user_id: str | None = None
  ) -> ListSessionsResponse:
    """List stored sessions from Redis Agent Memory."""
    if self._config.backend == OPENSOURCE_AGENT_MEMORY_BACKEND:
      return await self._list_sessions_agent_memory_server(
          app_name=app_name,
          user_id=user_id,
      )

    sessions = []
    cursor = None

    try:
      async with self._agent_memory() as agent_memory:
        # Listing never creates the namespace; one that does not exist yet
        # holds no sessions.
        namespace_id = await self._managed_namespace_id(
            agent_memory, app_name, create=False
        )
        if namespace_id is None:
          return ListSessionsResponse(sessions=[])

        while True:
          response = await agent_memory.list_sessions_async(
              limit=100,
              cursor=cursor,
              namespace_id=namespace_id,
          )
          for item in read_field(response, "items", []) or []:
            storage_session_id = str(read_field(item, "session_id"))
            try:
              stored = await agent_memory.get_session_memory_async(
                  session_id=storage_session_id
              )
            except Exception as exc:
              if is_not_found_error(exc):
                continue
              raise
            scope = self._session_scope_from_response(stored)
            if scope is None:
              continue
            stored_user_id, session_id = scope
            if storage_session_id != self._storage_session_id(
                namespace_id=namespace_id,
                user_id=stored_user_id,
                session_id=session_id,
            ):
              continue
            if user_id is not None and stored_user_id != user_id:
              continue
            sessions.append(
                Session(
                    id=session_id,
                    app_name=app_name,
                    user_id=stored_user_id,
                    state={},
                    events=[],
                    last_update_time=time.time(),
                )
            )

          cursor = read_field(response, "next_cursor")
          if not cursor:
            break

      return ListSessionsResponse(sessions=sessions)

    except ManagedMemoryUnavailable:
      raise
    except Exception as e:
      logger.error("Failed to list sessions: %s", e)
      raise

  @override
  async def delete_session(
      self, *, app_name: str, user_id: str, session_id: str
  ) -> None:
    """Delete a session from Redis Agent Memory."""
    if self._config.backend == OPENSOURCE_AGENT_MEMORY_BACKEND:
      await self._delete_session_agent_memory_server(
          app_name=app_name,
          user_id=user_id,
          session_id=session_id,
      )
      return

    try:
      async with self._agent_memory() as agent_memory:
        namespace_id = await self._managed_namespace_id(
            agent_memory, app_name, create=False
        )
        if namespace_id is None:
          return
        await agent_memory.delete_session_memory_async(
            session_id=self._storage_session_id(
                namespace_id=namespace_id,
                user_id=user_id,
                session_id=session_id,
            )
        )
      logger.info("Deleted session %s", session_id)
    except ManagedMemoryUnavailable:
      raise
    except Exception as e:
      if not is_not_found_error(e):
        logger.error("Failed to delete session %s: %s", session_id, e)
        raise

  @override
  async def append_event(self, session: Session, event: Event) -> Event:
    """Append an event to the ADK session and configured backend."""
    if self._config.backend == REDIS_AGENT_MEMORY_BACKEND:
      if event.partial:
        return event
      # Apply ADK's state rules to a copy, and publish local changes only
      # after persistence succeeds. A failed write remains safely retryable.
      candidate = session.model_copy(
          update={"events": [], "state": dict(session.state)}
      )
      appended_event = await super().append_event(
          session=candidate, event=event.model_copy(deep=True)
      )
      if not await self._append_event_to_redis(session, appended_event):
        return appended_event
      # Commit against the current session, not the pre-I/O snapshot: other
      # appends may have completed while this request was in flight.
      for existing in session.events:
        if (
            existing.id == appended_event.id
            and existing.custom_metadata == appended_event.custom_metadata
        ):
          return existing
      committed_event = await super().append_event(
          session=session, event=event.model_copy(deep=True)
      )
      committed_event.custom_metadata = appended_event.custom_metadata
      session.last_update_time = committed_event.timestamp
      return committed_event

    appended_event = await super().append_event(session=session, event=event)
    if appended_event.partial:
      return appended_event

    session.last_update_time = appended_event.timestamp
    try:
      if self._config.backend == OPENSOURCE_AGENT_MEMORY_BACKEND:
        await self._append_event_to_agent_memory_server(
            session,
            appended_event,
        )
      else:
        await self._append_event_to_redis(session, appended_event)
      logger.debug("Appended message to session %s", session.id)
    except ManagedMemoryUnavailable:
      raise
    except Exception as e:
      logger.error("Failed to append event to session %s: %s", session.id, e)

    return appended_event

  async def close(self) -> None:
    """Close the session service and cleanup resources."""
    pass
