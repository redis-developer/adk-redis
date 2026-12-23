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

"""Base class for Redis memory tools."""

from __future__ import annotations

from contextlib import asynccontextmanager
from importlib import import_module
import logging
from typing import Any, AsyncIterator
import uuid

from google.adk.tools.base_tool import BaseTool

from adk_redis.memory._backends import OPENSOURCE_AGENT_MEMORY_BACKEND
from adk_redis.memory._backends import REDIS_AGENT_MEMORY_BACKEND
from adk_redis.memory._backends import warn_if_deprecated_backend
from adk_redis.memory._iris import connect_managed_memory
from adk_redis.memory._namespaces import is_namespace_id
from adk_redis.memory._namespaces import resolve_namespace_id
from adk_redis.memory._utils import managed_memory_id
from adk_redis.memory._utils import read_field
from adk_redis.memory._utils import sanitize_managed_identifier
from adk_redis.tools.memory._config import MemoryToolConfig

logger = logging.getLogger(__name__)

try:
  _agent_memory_client_module = import_module("agent_memory_client")
  _agent_memory_models_module = import_module("agent_memory_client.models")
except ImportError:
  _MemoryAPIClient: Any = None
  _MemoryClientConfig: Any = None
  _RecencyConfig: Any = None
else:
  _MemoryAPIClient = _agent_memory_client_module.MemoryAPIClient
  _MemoryClientConfig = _agent_memory_client_module.MemoryClientConfig
  _RecencyConfig = _agent_memory_models_module.RecencyConfig


class BaseMemoryTool(BaseTool):
  """Base class for all Redis memory tools.

  This class provides common functionality for memory tools:
  - Lazy initialization of memory backend clients
  - Shared configuration management
  - Standard error handling

  Subclasses should implement their specific tool logic using
  the configured backend helpers.
  """

  def __init__(
      self,
      *,
      config: MemoryToolConfig,
      name: str,
      description: str,
  ):
    """Initialize the base memory tool.

    Args:
        config: Configuration for connecting to Agent Memory Server.
        name: The name of the tool (exposed to LLM).
        description: The description of the tool (exposed to LLM).

    Raises:
        ImportError: If the configured backend package is not installed.
    """
    super().__init__(name=name, description=description)
    self._config = config
    # Each concrete tool's __init__ sits between the caller and this one.
    warn_if_deprecated_backend(self._config.backend, stacklevel=4)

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
          "agent-memory-client package is required for memory tools with "
          "backend='opensource-agent-memory'. Install it with: "
          "pip install adk-redis[memory]"
      )

    client_config = _MemoryClientConfig(
        base_url=self._config.api_base_url,
        timeout=self._config.timeout,
        default_namespace=self._config.default_namespace,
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

  def _build_recency_config(self) -> Any:
    """Build RecencyConfig from tool configuration.

    Returns:
        A RecencyConfig object for the self-hosted backend, or None for
        Redis Agent Memory.
    """
    if self._config.backend != OPENSOURCE_AGENT_MEMORY_BACKEND:
      return None

    if _RecencyConfig is None:
      raise ImportError(
          "agent-memory-client package is required for recency search. "
          "Install it with: pip install adk-redis[memory]"
      )

    return _RecencyConfig(
        recency_boost=self._config.recency_boost,
        semantic_weight=self._config.semantic_weight,
        recency_weight=self._config.recency_weight,
        freshness_weight=self._config.freshness_weight,
        novelty_weight=self._config.novelty_weight,
        half_life_last_access_days=self._config.half_life_last_access_days,
        half_life_created_days=self._config.half_life_created_days,
    )

  def _get_namespace(self, namespace: str | None = None) -> str:
    """Get the namespace to use for operations.

    Args:
        namespace: Optional namespace override.

    Returns:
        The namespace to use (override or default).
    """
    resolved = namespace or self._config.default_namespace
    if self._config.backend == REDIS_AGENT_MEMORY_BACKEND and not (
        is_namespace_id(resolved)
    ):
      return sanitize_managed_identifier(resolved)
    return resolved

  async def _resolve_namespace_id(
      self, agent_memory: Any, requested: str | None
  ) -> str | None:
    """Resolve the Redis Agent Memory namespace ID for a tool call.

    The configured default namespace is created on first use. A different
    namespace named in the tool arguments comes from model output, so it is
    only looked up by name and never created. A namespace ID from the model
    is refused unless it is the configured default, because an ID would
    otherwise reach personal and child namespaces that no name resolves to.

    Args:
        agent_memory: An open Redis Agent Memory SDK client.
        requested: Namespace from the tool arguments, if any.

    Returns:
        The namespace ID, or None when a requested namespace does not exist.
    """
    name = self._get_namespace(requested)
    is_default = name == self._get_namespace(None)
    if not is_default and is_namespace_id(name):
      return None
    return await resolve_namespace_id(
        agent_memory,
        name=name,
        create=is_default,
    )

  def _get_user_id(
      self,
      user_id: str | None = None,
      tool_context: Any = None,
  ) -> str | None:
    """Get the user ID to use for operations.

    Resolution order:

    1. The invocation user from the ADK ``tool_context`` (its public
       ``user_id`` property), when the tool runs inside an ADK agent loop.
    2. Explicit ``user_id`` argument, for direct calls with no context.
    3. ``config.default_owner_id``.
    4. ``config.default_user_id``.

    The invocation user wins over the argument because tool arguments come
    from model output inside an agent loop, and a prompt must not be able to
    read or write another user's memories.

    Args:
        user_id: Optional user ID for direct calls outside an agent loop.
            Ignored when the tool context carries a user.
        tool_context: Optional ADK ToolContext for the current invocation.
            A supplied context must identify the invocation user.

    Returns:
        The resolved user ID, or None if no source provides one.
    """
    if tool_context is not None:
      context_user_id = getattr(tool_context, "user_id", None)
      if not isinstance(context_user_id, str) or not context_user_id:
        raise PermissionError("The ADK tool context must identify a user")
      if user_id and user_id != context_user_id:
        logger.warning(
            "Ignoring user_id argument that differs from the invocation user"
        )
      return context_user_id

    if user_id:
      return user_id

    return self._config.default_owner_id or self._config.default_user_id

  def _create_request_key(
      self,
      *,
      namespace_id: str,
      user_id: str,
      tool_context: Any,
      supplied_key: object = None,
  ) -> str:
    """Scope a create replay key to the caller and the ADK tool invocation.

    Model arguments cannot override a key when ADK supplies a tool context.
    Direct callers can supply a stable key when retrying an identical request.
    Separate direct calls without a key remain separate insert attempts.
    """
    if tool_context is not None:
      call_id = getattr(tool_context, "function_call_id", None)
      invocation_id = getattr(tool_context, "invocation_id", None)
      identity = (
          [invocation_id, call_id]
          if isinstance(call_id, str) and call_id
          else uuid.uuid4().hex
      )
    elif supplied_key is not None:
      if (
          not isinstance(supplied_key, str)
          or not 1 <= len(supplied_key) <= 128
          or any(ord(char) < 32 or ord(char) > 126 for char in supplied_key)
      ):
        raise ValueError(
            "idempotency_key must contain 1-128 printable ASCII characters"
        )
      identity = supplied_key
    else:
      identity = uuid.uuid4().hex
    return managed_memory_id(
        "tool-create", self.name, namespace_id, user_id, identity
    )

  def _require_memory_scope(
      self,
      memory: object,
      *,
      namespace: str,
      user_id: str | None,
      namespace_field: str = "namespace",
  ) -> None:
    """Require a memory record to belong to the resolved operation scope.

    Args:
        memory: Backend memory record to validate.
        namespace: Resolved namespace for the current invocation, or its
            namespace ID with the redis-agent-memory backend.
        user_id: Resolved user for the current invocation, if any.
        namespace_field: Record field holding the namespace to compare.

    Raises:
        PermissionError: If the memory is outside the resolved scope.
    """
    memory_namespace = read_field(memory, namespace_field)
    memory_user_id = read_field(memory, "owner_id")
    if memory_user_id is None:
      memory_user_id = read_field(memory, "user_id")

    if memory_namespace != namespace or (
        user_id is not None and memory_user_id != user_id
    ):
      raise PermissionError(
          "Memory is outside the resolved namespace or user scope"
      )
