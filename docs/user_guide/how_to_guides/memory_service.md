# Memory Service

This guide shows how to wire `RedisLongTermMemoryService` into a Google ADK
agent for persistent long-term memory backed by Redis Agent Memory or the
self-hosted Agent Memory Server.

For the concepts behind long-term memory, see
[Sessions + Memory Services](../../concepts/sessions.md).

## Prerequisites

- For managed memory, Python 3.11 or later, a Redis Agent Memory endpoint, a store ID and an API key. For the deprecated self-hosted backend, an Agent Memory Server endpoint.
- `adk-redis` with the memory extra: `pip install "adk-redis[memory]"`.

## Basic usage

```python
from google.adk import Agent
from google.adk.runners import Runner
from adk_redis import (
    RedisLongTermMemoryService,
    RedisLongTermMemoryServiceConfig,
    RedisSessionMemoryService,
    RedisSessionMemoryServiceConfig,
)

session_service = RedisSessionMemoryService(
    config=RedisSessionMemoryServiceConfig(
        backend="redis-agent-memory",
        api_base_url="http://localhost:8000",
        api_key="...",
        store_id="...",
        default_namespace="my_app",
    )
)

memory_service = RedisLongTermMemoryService(
    config=RedisLongTermMemoryServiceConfig(
        backend="redis-agent-memory",
        api_base_url="http://localhost:8000",
        api_key="...",
        store_id="...",
        default_namespace="my_app",
        recency_boost=True,
    )
)

agent = Agent(
    model="gemini-2.0-flash",
    name="my_agent",
    instruction="You are a helpful assistant with memory.",
)

runner = Runner(
    agent=agent,
    app_name="my_app",
    session_service=session_service,
    memory_service=memory_service,
)
```

For self-hosted Agent Memory Server, use `backend="opensource-agent-memory"` and
omit `api_key` and `store_id` unless your deployment requires them.

## How memories flow

1. The agent converses with the user in a session.
2. `add_session_to_memory()` stores event text as long-term `message` memory.
3. Use `add_memory()` or memory tools to write durable facts and preferences.
4. On future sessions, the runner calls `search_memory()` and injects
   relevant memories into the prompt automatically.

## Hybrid LTM recall

On a current Redis Agent Memory deployment, set `hybrid=True` and supply an
namespace name or resource ID to combine keyword and semantic recall:

```python
memory_service = RedisLongTermMemoryService(
  config=RedisLongTermMemoryServiceConfig(
    api_base_url=api_base_url,
    api_key=api_key,
    store_id=store_id,
    hybrid=True,
    default_namespace=namespace_id,
  )
)
```

Searches preserve the invocation's owner ID and the configured namespace ID.
Each returned entry includes `hybrid_score` in `custom_metadata`. Similarity and
distance thresholds cannot be combined with hybrid ranking. Hybrid errors are
raised instead of being converted into empty successful searches.

`MemoryToolConfig` exposes the same `hybrid` and `default_namespace` settings for
`SearchMemoryTool` and `MemoryPromptTool`. The search tool returns `hybrid_score`
separately from any semantic `score`.

Hybrid recall uses the same unified Iris SDK, namespace resolution, and invocation
user scoping as the other managed operations. It requires Python 3.11+ and
`redis-iris>=1.6.0,<2`. The service uses `app_name` when `default_namespace` is unset.
See the
[runnable prototype](https://github.com/redis-developer/adk-redis/tree/main/examples/agent_memory_hybrid)
for seeding current-API records, comparing rankings, checking isolation, and
cleaning up sample data.

## Filters, pages, and semantic scores

For the managed backend, `search_memory_page()` returns an exported
`adk_redis.MemorySearchPage` with `memories` and `next_cursor`. ADK's existing
`search_memory(app_name=..., user_id=..., query=...)` keeps its signature and
`SearchMemoryResponse` return type and retrieves one page as before.

```python
options = {
  "app_name": "my_app",
  "user_id": "alice",
  "filters": {
    "topics": {"in": ["travel", "preferences"]},
    "memoryType": {"eq": "semantic"},
    "createdAt": {"gte": "2026-01-01T00:00:00Z"},
  },
  "sort_by": "updatedAt",
  "sort_order": "DESC",
  "limit": 20,
}
page = await memory_service.search_memory_page(**options)
while True:
  for entry in page.memories:
    print(entry.id, entry.content)
  if page.next_cursor is None:
    break
  page = await memory_service.search_memory_page(
    **options, cursor=page.next_cursor
  )
```

Omit `query` to retrieve by filters and optionally sort by `createdAt` or
`updatedAt`. `sort_order` accepts `ASC` or `DESC` and requires `sort_by`.
Configured similarity thresholds apply only to searches with a query. For
semantic retrieval, pass `query` and omit both sort options. With `hybrid=True`,
a query is required and the same filters and pagination options apply.

Filters use the API's camelCase field names. The service accepts a dictionary
or JSON object string. `SearchMemoryTool` exposes `filters` as a JSON string
for Gemini compatibility, and direct Python calls also accept dictionaries.

| Filter field | Supported clauses |
|--------------|-------------------|
| `topics`, `memoryType`, `sessionId` | `eq`, `ne` with strings; `in`, `all` with nonempty string lists |
| `createdAt` | `eq`, `gt`, `gte`, `lt`, `lte` with timezone-qualified ISO timestamps |
| `attributes` | Registered attribute names mapped to exactly one typed clause: `string`, `number`, `boolean`, or `list` |

For example, a registered custom type can use
`{"memoryType": {"eq": "trip_preference"}, "attributes": {"diet": {"list": ["vegetarian"]}}}`.
All clauses are combined with AND alongside the adapter's owner and namespace
scope. Scope fields, top-level OR, unknown fields and unknown operators are
rejected. Attribute clauses must match the registered type's schema.

`SearchMemoryTool.run_async(args={...})` accepts `query`, `filters`, `limit`,
`cursor`, `sort_by`, and `sort_order`. Its managed success response now includes
`next_cursor` alongside `status`, `memories`, and `count`. The invocation user
still takes precedence over a direct-call user argument.

Page sizes must be integers from 1 to 100. Keep the query, filters, namespace,
owner, ranking mode, sorting and page size unchanged when passing a cursor.
An empty page can still have a continuation token; stop when `next_cursor` is
`None`. Each call retrieves one page. The adapter does not automatically scan
the store. API cursor errors propagate from the service and become tool error
responses. Hybrid cursors have the API's offset limit of 1,000.

Semantic hits now include `score` in service entry `custom_metadata` and tool
memory dictionaries, including a score of `0.0`. Higher scores mean greater
similarity, on the API's 0 to 1 scale. `hybrid_score` remains a separate reciprocal
rank fusion score. A score absent from the API is omitted, not fabricated.
Filter-only results normally have no score. The deprecated open-source backend
does not support this paged method or these new tool arguments; its existing
query-based behavior and distance score remain unchanged.

See the [Redis Agent Memory search documentation](https://redis.io/docs/latest/develop/ai/context-engine/agent-memory/long-term-memory/)
for the server's filter, sorting and cursor semantics.

## Configuration options

| Option | Default | Description |
|--------|---------|-------------|
| `hybrid` | `False` | Enable current Agent Memory hybrid LTM recall |
| `backend` | `redis-agent-memory` | `redis-agent-memory` or `opensource-agent-memory` |
| `api_base_url` | `http://localhost:8000` | Memory backend URL |
| `api_key` | `None` | Redis Agent Memory API key |
| `store_id` | `None` | Redis Agent Memory store ID |
| `default_namespace` | `None` | Namespace for memory isolation |
| `search_top_k` | `10` | Max memories per search |
| `similarity_threshold` | `None` | Min similarity for results (0.0-1.0) |
| `store_events_as_messages` | `True` | Store ADK events as `message` memories |
| `timeout` | `30.0` | HTTP request timeout |

## Managed write failures and retries

Managed service methods raise backend errors instead of converting failed writes
into normal returns or failed searches into empty results. Handle these exceptions
at your application's retry or availability boundary. A bulk write with item errors
raises `adk_redis.MemoryWriteError`; its `created_ids` and `errors` describe the
partial outcome. Successful records are not rolled back.

Service bulk writes send a stable idempotency key derived from the complete batch.
Retry the same batch after an ambiguous response. Input-hook-enabled stores require
this key. The server's replay window is bounded by its retention policy.

`CreateMemoryTool` remains insert-only. Separate direct calls without a replay key
are separate insert attempts. For an identical direct-call retry, supply
`args={..., "idempotency_key": "my-operation-1"}`. During ADK execution the tool
instead derives the key from the invocation and function-call IDs, scoped to the
user and namespace. The key is not exposed in the model's tool declaration. Reusing
a key with changed content is an error. Tools continue to return `status: "error"`
on failure.

## Registered custom types and attributes

Managed writes preserve the supplied `memory_type`, including custom type names.
The type must already be registered on the store. Unregistered types fail visibly;
they are not silently changed to `semantic`. The previous type aliases, such as
`preference`, remain available only on the deprecated open-source backend. For a
built-in managed type, supply its canonical name (`semantic`, `episodic`, or
`message`).

Pass structured fields in a memory entry's `custom_metadata["attributes"]`, or
in the `attributes` argument of `CreateMemoryTool.run_async`. Direct Python calls
accept a dictionary. The model-facing tool schema accepts a JSON-encoded string
so it also works with Gemini's restricted function schema. The attributes must
match the registered custom type. Built-in types do not accept attributes.
For example, after registering a `trip_preference` type with a `diet` string field:

```python
memory = MemoryEntry(
    content=types.Content(parts=[types.Part(text="The user prefers vegetarian meals.")]),
    custom_metadata={
        "memory_type": "trip_preference",
        "attributes": {"diet": "vegetarian"},
    },
)
await memory_service.add_memory(app_name="travel", user_id="alice", memories=[memory])
```

Service recall returns attributes in `MemoryEntry.custom_metadata`. Get and search
tools return them in `attributes`, including hybrid recall; prompt enrichment includes
them as JSON. `UpdateMemoryTool.run_async(args={"memory_id": ..., "attributes": ...})` replaces the attributes object while
preserving other stored fields. It uses the fetched revision to reject concurrent
changes. Omitted attribute fields are removed; the replacement must still satisfy
the type schema. Namespace and owner checks apply before the update.
