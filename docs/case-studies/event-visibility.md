# How fast does a worker see a change?

A worker submitted a command. A second client watched for the matching committed event. The clock started at HTTP dispatch and stopped when the observer identified the exact work order, event and version in sequence. It included any transport retries. No language model ran during this test.

## One three-way comparison

These are the 95th-percentile times in the last of seven distinct Windows runs with all three modes completed. All participants used local loopback. Each mode exercised the same create, claim, submit and approve sequence. Warm-up operations were excluded.

| Observer path | Steady, 24 transitions | Burst, 36 transitions |
| --- | ---: | ---: |
| SpacetimeDB native push | 7.174 ms | 11.179 ms |
| SpacetimeDB HTTP polling | 34.760 ms | 47.821 ms |
| PostgreSQL HTTP polling | 182.207 ms | 105.400 ms |

Across the seven runs, native push recorded lower median and p95 visibility times than the PostgreSQL polling path in all 14 steady and burst comparisons. The runs used different sample counts and some included transport stalls. The table shows the final run separately.

## What changed between modes?

Both polling clients checked every 25 ms through a Python HTTP gateway with a fresh connection per request. The native observer used a persistent WebSocket directly to SpacetimeDB. The two SpacetimeDB modes shared the same confirmed command path. Their difference shows how the way clients receive updates can change visibility even with the database held constant.

This comparison measures complete delivery paths. It leaves PostgreSQL with a persistent push channel untested. It also ends before any assistant wakes up, reads the event or starts work. To evaluate an orchestration workflow, track those later steps separately.
