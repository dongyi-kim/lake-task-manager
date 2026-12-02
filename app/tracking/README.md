# Tracking

Date-only activity collection for configured people and modules. Uses the same Jira provider in mock, local, and production environments.

| File | Responsibility |
|---|---|
| `manager.py` | Authorized asynchronous runs, scope orchestration, checkpoint/resume and projections |
| `source.py` | Batched REST collection, strict completeness, revision cache and shared admission |
| `analysis.py` | Pure event-time responsibility, event classification and hierarchy aggregation |
| `scope.py` | Conservative module membership, including parent inheritance |
| `diagnostics.py` | Persisted unique total/VOC counts through collection stages, using existing sources only |
| `storage.py` | Durable run checkpoints and separately expiring raw sources in SQLite |
| `progress.py` | Small live stage/count projections, stored separately from report evidence |
| `limits.py` | Payload/candidate admission before accumulating or serializing large runs |
| `summary.py` | Optional synthesis from collected evidence only, citation checks and usage |

Routes: `app/routes/tracking.py`. UI: `tracking-view.js`, `trackingModel.js`, `tracking.css`.
Design and measurement: `docs/design/tracking/plan.md`, `performance.md`.

Hierarchy roots are **WBS Task** (`kind: wbs`), followed by Epic, Task and Subtask. Modules are query conditions and node metadata, never an extra hierarchy level. New runs return WBS Task roots directly; the frontend projects legacy module-wrapped runs into the same shape without fetching evidence again. Unlinked work remains under the virtual `WBS Task 미연결` root.

Do not turn incomplete evidence into zero activity or skip failed query groups. Do not infer historical people from current assignees, or completion from current status alone. Additional field changes are observations from already-required histories, not another collection pass. Keep raw cache independent of report period and tree decomposition. Never trust stale display identity for authorization.

`coverage.funnel` records discovery, module filtering, hydration, analysis and published target counts with the collection-time VOC component name. Unknown or unrecorded counts are not zero; stage completion means processing finished, not that all source history is complete. Context ancestors are excluded from published targets. The audit dialog separates these frozen counts from current display classification, navigation matches and scoped event counts. An in-scope ticket updated within the query window remains a collected target even when its creation/completion was earlier or no displayable event is available.

## Long-range collection and progress

`GET /api/tracking/runs/{id}/status` reads bounded metadata only. List/create/resume/cancel accept
`view=status` for the same compact contract; their default full-result contract remains available.
Progress uses the current stage's actual `processed`/`total`, with unknown totals represented by null.
It is not an estimate of overall completion or WBS progress. The UI polls this state separately from
its displayed report, loads partial evidence only on request, and loads a completed report once.

Source responses are capped at 16 MiB, serialized checkpoints at 128 MiB, full report/list responses
at 16 MiB and discovered candidates at 20,000. Metadata search pages remain 100; rich search and comment
pages use 25 to reduce transient allocation. This can require more Jira requests for rich sources.
Warm-cache reads obey the same limits. Sources are rejected intact, never truncated into successful
evidence. A limit/pressure wait retains the last durable checkpoint and releases collection admission.
Accepted background jobs retain their request and automatically retry the last durable position after
pressure, transport, authentication or setup failures. Retries have no attempt limit and back off up to
30 seconds; waiting holds only metadata and yields the collector to other queued jobs. Oversized
paginated responses reduce their page size at the same offset. Intrinsically oversized records remain
pending with an explicit reason; allocation limits and evidence completeness are never bypassed.
The native provider still materializes one Jira response before the source byte check.

Cancellation signals the worker before waiting on checkpoint writes. Status/cancel have reserved
server and browser request capacity. Startup, recent history and control reads avoid loading large
saved evidence; oversized legacy reports remain stored with an explicit paused status.
Only one expensive report projection is admitted at a time. Large comment display uses an explicit
plain preview and original-ticket action; raw bodies stay intact. Detail evidence is paged 50 at a time,
with full counts and selected-event navigation preserved.

New collection requests are persisted as queued runs and share one collector thread. Waiting jobs
hold metadata rather than raw checkpoint graphs, can be cancelled before collection starts, and do
not inherit the creator HTTP connection's lifetime. Expensive report reads wait for their slot rather
than refusing overlapping readers. Local pressure before collection waits for recovery; pressure
during a large collection still preserves the last durable checkpoint. Accepted runs also restart
automatically after an app restart, with owner/scope reauthorization before collection. Status polling
and completed-result delivery recover automatically after connection failures. The UI allows further
collection requests while another run is active. Explicit synchronous `background=False` diagnostic
calls keep their existing single-attempt contract; HTTP requests always use background collection.
