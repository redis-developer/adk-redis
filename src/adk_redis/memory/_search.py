"""Scoped managed search options shared by the service and search tool."""

from __future__ import annotations

from datetime import datetime
import json
import math
from typing import Any

from google.adk.memory.base_memory_service import SearchMemoryResponse

from adk_redis.memory._hybrid import search_hybrid_page


class MemorySearchPage(SearchMemoryResponse):
  """ADK memory entries and an opaque managed API continuation token."""

  next_cursor: str | None = None


def search_filters(value: dict[str, Any] | str | None) -> dict[str, Any]:
  """Validate API-shaped filters without allowing scope overrides or typos."""
  if value is None:
    return {}
  if isinstance(value, str):
    value = json.loads(value)
  if not isinstance(value, dict):
    raise ValueError("filters must be a JSON object")
  allowed = {"topics", "memoryType", "sessionId", "createdAt", "attributes"}
  if value.keys() - allowed:
    raise ValueError(
        "filters allow only topics, memoryType, sessionId, createdAt, attributes; "
        "owner, namespace and ALL conjunction are enforced by the adapter"
    )
  for name, clauses in value.items():
    if not isinstance(clauses, dict) or not clauses:
      raise ValueError(f"{name} must contain filter clauses")
    for operator, operand in clauses.items():
      valid = False
      if name == "attributes":
        if (
            isinstance(operator, str)
            and operator
            and isinstance(operand, dict)
            and len(operand) == 1
        ):
          kind, target = next(iter(operand.items()))
          valid = (
              (kind == "string" and isinstance(target, str))
              or (kind == "boolean" and isinstance(target, bool))
              or (
                  kind == "number"
                  and type(target) in (int, float)
                  and math.isfinite(target)
              )
              or (
                  kind == "list"
                  and isinstance(target, list)
                  and bool(target)
                  and all(isinstance(item, str) for item in target)
              )
          )
      elif name == "createdAt":
        if operator in {"eq", "gt", "gte", "lt", "lte"} and isinstance(
            operand, str
        ):
          timestamp = datetime.fromisoformat(operand.replace("Z", "+00:00"))
          valid = timestamp.tzinfo is not None
      else:
        valid = (operator in {"eq", "ne"} and isinstance(operand, str)) or (
            operator in {"in", "all"}
            and isinstance(operand, list)
            and bool(operand)
            and all(isinstance(item, str) for item in operand)
        )
      if not valid:
        raise ValueError(f"Invalid {name} filter clause: {operator}")
  # Detach nested caller data and reject non-JSON values and NaN.
  result: dict[str, Any] = json.loads(json.dumps(value, allow_nan=False))
  return result


def search_request(
    *,
    query: str | None,
    limit: int,
    filters: dict[str, Any] | str | None = None,
    cursor: str | None = None,
    sort_by: str | None = None,
    sort_order: str | None = None,
    hybrid: bool = False,
    min_score: float | None = None,
) -> dict[str, Any]:
  """Validate page options before namespace lookup or other network calls."""
  if (
      isinstance(limit, bool)
      or not isinstance(limit, int)
      or not 1 <= limit <= 100
  ):
    raise ValueError("Search limit must be an integer between 1 and 100")
  if query is not None and (not isinstance(query, str) or not query.strip()):
    raise ValueError("query must be nonempty; omit it for filter-only search")
  if hybrid and (query is None or len(query.encode("utf-8")) > 4096):
    raise ValueError(
        "Hybrid query must be nonempty and at most 4096 UTF-8 bytes"
    )
  if cursor is not None and (not isinstance(cursor, str) or not cursor):
    raise ValueError("cursor must be a nonempty string")
  if sort_by is not None and sort_by not in {"createdAt", "updatedAt"}:
    raise ValueError("sort_by must be createdAt or updatedAt")
  if sort_order is not None and sort_order not in {"ASC", "DESC"}:
    raise ValueError("sort_order must be ASC or DESC")
  if sort_order is not None and sort_by is None:
    raise ValueError("sort_order requires sort_by")
  if query is not None and (sort_by is not None or sort_order is not None):
    raise ValueError("Timestamp sorting requires filter-only search")
  if min_score is not None and hybrid:
    raise ValueError(
        "hybrid cannot be combined with similarity/distance thresholds"
    )
  request: dict[str, Any] = {"limit": limit, "filter": search_filters(filters)}
  for key, value in (
      ("query", query),
      ("cursor", cursor),
      ("sortBy", sort_by),
      ("sortOrder", sort_order),
  ):
    if value is not None:
      request[key] = value
  if min_score is not None and query is not None:
    request["minScore"] = min_score
  if hybrid:
    request["hybrid"] = True
  return request


async def search_managed_page(
    *,
    agent_memory: Any,
    namespace_id: str,
    owner_id: str | None,
    request: dict[str, Any],
) -> Any:
  """Apply mandatory scope and execute one page, preserving its cursor."""
  if request.get("hybrid"):
    return await search_hybrid_page(
        agent_memory=agent_memory,
        namespace_id=namespace_id,
        owner_id=owner_id,
        query=request["query"],
        limit=request["limit"],
        filters=request["filter"],
        cursor=request.get("cursor"),
    )
  filters = {
      **request["filter"],
      "op": "ALL",
      "namespaceId": {"eq": namespace_id},
  }
  if owner_id:
    filters["ownerId"] = {"eq": owner_id}
  return await agent_memory.search_long_term_memory_async(
      request={**request, "filter": filters}
  )
