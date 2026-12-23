"""Demonstrate hybrid LTM recall through the ADK service and memory tools."""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any
from urllib.parse import quote
import uuid

from dotenv import load_dotenv
import httpx

from adk_redis import RedisLongTermMemoryService
from adk_redis import RedisLongTermMemoryServiceConfig
from adk_redis.tools.memory import MemoryPromptTool
from adk_redis.tools.memory import MemoryToolConfig
from adk_redis.tools.memory import SearchMemoryTool

QUERY = "ZXQ741 refund policy"


async def request(
    client: httpx.AsyncClient, method: str, path: str, **kwargs: Any
) -> dict[str, Any]:
  """Call the current API and reject partial bulk operation failures."""
  response = await client.request(method, path, **kwargs)
  response.raise_for_status()
  result = response.json() if response.content else {}
  if result.get("errors"):
    raise RuntimeError(f"{path} reported partial failures: {result['errors']}")
  return result


async def demonstrate(
    *, api_base_url: str, api_key: str, store_id: str
) -> dict[str, Any]:
  """Seed isolated sample data, demonstrate all recall surfaces, and clean up.

  Args:
      api_base_url: Data plane origin, for example http://localhost:9000.
      api_key: Scoped store credential with read and write permissions.
      store_id: Existing store configured with an embedding model.

  Returns:
      Semantic and hybrid rankings plus assertions and prompt output.
  """
  run_id = uuid.uuid4().hex[:12]
  owner = f"hybrid-demo-{run_id}"
  base = f"{api_base_url.rstrip('/')}/iris/data/v1/agent-memory/stores/{quote(store_id, safe='')}/"
  namespaces: list[str] = []
  memory_ids: list[str] = []
  async with httpx.AsyncClient(
      base_url=base,
      headers={"Authorization": f"Bearer {api_key}"},
      timeout=60,
  ) as client:
    try:
      for name in (f"hybrid-{run_id}", f"other-{run_id}"):
        response = await request(
            client, "POST", "namespaces", json={"name": name, "scope": "SHARED"}
        )
        namespaces.append(response["namespace"]["namespaceId"])
      namespace_id, other_namespace_id = namespaces
      texts = [
          "ZXQ741 returns are accepted up to thirty days after delivery. A receipt is required.",
          "The Atlas Pro refund policy allows refunds within fourteen days of purchase.",
          "The ZXQ741 has a two year hardware warranty for manufacturing defects.",
          "ZXQ741 refund policy: this private note belongs to another user.",
          "ZXQ741 refund policy: this note belongs to a different namespace.",
      ]
      memories = []
      for i, text in enumerate(texts):
        memory_id = f"hybrid-{run_id}-{i}"
        memory_ids.append(memory_id)
        memories.append(
            {
                "memoryId": memory_id,
                "text": text,
                "ownerId": f"other-{owner}" if i == 3 else owner,
                "namespaceId": other_namespace_id if i == 4 else namespace_id,
                "memoryType": "semantic",
            }
        )
      await request(client, "POST", "memories", json={"memories": memories})

      connection = dict(
          api_base_url=api_base_url,
          api_key=api_key,
          store_id=store_id,
          default_namespace=namespace_id,
      )
      config = MemoryToolConfig(
          **connection,
          hybrid=True,
          default_owner_id=owner,
          search_top_k=10,
          timeout=60,
      )
      tool = SearchMemoryTool(config=config)
      service = RedisLongTermMemoryService(
          RedisLongTermMemoryServiceConfig(
              **connection, hybrid=True, timeout=60
          )
      )

      # Index creation and embeddings can become visible after the write returns.
      for attempt in range(10):
        result = await tool.run_async(args={"query": QUERY})
        if result["status"] != "success":
          raise RuntimeError(result["message"])
        if any(item["id"] == memory_ids[0] for item in result["memories"]):
          break
        await asyncio.sleep(1)
      else:
        raise RuntimeError(
            "Seeded refund memory was not indexed within ten attempts"
        )

      allowed_ids = set(memory_ids[:3])
      assert all(
          item["id"] in allowed_ids for item in result["memories"]
      ), "Scope leak"
      assert all(
          isinstance(item["hybrid_score"], (int, float))
          for item in result["memories"]
      )

      recalled = await service.search_memory(
          app_name="hybrid-demo", user_id=owner, query=QUERY
      )
      assert any(item.id == memory_ids[0] for item in recalled.memories)
      assert all(item.id in allowed_ids for item in recalled.memories)
      assert all(
          "hybrid_score" in item.custom_metadata for item in recalled.memories
      )

      prompt = await MemoryPromptTool(config=config).run_async(
          args={"query": QUERY}
      )
      assert prompt["status"] == "success", prompt
      assert "thirty days" in prompt["enriched_prompt"]
      assert "private note" not in prompt["enriched_prompt"]
      assert "different namespace" not in prompt["enriched_prompt"]

      semantic = await request(
          client,
          "POST",
          "memories/search",
          json={
              "query": QUERY,
              "limit": 10,
              "filter": {
                  "ownerId": {"eq": owner},
                  "namespaceId": {"eq": namespace_id},
                  "op": "ALL",
              },
          },
      )
      return {
          "query": QUERY,
          "semantic": [
              {
                  "id": item["memoryId"],
                  "text": item["text"],
                  "score": item.get("score"),
              }
              for item in semantic["items"]
          ],
          "hybrid": result["memories"],
          "service_hits": len(recalled.memories),
          "prompt": prompt["enriched_prompt"],
          "verified": [
              "hybrid scores returned",
              "ADK service recall",
              "search tool recall",
              "prompt enrichment",
              "owner isolation",
              "namespace isolation",
          ],
      }
    finally:
      cleanup_errors = []
      if memory_ids:
        try:
          await request(
              client,
              "POST",
              "memories/bulk-delete",
              json={"memoryIds": memory_ids},
          )
        except Exception as exc:
          cleanup_errors.append(str(exc))
      for namespace_id in reversed(namespaces):
        try:
          await request(
              client, "DELETE", f"namespaces/{quote(namespace_id, safe='')}"
          )
        except Exception as exc:
          cleanup_errors.append(str(exc))
      if cleanup_errors:
        raise RuntimeError(
            f"Demo cleanup failed for run {run_id}: {cleanup_errors}"
        )


async def main() -> None:
  """Run using credentials from the environment without printing them."""
  load_dotenv()
  result = await demonstrate(
      api_base_url=os.environ["REDIS_AGENT_MEMORY_API_BASE_URL"],
      api_key=os.environ["REDIS_AGENT_MEMORY_API_KEY"],
      store_id=os.environ["REDIS_AGENT_MEMORY_STORE_ID"],
  )
  result["cleanup"] = "Temporary memories and namespaces deleted"
  print(json.dumps(result, indent=2))


if __name__ == "__main__":
  asyncio.run(main())
