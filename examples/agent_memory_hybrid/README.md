# Agent Memory LTM hybrid recall

This prototype exercises the Agent Memory LTM API's `hybrid: true` option through
`RedisLongTermMemoryService`, `SearchMemoryTool`, and `MemoryPromptTool`.

It creates two temporary namespaces and five synthetic memories, compares semantic
and hybrid rankings for an exact product identifier, checks owner and namespace
isolation, then deletes its records and namespaces. It verifies that the API returns
`hybridScore`; it does not assume hybrid always ranks a particular record first.
Embedding calls can incur model usage charges.

Use an existing Agent Memory store on a deployment supporting hybrid LTM search.
The content database must support `FT.HYBRID`, and every data plane replica must
support `hybrid`. The credential needs permission to create/delete namespaces and
memories and search the store.

From the repository root, install the `memory` and `examples` extras:

```sh
pip install -e '.[memory,examples]'
```

Save the three variables below in the repository's ignored `.env` file, or export
them in your terminal. The example loads `.env` automatically.

```sh
export REDIS_AGENT_MEMORY_API_BASE_URL=http://localhost:9000
export REDIS_AGENT_MEMORY_API_KEY='your-scoped-store-key'
export REDIS_AGENT_MEMORY_STORE_ID='your-store-id'
uv run python examples/agent_memory_hybrid/main.py
```

For Redis Cloud, use the Agent Memory data plane URL shown in the service's
connection dialog, plus the store ID and scoped API key. A Redis database endpoint
and database password are different credentials and cannot call this API.

For Kubernetes, forward `svc/redis-agent-memory` port 9000 in the `redis-iris`
namespace. Create a store and scoped key through the Iris UI or control plane.

Use an existing namespace resource in your own agent:

```python
from adk_redis.tools.memory import MemoryToolConfig, SearchMemoryTool

tool = SearchMemoryTool(config=MemoryToolConfig(
  api_base_url="http://localhost:9000",
  api_key=api_key,
  store_id=store_id,
  hybrid=True,
  default_namespace=namespace_id,
  default_owner_id="alice",
))
result = await tool.run_async(args={"query": "ZXQ741 refund policy"})
```

`hybrid` defaults to false. The same settings work with
`RedisLongTermMemoryServiceConfig` for ADK's framework-managed recall.
The search tool returns `hybrid_score`; the service stores it in each
`MemoryEntry.custom_metadata`. A semantic `score`, when returned, remains separate.

Hybrid recall uses the unified Iris SDK (`redis-iris>=1.6.0,<2`, Python 3.11+).
Set `default_namespace` to a namespace resource ID or a shared root namespace
name, just as for managed writes and semantic search. ADK's invocation user takes
precedence over tool arguments and configured owner defaults.

Hybrid recall requires a resolved owner and rejects similarity/distance thresholds.
It retries HTTP 424 indexing responses with bounded backoff and reports server
failures. Returned hits must include a finite `hybridScore` and match both the
requested owner and namespace. The sample uses REST to seed and clean up its
synthetic data; all three ADK recall surfaces use the SDK.

API reference: [Agent Memory hybrid LTM search](https://redis.io/docs/latest/develop/ai/context-engine/agent-memory/long-term-memory/#combine-keyword-and-semantic-search).

## Verified Cloud run

[Sample results](sample-results.json) capture a successful Redis Cloud run on
December 23, 2026, using `redis-iris==1.6.0` and its bundled
`redis-agent-memory==1.5.0`. All three ADK recall surfaces returned the seeded product
refund memory. The other owner's memory and the other namespace's memory were
excluded, and all five memories and both temporary namespaces were deleted.

Semantic ranking returned the product refund policy, warranty, then the other
product's refund policy. Hybrid ranking returned the product refund policy,
the other refund policy, then the warranty. This demonstrates different ranking
behavior on a small synthetic dataset, not a retrieval-quality benchmark.
The artifact contains synthetic content only and no connection credentials.
