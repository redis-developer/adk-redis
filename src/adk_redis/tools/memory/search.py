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

"""Memory search tool for Redis Agent Memory Server."""

from __future__ import annotations

from importlib import import_module
import logging
from typing import Any

from google.genai import types

from adk_redis.memory._backends import OPENSOURCE_AGENT_MEMORY_BACKEND
from adk_redis.memory._search import search_managed_page
from adk_redis.memory._search import search_request
from adk_redis.memory._utils import read_field
from adk_redis.tools.memory._base import BaseMemoryTool
from adk_redis.tools.memory._config import MemoryToolConfig

logger = logging.getLogger(__name__)

try:
  _agent_memory_filters_module = import_module("agent_memory_client.filters")
except ImportError:
  _Namespace: Any = None
  _UserId: Any = None
else:
  _Namespace = _agent_memory_filters_module.Namespace
  _UserId = _agent_memory_filters_module.UserId


class SearchMemoryTool(BaseMemoryTool):
  """Tool for searching long-term memories.

  This tool performs semantic search against long-term memory with optional
  recency boosting. Use this when the LLM needs to recall specific information
  from past interactions.

  Example:
      ```python
      from adk_redis.tools.memory import SearchMemoryTool, MemoryToolConfig

      config = MemoryToolConfig(
          api_base_url="http://localhost:8000",
          default_namespace="my_app",
          recency_boost=True,
      )
      tool = SearchMemoryTool(config=config)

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
      name: str = "search_memory",
      description: str = (
          "Searches long-term memory for relevant information. "
          "Use this to recall facts, preferences, or past interactions."
      ),
  ):
    """Initialize the Search Memory Tool.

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
    properties = (
        {
            "filters": types.Schema(
                type=types.Type.STRING,
                description=(
                    "JSON object with topics, memoryType, sessionId, createdAt, attributes. "
                    "All clauses use AND. String fields: eq/ne/in/all; createdAt: "
                    "eq/gt/gte/lt/lte with timezone ISO timestamps; attributes: "
                    '{"field":{"string":"value"}} or boolean/number/list typed values. '
                    'Example: {"topics":{"in":["travel"]},"memoryType":{"eq":"semantic"}}. '
                    "Owner and namespace cannot be set here."
                ),
            ),
            "cursor": types.Schema(
                type=types.Type.STRING,
                description="Previous next_cursor; repeat all other search options unchanged",
            ),
            "sort_by": types.Schema(
                type=types.Type.STRING,
                enum=["createdAt", "updatedAt"],
                description="Timestamp sort, only when query is omitted",
            ),
            "sort_order": types.Schema(
                type=types.Type.STRING,
                enum=["ASC", "DESC"],
                description="Timestamp sort direction, only when query is omitted",
            ),
        }
        if self._config.backend != OPENSOURCE_AGENT_MEMORY_BACKEND
        else {}
    )
    return types.FunctionDeclaration(
        name=self.name,
        description=self.description,
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                **properties,
                "query": types.Schema(
                    type=types.Type.STRING,
                    description="Search text; omit for managed filter-only search (hybrid requires it)",
                ),
                "limit": types.Schema(
                    type=types.Type.INTEGER,
                    description="Maximum number of memories to return (default: 10)",
                ),
                "namespace": types.Schema(
                    type=types.Type.STRING,
                    description="Optional namespace override",
                ),
            },
            required=["query"]
            if self._config.hybrid
            or self._config.backend == OPENSOURCE_AGENT_MEMORY_BACKEND
            else [],
        ),
    )

  async def run_async(self, **kwargs: Any) -> dict[str, Any]:
    """Search for relevant memories.

    Args:
        query: The search query.
        limit: Maximum number of memories to return.
        namespace: Optional namespace override.
        filters: JSON object string or dictionary of conjunctive managed filters.
        cursor: Previous next_cursor; repeat the same query and filters.
        sort_by: createdAt or updatedAt, only without a query.
        sort_order: ASC or DESC, only without a query.
        user_id: Optional user ID for direct calls. The ADK tool_context
            invocation user takes precedence, then this argument, then the
            configured defaults.

    Returns:
        A dictionary with status and list of memories.
    """
    # ADK passes parameters in kwargs['args']
    args = kwargs.get("args", kwargs)
    tool_context = kwargs.get("tool_context")

    query = args.get("query")
    limit = args.get("limit", self._config.search_top_k)
    namespace = self._get_namespace(args.get("namespace"))

    try:
      user_id = self._get_user_id(
          args.get("user_id"), tool_context=tool_context
      )
      if self._config.backend == OPENSOURCE_AGENT_MEMORY_BACKEND:
        if not query:
          return {"status": "error", "message": "query is required"}
        if any(
            args.get(key) is not None
            for key in ("filters", "cursor", "sort_by", "sort_order")
        ):
          raise ValueError(
              "Richer search options require backend='redis-agent-memory'"
          )
        if _Namespace is None or _UserId is None:
          raise ImportError(
              "agent-memory-client package is required for memory search. "
              "Install it with: pip install adk-redis[memory]"
          )

        namespace_filter = _Namespace(eq=namespace)
        user_filter = _UserId(eq=user_id) if user_id else None
        response = (
            await (
                self._get_agent_memory_server_client().search_long_term_memory(
                    text=query,
                    namespace=namespace_filter,
                    user_id=user_filter,
                    distance_threshold=self._config.distance_threshold,
                    limit=limit,
                    recency=self._build_recency_config()
                    if self._config.recency_boost
                    else None,
                )
            )
        )

        memories = []
        for memory in response.memories:
          memories.append(
              {
                  "id": memory.id,
                  "content": memory.text,
                  "score": getattr(memory, "dist", 0.0),
                  "topics": memory.topics or [],
                  "memory_type": memory.memory_type,
                  "created_at": str(memory.created_at)
                  if memory.created_at
                  else None,
              }
          )

        return {
            "status": "success",
            "memories": memories,
            "count": len(memories),
        }

      request = search_request(
          query=query,
          limit=limit,
          filters=args.get("filters"),
          cursor=args.get("cursor"),
          sort_by=args.get("sort_by"),
          sort_order=args.get("sort_order"),
          hybrid=self._config.hybrid,
          min_score=self._config.distance_threshold,
      )
      async with self._agent_memory() as agent_memory:
        namespace_id = await self._resolve_namespace_id(
            agent_memory, args.get("namespace")
        )
        results: Any
        if namespace_id is None:
          # A namespace that does not exist holds no memories.
          results = {"items": []}
        else:
          results = await search_managed_page(
              agent_memory=agent_memory,
              namespace_id=namespace_id,
              owner_id=user_id,
              request=request,
          )

      memories = []
      for memory in read_field(results, "items", []) or []:
        memory_type = read_field(memory, "memory_type")
        created_at = read_field(memory, "created_at")
        memories.append(
            {
                "id": read_field(memory, "memory_id"),
                "content": read_field(memory, "text"),
                **(
                    {"attributes": read_field(memory, "attributes")}
                    if read_field(memory, "attributes") is not None
                    else {}
                ),
                **(
                    {"hybrid_score": read_field(memory, "hybrid_score")}
                    if self._config.hybrid
                    else {}
                ),
                **(
                    {"score": read_field(memory, "score")}
                    if read_field(memory, "score") is not None
                    else {}
                ),
                "topics": read_field(memory, "topics", []) or [],
                "memory_type": str(getattr(memory_type, "value", memory_type))
                if memory_type
                else None,
                "created_at": str(created_at) if created_at else None,
            }
        )

      return {
          "status": "success",
          "memories": memories,
          "count": len(memories),
          "next_cursor": read_field(results, "next_cursor"),
      }

    except Exception as e:
      logger.error("Failed to search memories: %s", e)
      return {
          "status": "error",
          "message": f"Failed to search memories: {str(e)}",
      }
