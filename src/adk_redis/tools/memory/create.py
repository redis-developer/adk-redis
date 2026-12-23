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

"""Memory creation tool for Redis Agent Memory Server."""

from __future__ import annotations

import logging
from typing import Any
import uuid

from google.genai import types

from adk_redis.memory._backends import OPENSOURCE_AGENT_MEMORY_BACKEND
from adk_redis.memory._utils import managed_memory_id
from adk_redis.memory._utils import memory_attributes
from adk_redis.memory._utils import read_field
from adk_redis.tools.memory._base import BaseMemoryTool
from adk_redis.tools.memory._config import MemoryToolConfig

logger = logging.getLogger(__name__)


class CreateMemoryTool(BaseMemoryTool):
  """Tool for creating new long-term memories.

  This tool allows the LLM to explicitly store information in long-term memory.
  Use this when the user asks to remember something specific.

  Example:
      ```python
      from adk_redis.tools.memory import CreateMemoryTool, MemoryToolConfig

      config = MemoryToolConfig(
          api_base_url="http://localhost:8000",
          default_namespace="my_app",
      )
      tool = CreateMemoryTool(config=config)

      # Use with ADK agent
      agent = Agent(
          name="my_agent",
          tools=[tool],
      )
      ```
  """

  def __init__(
      self,
      *,
      config: MemoryToolConfig | None = None,
      name: str = "create_memory",
      description: str = (
          "Creates a new long-term memory. "
          "Use this when the user asks you to remember something."
      ),
  ):
    """Initialize the Create Memory Tool.

    Args:
        config: Configuration for the tool. If None, uses defaults.
        name: The name of the tool (exposed to LLM).
        description: The description of the tool (exposed to LLM).
    """
    super().__init__(
        config=config or MemoryToolConfig(),
        name=name,
        description=description,
    )

  def _get_declaration(self) -> types.FunctionDeclaration:
    """Get the tool declaration for the LLM."""
    return types.FunctionDeclaration(
        name=self.name,
        description=self.description,
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "content": types.Schema(
                    type=types.Type.STRING,
                    description="The content of the memory to store",
                ),
                "topics": types.Schema(
                    type=types.Type.ARRAY,
                    description="Optional list of topics/tags for the memory",
                    items=types.Schema(type=types.Type.STRING),
                ),
                "memory_type": types.Schema(
                    type=types.Type.STRING,
                    description=(
                        "Registered memory type, such as 'semantic', 'episodic', "
                        "'message', or an application-defined custom type"
                    ),
                ),
                "attributes": types.Schema(
                    type=types.Type.STRING,
                    description="JSON object encoded as a string, containing fields for the registered managed memory type",
                ),
                "namespace": types.Schema(
                    type=types.Type.STRING,
                    description="Optional namespace override",
                ),
            },
            required=["content"],
        ),
    )

  async def run_async(self, **kwargs: Any) -> dict[str, Any]:
    """Create a new long-term memory.

    Args:
        content: The content of the memory to store.
        topics: Optional list of topics/tags.
        memory_type: Built-in or registered custom memory type.
        attributes: Structured fields matching the registered type.
        idempotency_key: Stable key for an identical direct-call retry. ADK
            invocations derive a key from the tool call identity instead.
        namespace: Optional namespace override.
        user_id: Optional user ID for direct calls. The ADK tool_context
            invocation user takes precedence, then this argument, then the
            configured defaults.
        id: Optional application-level ID for direct callers. In managed
            memory, the ID is scoped to the namespace and user. Creating the
            same ID again returns an error and preserves the original record.
            To edit it, pass the returned memory_id to UpdateMemoryTool.
            The self-hosted backend logs a warning and generates its own ID.

    Returns:
        A dictionary with status and memory_id.
    """
    # ADK passes parameters in kwargs['args']
    args = kwargs.get("args", kwargs)
    tool_context = kwargs.get("tool_context")

    content = args.get("content")
    topics = args.get("topics", [])
    memory_type_raw = args.get("memory_type", "semantic")
    namespace = self._get_namespace(args.get("namespace"))
    client_memory_id = args.get("id")

    if not content:
      return {"status": "error", "message": "content is required"}

    try:
      if not isinstance(memory_type_raw, str) or not memory_type_raw.strip():
        raise ValueError("memory_type must be a nonempty string")
      memory_type = memory_type_raw.strip()
      attributes = memory_attributes(args.get("attributes"))
      if self._config.backend == OPENSOURCE_AGENT_MEMORY_BACKEND:
        if attributes is not None:
          raise ValueError("Structured attributes require managed Agent Memory")
        memory_type = {
            "preference": "semantic",
            "fact": "semantic",
            "event": "episodic",
            "experience": "episodic",
            "conversation": "message",
        }.get(memory_type, memory_type)
        if memory_type not in ("semantic", "episodic", "message"):
          memory_type = "semantic"
      user_id = self._get_user_id(
          args.get("user_id"), tool_context=tool_context
      )
      if self._config.backend == OPENSOURCE_AGENT_MEMORY_BACKEND:
        if client_memory_id is not None:
          logger.warning(
              "A client-supplied memory id is not supported by the "
              "opensource-agent-memory backend: add_memory_tool generates "
              "its own memory ID. Proceeding without the client id."
          )
        session_id = f"standalone_{uuid.uuid4().hex[:8]}"
        response = await self._get_agent_memory_server_client().add_memory_tool(
            session_id=session_id,
            text=content,
            memory_type=memory_type,
            topics=topics if topics else None,
            namespace=namespace,
            user_id=user_id,
        )

        if response.get("success"):
          return {
              "status": "success",
              "memory_id": response.get("memory_id", session_id),
              "message": response.get(
                  "summary",
                  "Memory created successfully",
              ),
          }
        return {
            "status": "error",
            "message": response.get("summary", "Failed to create memory"),
        }

      if client_memory_id is not None and not str(client_memory_id).strip():
        raise ValueError("Client-supplied memory id must not be empty")
      if not user_id:
        raise ValueError(
            "user_id is required: pass it, run inside an ADK agent, or set"
            " default_user_id"
        )

      async with self._agent_memory() as agent_memory:
        namespace_id = await self._resolve_namespace_id(
            agent_memory, args.get("namespace")
        )
        if namespace_id is None:
          raise ValueError(f"Namespace '{namespace}' does not exist")
        if client_memory_id is not None:
          memory_id = managed_memory_id(
              "client", namespace_id, user_id, str(client_memory_id)
          )
        else:
          memory_id = managed_memory_id(
              "tool", namespace_id, user_id, memory_type, content
          )
        record = {
            "memoryId": memory_id,
            "text": content,
            "ownerId": user_id,
            "namespaceId": namespace_id,
            "topics": topics if topics else None,
            "memoryType": memory_type,
            "attributes": attributes,
        }
        response = await agent_memory.bulk_create_long_term_memories_async(
            memories=[record],
            idempotency_key=self._create_request_key(
                namespace_id=namespace_id,
                user_id=user_id,
                tool_context=tool_context,
                supplied_key=args.get("idempotency_key"),
            ),
        )

      errors = read_field(response, "errors")
      if errors:
        return {
            "status": "error",
            "message": f"Failed to create memory: {errors}",
        }

      created = read_field(response, "created", []) or [memory_id]
      return {
          "status": "success",
          "memory_id": created[0],
          "message": "Memory created successfully",
      }

    except Exception as e:
      logger.error("Failed to create memory: %s", e)
      return {
          "status": "error",
          "message": f"Failed to create memory: {str(e)}",
      }
