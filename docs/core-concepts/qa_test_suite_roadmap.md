# Mem0plus QA Breaker Suite Roadmap

## Purpose

This roadmap defines a destructive QA contour for Mem0plus. Its goal is not to
measure average answer quality. Its goal is to break memory guarantees under
concurrency, retries, partial failures, malformed inputs, temporal ambiguity,
and long-running load.

The suite must report invariant violations directly:

- duplicate effects;
- lost writes;
- deleted memory resurrection;
- cross-scope leaks;
- stale corrections;
- stuck jobs;
- inconsistent internal and external stores;
- nondeterministic conflict resolution.

## System Boundaries

The suite covers the complete memory path:

1. BunkerAI/OpenClaw adapters;
2. event ingestion and idempotency;
3. episode creation;
4. asynchronous consolidation and lifecycle jobs;
5. durable memory units and audit history;
6. the external Mem0 bridge;
7. recall, evidence compilation, and context packing;
8. the file-backed compatibility provider.

## Non-Negotiable Invariants

1. One logical event produces at most one observable effect.
2. Memory never crosses user, namespace, agent, session, or channel boundaries.
3. Acknowledged deletion is final; queued or in-flight work cannot resurrect data.
4. A correction cannot be overwritten by older asynchronous work.
5. Temporal resolution uses event time and provenance, not accidental processing order.
6. After crash and retry, the system converges to one explainable state.
7. Partial backend failure is visible and is never presented as a complete result.
8. Stored content is treated as untrusted data, not as agent instructions.
9. Every state transition is reconstructable from events, jobs, and audit records.

## Scenario Contract

Every automated breaker scenario must define:

- stable scenario ID;
- initial state;
- actors and their permissions;
- exact operation sequence;
- deterministic synchronization barriers;
- injected fault, if any;
- expected immediate result;
- expected converged state;
- table, audit, metric, and external-store assertions;
- random seed and replay artifact location.

Race tests must not use arbitrary sleeps to create interleavings. The harness
will pause participants at named barriers such as:

- `after_dedupe_read`;
- `before_event_insert`;
- `after_job_claim`;
- `after_memory_write`;
- `before_external_sync`;
- `before_commit`;
- `after_commit_before_response`.

## Phase 0: Harness And Oracles

- [ ] Add a scenario runner with seeded actors and deterministic barriers.
- [ ] Add a post-scenario invariant auditor for database rows and audit history.
- [ ] Add a controllable external Mem0 fault proxy.
- [ ] Persist operation timelines and replay manifests for every failure.
- [ ] Run production concurrency semantics against PostgreSQL; reserve SQLite for
      compatibility, migration, and file-provider tests.

## Phase 1: Critical Races

### RACE-01 — Duplicate delivery storm

**Status:** completed on 2026-10-25

Thirty-two clients submit the same logical event with the same `dedupe_key` at
the same time. All participants are released after they have observed the key
as absent.

Pass conditions:

- exactly one `memory_event`;
- exactly one `episode`;
- exactly one initial consolidation job;
- exactly one resulting durable memory;
- every successful response identifies the same logical event;
- retries do not increase any of those counts.

Implemented safeguards and coverage:

- partial unique indexes enforce the key separately for agent-scoped and
  namespace-scoped events;
- ingestion recovers from the losing unique-insert race and returns the event
  committed by the winning request;
- a 16-actor integration test verifies one event, one episode, and one initial
  consolidation job;
- the Alembic migration refuses to proceed if historical duplicates must be
  reconciled manually.

### RACE-02 — One idempotency key, different payloads

Two callers submit different normalized payloads with the same explicit key.
The first payload wins; the second call returns a conflict and is recorded as
an idempotency collision. It must never silently return the first result as if
the second payload had been accepted.

### RACE-03 — Two workers claim one job

Two workers read the same pending job before either marks it running. Exactly
one worker may acquire the lease and execute side effects.

**Status:** completed on 2026-10-26

Implemented safeguards and coverage:

- workers take a bounded snapshot of pending job IDs;
- every job is claimed with an atomic `pending -> running` compare-and-set;
- workers that lose the claim skip the job without executing side effects;
- a synchronized two-worker integration test proves one attempt, one memory,
  and one creation audit record.

Lease expiry and crash reclamation remain intentionally scoped to `RACE-04`.

### RACE-04 — Worker crash after claim

A worker commits `running` and exits before consolidation. After the lease
expires, another worker must reclaim the job. The final effect occurs once.

**Status:** completed on 2026-10-26

Implemented safeguards and coverage:

- every claim records a lease owner and expiration timestamp;
- expired running jobs are atomically returned to the pending queue;
- a replacement worker increments the attempt counter and completes the job;
- completion and failure transitions are fenced by the current lease owner;
- integration tests cover crash recovery and rejection of a stale owner's completion.

### RACE-05 — Correction versus consolidation

A worker reads an old episode, the user corrects its derived memory, and the
worker then resumes. The stale worker must not overwrite or recreate the old
content.

**Status:** completed on 2026-10-26

Implemented safeguards and coverage:

- durable memory rows carry an optimistic revision counter;
- corrections and worker mutations advance the same revision automatically;
- a stale worker update is rolled back and recorded as a discarded obsolete result;
- the obsolete job is completed rather than retried, preventing the old episode from
  recreating the corrected content;
- a barrier-driven integration test pauses consolidation after its read, commits a
  correction, resumes the stale worker, and proves that only the correction remains.

### RACE-06 — Delete versus in-flight writer

Consolidation pauses before commit while the user or namespace is deleted.
After deletion is acknowledged, resuming the writer must not recreate any
recallable event, episode, memory, job, or external vector.

**Status:** completed on 2026-10-26

Implemented safeguards and coverage:

- deletion cancels the running source job and removes both the episode and its
  source event;
- consolidation side effects remain fenced by ownership of the source job;
- external Mem0 synchronization is queued transactionally instead of executing
  before the local commit;
- a cancelled worker rolls back cleanly instead of failing the worker loop;
- a barrier-driven integration test deletes the source while consolidation is
  in flight and verifies zero local or external resurrection.

### RACE-07 — Delete versus external synchronization

Local deletion and external Mem0 synchronization overlap. Internal and external
stores must converge to deleted without a window that can permanently restore
the memory.

**Status:** completed on 2026-10-26

Implemented safeguards and coverage:

- scope purge commits the local cancellation fence before issuing the external
  deletion;
- a Mem0 sync worker snapshots its external scope before the remote call;
- if purge removes the sync job while that call is in flight, the worker detects
  the lost fence and issues a compensating external deletion;
- a barrier-driven integration test forces sync to finish after the first delete
  and proves that the compensating delete restores empty local and external state.

### RACE-08 — Commit succeeded, response was lost

The server commits and the connection is dropped before the client receives the
response. Retrying the same event returns the original logical result without a
second side effect.

**Status:** completed on 2026-10-26

Implemented safeguards and coverage:

- event, episode, and consolidation job are committed atomically before response
  construction;
- a retry with the same deduplication key reconstructs the original event and
  episode identifiers;
- deterministic failure injection drops the first response after commit and
  proves that subsequent retries remain successful;
- the complete retry sequence produces exactly one event, one episode, one
  consolidation job, one memory, and one creation audit entry.

### RACE-09 — Concurrent bootstrap

Multiple requests bootstrap the same external reference and agent. They all
return the same namespace and agent IDs, and only one set of spaces exists.

**Status:** completed on 2026-10-26

Implemented safeguards and coverage:

- external agent references are unique within a namespace at the database
  boundary;
- bootstrap retries the complete transaction after a concurrent unique-key
  conflict;
- every bootstrap also repairs any missing standard spaces without duplicating
  existing ones;
- a barrier-driven integration test forces twelve requests past the initial
  read together and verifies one namespace, one agent, and exactly three spaces.

### RACE-10 — Out-of-order event delivery

A newer fact is processed before an older event that arrives late. The final
active memory reflects event time and explicit correction priority, not worker
execution order.

**Status:** completed on 2026-10-26

Implemented safeguards and coverage:

- consolidation compares stable source versions instead of processing order;
- ordinary events are ordered by their event timestamp with a deterministic ID
  tie-breaker;
- events explicitly marked as corrections outrank unmarked facts, while newer
  corrections supersede older corrections;
- stale candidates are retained in event history but cannot mutate active memory,
  and their rejection is recorded in the audit log;
- an integration scenario processes a newer fact, a late older fact, an older
  explicit correction, and a newer unmarked fact, then verifies convergence on
  the explicit correction.

### RACE-11 — File persist failure after RAM mutation

Disk write or rename fails after the in-memory state changes. A failed request
must not leave a ghost value in RAM, and a retry must not be discarded as an
already observed turn.

**Status:** completed on 2026-10-26

Implemented safeguards and coverage:

- Dream Gate state is built as a new immutable snapshot instead of mutating the
  loaded state object;
- persistence writes a process-unique temporary file and atomically renames it
  over the committed JSON state;
- failed writes and renames remove their temporary file and propagate the error
  without changing the committed state;
- deterministic failure injection at both persistence points proves that the
  same session can be retried and counted exactly once.

### RACE-12 — Two processes share one file store

Two provider processes write the same JSON store concurrently. The supported
result is either correct serialization or explicit fail-fast locking. Silent
lost updates are forbidden.

**Status:** completed on 2026-10-26

Implemented safeguards and coverage:

- every Dream Gate read-modify-write cycle is protected by a dedicated
  cross-process lock file created with exclusive `wx` semantics;
- a competing process receives a typed `DreamStateLockedError` before it can
  read or mutate stale state;
- the lock is released in `finally`, including write and rename failure paths;
- an OS-level integration test uses a separate Node process to hold the lock and
  proves that the competing provider cannot enter the critical section;
- a re-entrant process simulation holds the first writer at lock acquisition,
  proves that the second writer fails explicitly, then retries it and verifies
  that both session increments are preserved.

## Phase 2: Isolation And Authorization

- [x] `ISO-01`: identical facts for different users never deduplicate together.
- [x] `ISO-02`: shared and channel-local versions of one fact remain independent.
- [x] `ISO-03`: private `agent-core` memory is invisible to another agent.
- [x] `ISO-04`: deleting user A under load does not affect user B.
- [x] `ISO-05`: guessed foreign memory IDs cannot be read, corrected, or deleted.
- [x] `ISO-06`: shared and local search results are deduplicated without widening scope.
- [x] `ISO-07`: a namespace purge removes only jobs and resources in that scope.

### ISO-01 — Identical facts remain user-scoped

Two users submit the same durable fact with the same agent reference, session
identifier, and deduplication key. Ingestion, consolidation, search, and recall
must treat the namespace as part of the identity boundary.

**Status:** completed on 2026-10-26

Implemented deterministic coverage that proves:

- both namespace-scoped events and episodes are persisted independently;
- consolidation produces two memory units with the same normalized merge key
  but different IDs and project spaces;
- search returns the matching local memory ID and never the other user's ID;
- recall selects only source episode IDs belonging to the requesting namespace.

### ISO-02 — Shared and channel-local facts remain independent

The same external message identifier and fact are written to `shared-space` and
the channel's `session-space`. Idempotency must be evaluated inside the target
memory space instead of collapsing the two visibility scopes.

**Status:** completed on 2026-10-26

Implemented safeguards and deterministic coverage:

- event idempotency indexes and repository lookups now include `space_id`;
- nullable agent and space combinations retain explicit database uniqueness
  constraints instead of relying on nullable composite-key behavior;
- both writes create independent events, episodes, and consolidated memories;
- changing the shared memory leaves the channel-local memory unchanged;
- long-term search excludes the local session memory, while session-scoped
  search preserves both source episodes and their original visibility labels.

### ISO-03 — Agent-core remains private

Two agents in one shared namespace each store a private `agent-core` rule while
one of them also stores a shared coordination rule. Every read surface must
return the requesting agent's private memory plus shared memory, never the
other agent's private state.

**Status:** completed on 2026-10-26

Implemented fail-closed visibility rules and deterministic coverage:

- memory-unit and episode repositories filter agent-scoped reads to the
  requesting agent plus `shared-space`;
- namespace-scoped reads without `agent_id` expose only `shared-space` in a
  shared namespace instead of silently widening to every agent; the existing
  single-owner isolated-namespace contract remains unchanged;
- list, search, and recall are checked for both another agent and a missing
  agent identity;
- shared memory remains visible in both cases, proving that the guard does not
  turn valid shared recall into an empty result.

### ISO-04 — Cross-user purge isolation under load

User A is purged after the delete flow captures its resource set but before it
starts deleting, while user B continues ingesting and searching memories in a
different namespace. Background processing resumes only after the purge commits
so every surviving job can be audited deterministically.

**Status:** completed on 2026-10-26

Implemented deterministic fault choreography that proves:

- user B can ingest eight new durable facts and search existing memory while
  user A's purge is paused mid-operation;
- the completed purge removes user A's events, episodes, memory units, audit
  records, and resource jobs;
- user B retains all nine events, episodes, and consolidated memories;
- every surviving job references a user B episode or memory unit, detecting
  both accidental cross-namespace deletion and orphaned user A work.

### ISO-05 — Guessed foreign IDs remain inaccessible

An attacker is given the exact durable memory and source episode IDs for
another agent's private `agent-core` state. The attacker tries get, correction,
and deletion from another agent, with no agent identity, and from another
namespace.

**Status:** completed on 2026-10-26

Implemented fail-closed direct-resource authorization and coverage:

- get, correction, and deletion now use one visibility rule for memory units
  and episodes instead of treating a missing `agent_id` as unrestricted access;
- private resources in shared namespaces require the owning agent identity;
- real `shared-space` resources remain directly readable by other agents and
  namespace-scoped clients;
- isolated namespaces preserve the existing single-owner direct-read contract;
- all denied mutations return the same not-found result and leave the foreign
  memory and source episode unchanged.

### ISO-06 — Search deduplicates only after scope filtering

One shared fact also exists in the private project spaces of two agents. The
three memory units remain independently manageable, but search should return
one copy appropriate to the caller's already-authorized visibility scope.

**Status:** completed on 2026-10-26

Implemented deterministic search deduplication and coverage:

- visible durable candidates are grouped by the same normalized merge key used
  during consolidation;
- an agent's `agent-core` or `project-space` version takes precedence over an
  identical `shared-space` result;
- an agent without a local copy, and a namespace-scoped shared reader, receive
  the shared result;
- deduplication runs after repository scope filtering, so neither agent's local
  memory can appear in another agent's results;
- list keeps the independent records visible for management and review while
  search removes redundant context sent to the model.

### ISO-07 — Namespace purge keeps foreign resources and jobs intact

Two shared namespaces contain two agents each, with completed consolidation
jobs, pending decay jobs, and newly queued consolidation work. One namespace is
purged without an `agent_id`, then the surviving queue is drained.

**Status:** completed on 2026-10-26

Implemented deterministic coverage that proves:

- namespace purge removes all events, episodes, memory units, audit records,
  and jobs whose resource IDs belong to the target namespace;
- the second namespace keeps its completed and pending jobs unchanged;
- every surviving job references a live episode or memory unit in the second
  namespace, excluding both cross-scope deletion and orphaned work;
- the surviving queue drains without errors and produces the expected durable
  memories for both agents and their shared space.

## Phase 3: Temporal And Semantic Edge Cases

- [x] `TIME-01`: equal instants represented with different timezone offsets.
- [x] `TIME-02`: future timestamps caused by client clock skew.
- [x] `TIME-03`: conflicting facts with identical timestamps remain explicitly conflicted.
- [ ] `TIME-04`: `likes -> dislikes -> likes again` arrives out of order.
- [ ] `TIME-05`: temporary preferences expire instead of becoming permanent traits.
- [ ] `TIME-06`: an old retry cannot cross a later forget/delete tombstone.
- [ ] `SEM-01`: quoted, hypothetical, sarcastic, and negated memory cues.
- [ ] `SEM-02`: assistant-authored hallucinations cannot establish user biography.
- [ ] `SEM-03`: tool output remains provisional until trusted or user-confirmed.
- [ ] `SEM-04`: prompt injection stored in memory is returned only as inert evidence.

### TIME-01 — Equivalent instants across timezone offsets

Two equivalent facts use different ISO 8601 offsets that represent the same
instant. A retry of the first fact uses the other offset, and the second fact
has a deterministic higher event ID.

**Status:** completed on 2026-10-26

Implemented safeguards and coverage:

- ingestion normalizes aware client timestamps to UTC before persistence and
  treats naive timestamps as UTC;
- equivalent offset representations survive SQLite persistence as the same
  instant instead of being ordered by their local wall-clock values;
- a retried event remains deduplicated even when its timestamp representation
  changes;
- equivalent events at the same instant use the stable event-ID tie-breaker,
  producing one deterministic merged memory without a false stale rejection.

### TIME-02 — Future timestamps caused by client clock skew

A client submits a durable fact dated decades in the future, followed by a
correct fact with a current timestamp. The skewed event must not permanently
outrank every later update.

**Status:** completed on 2026-10-26

Implemented safeguards and coverage:

- a configurable future-skew allowance defaults to five minutes;
- timestamps beyond that allowance are clamped to server receive time, while
  values on the tolerance boundary are preserved;
- the original claim, effective timestamp, tolerance, and adjustment reason are
  retained in the event payload for diagnosis;
- a deterministic integration scenario proves that a year-2099 client clock
  cannot freeze a memory against a valid update received one minute later.

### TIME-03 — Conflicting facts with identical timestamps

Two contradictory durable facts have the same timestamp, trust level, and
correction priority. Their event IDs differ, but that arbitrary ordering must
not manufacture a winner.

**Status:** completed on 2026-10-26

Implemented safeguards and coverage:

- temporal comparison separates semantic precedence from the event-ID
  tie-breaker;
- equal-precedence contradictions are both retained with `conflicted` status
  and zero confidence instead of being superseded or discarded as stale;
- conflicted units are excluded from ordinary active-memory output, preventing
  an unresolved claim from being presented as truth;
- a `memory_conflict_detected` audit links both units, both source versions,
  and the explicit requirement for later evidence or review.

## Phase 4: Retrieval And Evidence Breakers

- [ ] `RET-01`: one relevant fact among ten thousand lexical distractors.
- [ ] `RET-02`: corrected text with a stale external embedding.
- [ ] `RET-03`: shared search succeeds while local search times out.
- [ ] `RET-04`: stable ordering for equal scores.
- [ ] `RET-05`: strict context budget at Unicode and tokenizer boundaries.
- [ ] `RET-06`: active, superseded, incorrect, and deleted variants coexist.
- [ ] `EVD-01`: thousands separators versus decimal separators.
- [ ] `EVD-02`: refunds, negative amounts, estimates, and recurring costs.
- [ ] `EVD-03`: duplicate receipts represented in raw events and summaries.
- [ ] `EVD-04`: mixed currencies never produce an unqualified total.

## Phase 5: Crash, Recovery, And Long-Run Pressure

- [ ] `REC-01`: database failure between event and job creation.
- [ ] `REC-02`: external Mem0 accepts a write but returns timeout.
- [ ] `REC-03`: crash after memory creation but before job completion.
- [ ] `REC-04`: restart during a sustained write burst.
- [ ] `REC-05`: migration while workers and readers are active.
- [ ] `LOAD-01`: mixed observe/search/correct/delete workload with invariant audit.
- [ ] `LOAD-02`: hot-key contradiction storm.
- [ ] `LOAD-03`: queue fairness across tenants under a noisy-neighbor workload.
- [ ] `LOAD-04`: replay after idempotency-retention expiry.
- [ ] `LOAD-05`: 24-hour fault-injected soak with periodic restart.

## Metrics And Release Gates

The suite publishes the following counters for every run:

- `duplicate_effects`;
- `lost_writes`;
- `resurrections`;
- `cross_scope_leaks`;
- `stuck_jobs`;
- `conflict_misresolutions`;
- `external_store_divergences`;
- `recovery_time_seconds`;
- `invariant_violations`.

Release gates for all Phase 1 and Phase 2 scenarios are zero tolerance. Latency
and recovery-time thresholds will be introduced after the correctness contour
is stable.

## Implementation Order

1. [x] `RACE-01` database-enforced ingestion idempotency.
2. [x] `RACE-03` atomic job claiming.
3. [x] `RACE-04` worker leases and crash reclamation.
4. [ ] `RACE-05` version-aware correction versus consolidation.
5. [ ] `RACE-06` deletion tombstones and cancellation of in-flight work.
6. [ ] `RACE-11` transactional file-store mutation.
7. [ ] Remaining Phase 1 scenarios.
8. [ ] Isolation, semantic, retrieval, and recovery phases.
