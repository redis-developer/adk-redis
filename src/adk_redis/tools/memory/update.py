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

"""Memory update tool for Redis Agent Memory Server."""

from __future__ import annotations

import logging
from typing import Any

from google.genai import types

from adk_redis.memory._backends import OPENSOURCE_AGENT_MEMORY_BACKEND
from adk_redis.memory._utils import memory_attributes
from adk_redis.memory._utils import read_field
from adk_redis.tools.memory._base import BaseMemoryTool
from adk_redis.tools.memory._config import MemoryToolConfig

logger = logging.getLogger(__name__)


class UpdateMemoryTool(BaseMemoryTool):
  """Tool for updating existing long-term memories.

  This tool allows the LLM to modify the content or metadata of existing memories.
  Use this when the user asks to update or correct previously stored information.

  Example:
      ```python
      from adk_redis.tools.memory import UpdateMemoryTool, MemoryToolConfig

      config = MemoryToolConfig(
          api_base_url="http://localhost:8000",
          default_namespace="my_app",
      )
      tool = UpdateMemoryTool(config=config)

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
      name: str = "update_memory",
      description: str = (
          "Updates an existing long-term memory. "
          "Use this when the user asks to modify or correct stored information."
      ),
  ):
    """Initialize the Update Memory Tool.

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
                "memory_id": types.Schema(
                    type=types.Type.STRING,
                    description="The ID of the memory to update",
                ),
                "content": types.Schema(
                    type=types.Type.STRING,
                    description="New content for the memory",
                ),
                "topics": types.Schema(
                    type=types.Type.ARRAY,
                    description="New list of topics/tags for the memory",
                    items=types.Schema(type=types.Type.STRING),
                ),
                "attributes": types.Schema(
                    type=types.Type.STRING,
                    description="Replacement attributes as a JSON object encoded as a string; omitted fields are removed",
                ),
                "namespace": types.Schema(
                    type=types.Type.STRING,
                    description="Optional namespace override",
                ),
            },
            required=["memory_id"],
        ),
    )

  async def run_async(self, **kwargs: Any) -> dict[str, Any]:
    """Update an existing long-term memory.

    Args:
        memory_id: The ID of the memory to update.
        content: New content for the memory.
        topics: New list of topics/tags.
        attributes: Replacement JSON attributes. An empty object clears them.
            Updating attributes preserves the other stored fields and requires
            the fetched record revision for an atomic conditional replacement.
        namespace: Optional namespace override.
        user_id: Optional user ID for direct calls. The ADK tool_context
            invocation user takes precedence, then this argument, then the
            configured defaults.

    Returns:
        A dictionary with status and updated memory info.
    """
    # ADK passes parameters in kwargs['args']
    args = kwargs.get("args", kwargs)
    tool_context = kwargs.get("tool_context")

    memory_id = args.get("memory_id")
    content = args.get("content")
    topics = args.get("topics")
    namespace = self._get_namespace(args.get("namespace"))

    if not memory_id:
      return {"status": "error", "message": "memory_id is required"}

    if not content and topics is None and "attributes" not in args:
      return {
          "status": "error",
          "message": "At least one of content, topics, or attributes must be provided",
      }

    try:
      attributes = memory_attributes(args.get("attributes"))
      if "attributes" in args and attributes is None:
        raise ValueError("attributes must be a JSON object; use {} to clear it")
      user_id = self._get_user_id(
          args.get("user_id"), tool_context=tool_context
      )
      if self._config.backend == OPENSOURCE_AGENT_MEMORY_BACKEND:
        if attributes is not None:
          raise ValueError("Structured attributes require managed Agent Memory")
        updates: dict[str, Any] = {}
        if content:
          updates["text"] = content
        if topics is not None:
          updates["topics"] = topics

        client = self._get_agent_memory_server_client()
        memory = await client.get_long_term_memory(memory_id=memory_id)
        self._require_memory_scope(
            memory,
            namespace=namespace,
            user_id=user_id,
        )
        response = await client.edit_long_term_memory(
            memory_id=memory_id,
            updates=updates,
        )
        return {
            "status": "success",
            "memory_id": response.id,
            "message": f"Memory {response.id} updated successfully",
        }

      update_kwargs: dict[str, Any] = {}
      if content:
        update_kwargs["text"] = content
      if topics is not None:
        update_kwargs["topics"] = topics

      async with self._agent_memory() as agent_memory:
        namespace_id = await self._resolve_namespace_id(
            agent_memory, args.get("namespace")
        )
        if namespace_id is None:
          raise PermissionError(f"Namespace '{namespace}' does not exist")
        memory = await agent_memory.get_long_term_memory_async(
            memory_id=memory_id
        )
        self._require_memory_scope(
            memory,
            namespace=namespace_id,
            user_id=user_id,
            namespace_field="namespace_id",
        )
        # The revision makes the write fail if the memory changed scope
        # after the check above.
        revision = read_field(memory, "revision")
        if revision:
          update_kwargs["expected_revision"] = revision
        if attributes is not None:
          if not revision:
            raise ValueError(
                "A record revision is required to update attributes safely"
            )
          response = await agent_memory.upsert_long_term_memory_async(
              memory_id=memory_id,
              expected_revision=revision,
              text=content
              if content is not None
              else read_field(memory, "text"),
              owner_id=read_field(memory, "owner_id"),
              namespace_id=namespace_id,
              memory_type=read_field(memory, "memory_type"),
              session_id=read_field(memory, "session_id"),
              topics=topics
              if topics is not None
              else read_field(memory, "topics"),
              attributes=attributes,
          )
        else:
          response = await agent_memory.update_long_term_memory_async(
              memory_id=memory_id,
              **update_kwargs,
          )

      updated_id = read_field(response, "memory_id")
      return {
          "status": "success",
          "memory_id": updated_id,
          "message": f"Memory {updated_id} updated successfully",
      }

    except Exception as e:
      logger.error("Failed to update memory: %s", e)
      return {
          "status": "error",
          "message": f"Failed to update memory: {str(e)}",
      }
