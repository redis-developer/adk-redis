# Session Service

This guide shows how to wire `RedisSessionMemoryService` into a Google
ADK agent for durable session state backed by Redis Agent Memory session
events or self-hosted Agent Memory Server working memory.

For the concepts behind sessions and working memory, see
[Sessions + Memory Services](../../concepts/sessions.md).

## Prerequisites

- For managed memory, Python 3.11 or later, a Redis Agent Memory endpoint, a store ID and an API key. For the deprecated self-hosted backend, an Agent Memory Server endpoint.
- `adk-redis` with the memory extra: `pip install "adk-redis[memory]"`.

## Basic usage

```python
from google.adk import Agent
from google.adk.runners import Runner
from adk_redis import (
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

agent = Agent(
    model="gemini-2.0-flash",
    name="my_agent",
    instruction="You are a helpful assistant.",
)

runner = Runner(
    agent=agent,
    app_name="my_app",
    session_service=session_service,
)

# Create a session
session = await session_service.create_session(
    app_name="my_app",
    user_id="alice",
)

# Events appended to the session persist in the configured backend
```

For self-hosted Agent Memory Server, use `backend="opensource-agent-memory"` and
omit `api_key` and `store_id` unless your deployment requires them.

## Configuration options

| Option | Default | Description |
|--------|---------|-------------|
| `backend` | `redis-agent-memory` | `redis-agent-memory` or `opensource-agent-memory` |
| `api_base_url` | `http://localhost:8000` | Memory backend URL |
| `api_key` | `None` | Redis Agent Memory API key |
| `store_id` | `None` | Redis Agent Memory store ID |
| `default_namespace` | `None` | Namespace for session isolation |
| `timeout` | `30.0` | HTTP request timeout |

## Managed summaries, failures, and replay

When Iris summarizes older conversation turns, the adapter prepends a synthetic ADK
model event containing `summary.text`, followed by the retained conversation events.
Its `custom_metadata` marks it as `iris_session_summary` and includes the summary
checkpoint. This event is context only: it is not written back as a session event
or promoted again by `add_session_to_memory`. Explicit `GetSessionConfig` event
limits and timestamp filters also apply to the synthetic event; a zero event limit
returns no events. Summary text cannot reconstruct application state deltas from
older events that Iris has already removed.

Managed get, list, delete, and append operations raise backend failures. Missing
sessions retain the adapter's existing empty-session behavior, and deleting a missing
session remains a no-op. A failed append leaves the local session state and history
unchanged. Successful appends preserve the local state and history container identities.

Session writes include a stable idempotency key scoped to the namespace, user,
session, and ADK event ID. Reuse the same event object or ID, timestamp, content, and
state delta when retrying. A known local replay in the same resolved namespace does
not send another write. Reusing a known event ID with changed content raises an error.
Names are still resolved on each call, so replacing a namespace does not suppress a
write to the new resource.

The replay key satisfies Iris's input-hook contract. A store without session input
hooks may ignore it: do not assume exactly-once delivery after a lost response in
that configuration. Keep retries bounded and preserve the original request. The
adapter does not automatically retry terminal hook failures.
