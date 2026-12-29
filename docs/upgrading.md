# Upgrading

## Between releases

Use `helm upgrade`, or set `LLMBENCH_VERSION` and run `docker compose up -d`
with Compose. The migration step applies Alembic revisions and seeds missing
accounts. Follow the release notes and plan a
[maintenance window](deploying.md#disruptive-upgrades) for incompatible changes.

## Introducing execution snapshots and measurements

For the first upgrade across this boundary, pause submissions and wait for
**both queued and running** work to finish. Back up PostgreSQL, the deployment
secrets (including `PLATFORM_SECRET_KEY`) and required dataset files. Rehearse
on an isolated restore. Deploy the API, workers and frontend together and
verify that no old worker is still consuming jobs before unpausing.
Older workers cannot execute the new measurement-only contract.

| Revision | What to expect |
|---|---|
| `005_execution_snapshot` through `008_point_context` | New storage for execution snapshots, catalogs and per-run evidence. Older results and seals retain their original provenance. |
| `009_measurement_only` | Existing definitions keep native scoring. Create a separate definition for measurement-only use. |
| `010_history_v1` | One-time conversion of eligible completed runs with original metrics and no measurement. It stores mapped evidence separately, without rerunning benchmarks, rewriting original metrics or changing scores and verdicts. |
| `011_submission_keys` | Two nullable digests and a partial unique index support retries of keyed benchmark submissions. Existing submissions keep null digests. |

Apply `011_submission_keys` before starting the new API replicas. Budget time
for the index scan while writes are paused. Keep `PLATFORM_SECRET_KEY`
consistent across replicas. Rotating this secret can make a retry return
`409` because the request fingerprint can no longer be verified. Review the
original submission before scheduling another measurement.

Budget migration time for the history backfill. It reads rows in batches
of 250 and writes a JSON document for eligible rows. Compare a historical
submission before and after the upgrade. Check original metrics, scores and
verdicts, and inspect `runs[].historical_evidence`. An unknown confirmation,
missing concurrency or unmapped key can be the correct historical result.
Derived evidence does not certify comparability with a new track.

Check the current revision with `alembic current` in the backend environment.
Use a disposable [measurement-only test](measurements.md#verify-a-deployment)
to verify the new release. If a sealed implementation or its defaults have
changed, review a new definition and seal it. Preserve the original version.

### Verify submission readiness

Run the migration hook before replacing the API and worker images.
Check `alembic current` and the matching release's head. From each API
replica, check `GET /health` and authenticated `GET /submissions/idempotency`.
A missing submission key column or unique index makes readiness fail with
HTTP 503 and `submission_schema`. New submissions also return 503. Restore
the missing migration before resuming work. A successful capability check
does not exercise the worker. Verify one keyed test submission, replay
the same request and check the original ID and a single completed run.

### OpenCompass and GPQA grading

Drain queued and running OpenCompass jobs before replacing the API and workers
together. GPQA now validates the selected CSV rows and requires a complete answer
letter. Verify the authorized dataset mount and create a new benchmark version
for every definition that includes GPQA, including the default task selection.
Older native submissions without a measurement producer also depend on the
grading code. Old seals reject new submissions and old queued snapshots cannot
run under the revised grader.

Structured OpenCompass tasks share a producer file. Clone and seal those
benchmarks too, including IFEval-only tasks, even when the metric preview is
unchanged. Native tasks without a producer that exclude GPQA retain their
existing seals. Completed reports keep their original evidence and verdicts.

### Rollback

Reverting application images leaves the database at its migrated revision.
Leave `011_submission_keys` in place during an application rollback. A schema
downgrade to `010_history_v1` preserves submissions and measurements but
discards the key mappings. Upgrading again cannot recover them. Before such
a downgrade, stop automated retries and reconcile all outstanding receipts.
Downgrading `010_history_v1` removes its derived evidence column.
Downgrading past `009_measurement_only` is blocked when **any** measurement-only
definition exists, including archived ones. Earlier downgrades can drop
snapshots and measurements. Keep submissions paused while assessing a
rollback. Restore a verified pre-upgrade backup with matching application
versions, secrets and datasets when necessary. Account for writes since that
backup before switching traffic.

## From a pre-release internal deployment

This repository starts a fresh migration history (`001_initial`). A database
created by an earlier, internal version of LLMBench is **not** on this chain
and cannot be upgraded in place. Differences you would otherwise trip over:

- The contest-forwarding columns and their migrations do not exist.
- The replay module is named `replay` (it was `replay_tencent`), in stored
  benchmark configurations as well as results.
- Identities are created by `seed.py`, not by the migration; there is no
  default admin.

To move data across, export each benchmark (`GET /benchmarks/admin/benchmarks/{id}/export`,
renaming `replay_tencent` to `replay`) and import it into the new deployment.
Submission history does not carry over.
