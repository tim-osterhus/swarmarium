# Using the manifest harness

A worker can support several ways of handling an order. For example,
[ManifestHarness](../swarm/manifest_harness.py) accepts orders of kind
`manifest` and lists the size and SHA-256 of each supplied input. It runs a fixed
Python function in memory. It treats names as labels, opens no input paths and
does not ask a model to interpret the request.

## Compute a manifest

Run this example from the public source tree or an environment with Swarmarium installed.

```python
import json
from swarm.manifest_harness import manifest
from swarm.protocol import OrderSpec

order = OrderSpec("manifest", "", inputs={"sample.txt": b"abc"})
result = json.loads(manifest(order))
assert result["format"] == "swarm-manifest/1"
assert result["input_digest"] == order.digest
assert result["inputs"][0]["bytes"] == 3
print(result["inputs"])
```

The output lists inputs in name order. A reviewer can recompute the same bytes
with `manifest(order)`. Matching hashes tell you which bytes were supplied.
They say nothing about whether the contents are correct.

## Run it alongside another harness

When constructing a [runner](runner.md), include a `ManifestHarness` in its
harness mapping and use the same key in the worker's local share. The hub must
also grant a suitable share. The harness checks its source digest and a known
result before accepting work. Its input limits are 1,000 entries and 32 MiB
for names and contents together. These limits apply to this harness.

The harness keeps its most recent 256 results in memory. If the process restarts
or drops an older result before the runner records it, lookup returns `UNKNOWN`.
A missing result does not prove that the calculation never ran. See the
[runner's recovery rules](runner.md) before deciding how to proceed.
