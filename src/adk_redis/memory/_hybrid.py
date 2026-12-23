"""Hybrid LTM recall through the unified Iris SDK."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

from pydantic import BaseModel
from pydantic import ConfigDict
from pydantic import Field

from adk_redis.memory._utils import read_field


class HybridMemoryRecord(BaseModel):
  """A ranked LTM hit with its distinct reciprocal rank fusion score."""

  model_config = ConfigDict(populate_by_name=True)

  memory_id: str = Field(alias="memoryId")
  text: str
  owner_id: str = Field(alias="ownerId")
  namespace_id: str = Field(alias="namespaceId")
  hybrid_score: float = Field(alias="hybridScore", allow_inf_nan=False)
  attributes: dict[str, Any] | None = None
  score: float | None = None
  session_id: str | None = Field(default=None, alias="sessionId")
  memory_type: str | None = Field(default=None, alias="memoryType")
  topics: list[str] = Field(default_factory=list)
  created_at: datetime | None = Field(default=None, alias="createdAt")


def validate_hybrid_config(
    *,
    hybrid: bool,
    backend: str,
    thresholds: tuple[float | None, ...],
) -> None:
  """Reject incompatible hybrid settings before sending requests."""
  if not hybrid:
    return
  if backend != "redis-agent-memory":
    raise ValueError("hybrid requires backend='redis-agent-memory'")
  if any(value is not None for value in thresholds):
    raise ValueError(
        "hybrid cannot be combined with similarity/distance thresholds"
    )


async def search_hybrid_page(
    *,
    agent_memory: Any,
    namespace_id: str,
    owner_id: str | None,
    query: str,
    limit: int,
    filters: dict[str, Any] | None = None,
    cursor: str | None = None,
) -> dict[str, Any]:
  """Recall ranked memories using an open Iris SDK client.

  Retry indexing responses (HTTP 424) up to four attempts. Require a finite
  hybridScore so an older server cannot silently return semantic-only hits.

  Args:
      agent_memory: Open managed memory SDK client.
      namespace_id: Namespace resource ID resolved by the calling adapter.
      owner_id: Required owner for personal memory recall.
      query: Text for keyword and semantic retrieval.
      limit: Maximum number of hits, between 1 and 100.
      filters: Validated additional conjunctive filters.
      cursor: Opaque continuation token from the preceding page.

  Returns:
      Ranked records and the server continuation token.

  Raises:
      ValueError: Required input or response fields are missing or invalid.
      PermissionError: A returned record violates the requested scope.
  """
  if not owner_id or not namespace_id:
    raise ValueError("Hybrid search requires an owner and namespace_id")
  if not query.strip() or len(query.encode("utf-8")) > 4096:
    raise ValueError(
        "Hybrid query must be nonempty and at most 4096 UTF-8 bytes"
    )
  if (
      isinstance(limit, bool)
      or not isinstance(limit, int)
      or not 1 <= limit <= 100
  ):
    raise ValueError("Hybrid search limit must be an integer between 1 and 100")

  request = {
      "query": query,
      "hybrid": True,
      "limit": limit,
      "filter": {
          **(filters or {}),
          "ownerId": {"eq": owner_id},
          "namespaceId": {"eq": namespace_id},
          "op": "ALL",
      },
  }
  if cursor is not None:
    request["cursor"] = cursor
  for attempt in range(4):
    try:
      response = await agent_memory.search_long_term_memory_async(
          request=request
      )
      break
    except Exception as exc:
      if getattr(exc, "status_code", None) != 424 or attempt == 3:
        raise
      await asyncio.sleep(0.5 * 2**attempt)

  items = read_field(response, "items")
  if not isinstance(items, list):
    raise ValueError("Invalid hybrid search response: expected items")
  records = [
      HybridMemoryRecord.model_validate(
          item.model_dump(by_alias=True, exclude_none=True)
          if isinstance(item, BaseModel)
          else item
      )
      for item in items
  ]
  for record in records:
    if record.owner_id != owner_id or record.namespace_id != namespace_id:
      raise PermissionError(
          "Hybrid result is outside the requested owner or namespace"
      )
  return {"items": records, "next_cursor": read_field(response, "next_cursor")}


async def search_hybrid_memories(
    *,
    agent_memory: Any,
    namespace_id: str,
    owner_id: str | None,
    query: str,
    limit: int,
) -> list[HybridMemoryRecord]:
  """Recall the first hybrid page for existing ADK prompt consumers."""
  page = await search_hybrid_page(
      agent_memory=agent_memory,
      namespace_id=namespace_id,
      owner_id=owner_id,
      query=query,
      limit=limit,
  )
  records: list[HybridMemoryRecord] = page["items"]
  return records
