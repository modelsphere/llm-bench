# Deploying LLMBench

Two supported ways to run it:

| | For |
|---|---|
| `docker compose` at the repository root | One machine: trying it, a small team, CI. See the [README](../README.md). |
| The Helm chart, `deploy/helm/llm-bench` | A Kubernetes cluster. This page. |

To try it next to LLM AutoTune, its `deploy/quickstart.sh` installs both on one
cluster and connects them.

## Install

```bash
scripts/gen-prod-secrets.sh --out secrets.prod.yaml --service-key   # needs only openssl; prints the admin password once
helm upgrade --install llm-bench deploy/helm/llm-bench \
  -n llm-bench --create-namespace -f secrets.prod.yaml
kubectl -n llm-bench port-forward svc/llm-bench-frontend 8080:80
```

Open <http://localhost:8080> and sign in with the admin the script printed.
`--service-key` is only needed if LLM AutoTune (or another platform) will
submit here; see [Connecting LLM AutoTune](#connecting-llm-autotune).

The secrets file is optional. Every secret it would set (`secrets.*`,
`postgres.password`) is generated on install when not given and kept on
upgrade, in the release's Secret; read a generated admin password with
`kubectl -n llm-bench get secret llm-bench -o jsonpath='{.data.ADMIN_PASSWORD}' | base64 -d`.

What a release contains: the API (`backend`), the benchmark `worker`, the
`frontend` (nginx serving the SPA and proxying `/api`), Postgres, Redis, and a
`migrate` Job that runs after every install and upgrade. That Job applies the
schema, then `seed.py` creates the first admin, the `perf-suite-v1` benchmark
and — when `secrets.serviceApiKey` is set — the service account. It never
rewrites anything that already exists, so it is safe on every upgrade.

The images are `docker.io/4pdosc/llm-bench-{backend,frontend}` (amd64 and arm64),
tagged with the chart's `appVersion` unless you set `image.*.tag`. If the cluster
cannot reach Docker Hub, mirror them and set `image.*.repository` plus
`postgres.image`, `redis.image`, `initContainer.image`.

The throughput modules size their synthetic prompts with a tokenizer. The
image carries one (Qwen3-0.6B's, at `/app/tokenizers/qwen3-0.6b`), so a
benchmark downloads nothing at run time and runs on a cluster with no route to
huggingface.co. To size prompts with another, e.g. your model's own, prepare it
with `scripts/fetch_tokenizer.py --repo <org/model> --out <dir>`, put the
directory on the datasets volume, and point the worker at it through
`app.extraEnv`:

```yaml
app:
  extraEnv:
    - name: PROCESSOR_PATH
      value: /app/dataset/tokenizers/my-model
```

The module's `processor_path` overrides the deployment default. A Hugging Face
repository ID such as `org/model` also works. The first run downloads that
tokenizer through `HF_ENDPOINT` if configured.

GuideLLM captures the tokenizer reference when LLMBench expands the benchmark
definition. Keep the API and workers on the same configuration and mount the
selected tokenizer on every worker. A missing tokenizer directory stops the
run. Use versioned, immutable directories to keep the tokenizer contents stable.

Fixed concurrency, grid and auto use synthetic tokens. Clear any legacy
`dataset_path` before saving or submitting a benchmark. The standalone CLI's
`REALWORLD_*` settings do not affect platform runs.

Before upgrading the GuideLLM implementation, drain queued work. Recreate and
seal affected definitions against the new code before scheduling new runs.
Historical reports retain their original inputs and results.

## Verify the running release

Sign in as an administrator and open **Version** at `/admin/version`.
Compare the API version with the frontend version loaded by the browser.
Custom image tags can differ from the software version. An older API that
does not report its version shows a dash. Check the Git SHAs for the exact
builds and the Alembic revision for the database schema.

![Example version screen with illustrative build identifiers](assets/admin-version.png)

## Sizing

Concurrent benchmark runs = `replicaCount.worker` × `app.worker.processes` ×
`app.worker.threads`. The defaults, 4 pods × 8 processes × 1 thread, run 32 at
once. A submission that finds every slot taken waits in the queue, whoever sent
it: service accounts skip the per-user cap (`app.maxActiveSubmissionsPerUser`),
not the queue. Size the slots to the most runs your clients start together.
AutoTune, for example, starts one run per trial in flight plus its validation
runs side by side.

A worker process starts at about 65 MiB and keeps its largest run's peak:
about 1.3 GiB after a replay of 1000 requests at concurrency 64 with ~28k-token
prompts. Budget 2 GiB per process in `resources.worker.limits.memory` (16 Gi for
the default 8). Runs are I/O-bound (they wait on the endpoint under test), so
idle pods hold little and the request can stay small. More than one worker pod
needs a shared datasets volume (RWX for rolling replay across nodes).

Postgres connections: budget worker processes × 2 + backend replicas × 15, and
keep it under `postgres.maxConnections` (150).

## Storage

**Slow network volumes and the first start.** Postgres's `initdb` on juicefs,
NFS or Ceph can take well over ten minutes. The chart's startup probe gives it
30 minutes (`postgres.startupProbe.failureThreshold`, × 10 s) before the
kubelet restarts it — raise it on slower storage. A restart during initdb is
not recoverable: the entrypoint never writes the network `pg_hba.conf` entry,
every client is refused with "no pg_hba.conf entry", and the only repair is
deleting the PVC and installing again.

| Volume | Access | Why |
|---|---|---|
| Postgres data | RWO | `helm.sh/resource-policy: keep` — survives `helm uninstall` |
| Redis data | RWO | Dramatiq's queue; `maxmemory-policy noeviction` so a full Redis refuses writes rather than dropping queued jobs |
| Datasets (`datasets.enabled`) | ROX for fixed inputs, RWX for rolling replay across nodes | The collector publishes builds and workers pin them with hard links |
| Backups (`backup.enabled`) | RWO | Daily `pg_dump`, also `keep` |

**ReadWriteOnce across nodes.** A RollingUpdate of an RWO-backed workload
deadlocks when the new pod lands on another node — it cannot mount the volume
the old pod still holds. Postgres, Redis and the dataset collector therefore
roll with `Recreate`. Check this before adding any RWO-backed component.

**Network storage.** Postgres crash recovery replays WAL, and on network
storage the final checkpoint has been seen to take ~50 s; the startup probe
allows 10 minutes so liveness cannot kill it mid-recovery and loop.

**Datasets.** Check the module and task set before scheduling real measurements.
Put required data on the datasets volume mounted at `/app/dataset`.
For academic suites, run `scripts/fetch_academic_datasets.py` and copy
`dataset/opencompass/data` to the corresponding path on the volume.
Provide replay captures in JSONL format.

## Hostnames outside cluster DNS

If a private target cannot be resolved by cluster DNS, the optional Helm
value `hostAliases` adds entries to the API, worker and dataset builder Pods.
It defaults to an empty list. Keep any required mappings in the release
values when upgrading a deployment that previously used a custom template.

```yaml
hostAliases:
  - ip: "192.0.2.10"
    hostnames: ["target.example.test"]
```

## Rolling replay datasets

`datasetBuilder.enabled` adds the collector: it samples live gateway traffic
into replay datasets on a schedule (see [replay-datasets.md](replay-datasets.md)).
Enable `datasets` and configure a source. The API must read the shared feed.
Each worker needs a writable feed mount that supports creating and removing
hard links in `<profile>/pins/` to files in `<profile>/builds/`. Keep both
directories on the same mount. Fixed inputs and the listener's source files
can stay read-only. Use `ReadWriteMany` when pods run on multiple nodes.

The API selects a build before enqueueing. A worker that cannot pin it stops
before replaying any requests. Check the worker's actual mount (`EROFS`),
permissions (`EACCES`, `EPERM`) and mount boundaries (`EXDEV`). The PVC
access mode alone does not guarantee that a worker can create hard links.

```yaml
datasets:
  enabled: true
  storageClass: nfs-client
  accessMode: ReadWriteMany
datasetBuilder:
  enabled: true
  bodylog:                      # the gateway's bodylog listener files
    hostPath: /data/bodylog     # or existingClaim: <the listener's PVC>
    fileTimezone: UTC           # the listener's own `timezone` value
    nodeSelector:
      kubernetes.io/hostname: <the listener's node>
```

For a VictoriaLogs source instead, leave `bodylog` empty and put the store's
credentials under `datasetBuilder.auth` (in the secrets file).

## Connecting LLM AutoTune

LLM AutoTune benchmarks every configuration it tries through LLMBench. It
authenticates as a **service account**. It can create, preview and seal its
own definitions, read and trigger rolling dataset builds, freeze samples from
its own profiles and preflight endpoints. User management is restricted to
administrators.

1. Generate a key and give it to LLMBench: `secrets.serviceApiKey`
   (`gen-prod-secrets.sh --service-key` does this), or set
   `secrets.serviceAccount=true` to have the chart generate one and keep it in
   the release's Secret (`SERVICE_API_KEY`). Upgrade the release; the migrate
   Job creates the account.
2. Give AutoTune the same value: `llmbench.apiKey` in its chart, or, installed
   in the same namespace, `llmbench.apiKeySecret.name` naming this release's
   Secret; and `llmbench.url` pointing at LLMBench's backend service —
   `http://llm-bench-backend.llm-bench:8000` from inside the cluster.

The contract AutoTune relies on — routes, metric names, run identity — is in
[api/for-autotune.md](api/for-autotune.md). Verify the deployed API and
worker using the [measurement workflow](measurements.md).

To rotate the key: set the new value and upgrade (the old key keeps working —
keys are added, never swapped), move AutoTune to the new value, then delete the
old key from the service account on the API Keys page.

## Upgrades

Before introducing execution snapshots and measurement-only definitions,
follow the [migration and rollback notes](upgrading.md#introducing-execution-snapshots-and-measurements).
The rolling upgrade procedure below applies to compatible changes.

A `helm upgrade` rolls the worker. Workers **drain**: on SIGTERM a worker stops
taking new jobs and finishes the one it has, for up to
`app.worker.drainBudgetSeconds` (12 h), while new pods take new work. There is
no mid-run resume, so this is what keeps a deploy from killing runs.

Plan for the following conditions.

- While a long run drains, its old pod stays `Terminating`, so two worker
  generations coexist. Size for it.
- The schema is migrated before any pod is replaced (a `pre-upgrade` Job,
  `-schema`), so the new backend never answers from the old schema. The old
  pods, including draining workers, run against the new schema meanwhile: a
  migration that removes or renames something the old code still reads breaks
  them. Seeding still runs in the migrate Job after the upgrade.
- The backend and frontend keep serving for 8 seconds after they are told to
  stop, so a rolling upgrade drops no request. A changed setting (the ConfigMap
  or the Secret) restarts the pods that read it.

### Disruptive upgrades

For a destructive migration, or to avoid holding two generations through a
very long run, **cordon** first: a Redis flag that makes the API refuse new
submissions (HTTP 503) while running ones finish.

```bash
kubectl -n llm-bench exec deploy/llm-bench-redis -- redis-cli SET platform:cordon 1
```

Check all pages of **Admin → All Submissions** for queued and running jobs.
Wait until both counts are zero. Verify your backup before continuing.
Use the values and version for your target deployment.

```bash
helm upgrade llm-bench deploy/helm/llm-bench -n llm-bench -f secrets.prod.yaml --wait
```

Verify the migration and worker rollout. Keep the cordon in place if any
check fails. After verification, allow new submissions again.

```bash
kubectl -n llm-bench exec deploy/llm-bench-redis -- redis-cli DEL platform:cordon
```

The cordon blocks new submissions. Existing queue entries can still execute.
It depends on Redis availability. If Redis restarts or becomes unavailable,
check the flag again and keep external submitters paused until the rollout
is complete.

| Change | Plain upgrade, or cordon? |
|---|---|
| Frontend only; API handlers; an additive column or table | Plain |
| A new benchmark module | Plain |
| Dropping or renaming a column; a new enum value that new code writes | Cordon |
| Introducing execution snapshots, new measurement producers or an incompatible worker contract | Cordon and drain queued and running submissions |
| Anything that changes how scores are computed | Cordon — mixing old and new scoring fails silently |
| A dramatiq major version, a renamed actor, a changed Redis key prefix | Cordon |

**If `helm upgrade` fails before anything changed**, read the `-schema` Job's
log: the migration preflight refuses while a long transaction would block the
migration, and says which. **If `helm upgrade --wait` times out** after that,
look at pod readiness: the migrate Job (seeding) is a post-upgrade hook and
only runs once the release is up, so a timeout usually means a component failed
to start, not a migration.

## Data safety

Check `SHOW TimeZone;` on the PostgreSQL sessions used by LLMBench. Use UTC
for the current submission schema. The database supplies a timezone-free
creation time and workers write timezone-free UTC timestamps. A different
database time zone can make a cancellation appear earlier than submission.
Check existing timestamp conventions before changing an older installation.

- The Postgres volume and the chart's Secret carry
  `helm.sh/resource-policy: keep`: `helm uninstall` leaves them.
- **Reinstalling over them** fails with `invalid ownership metadata`, because
  the kept objects no longer carry the new release's labels. Re-adopt them:

  ```bash
  NS=llm-bench REL=llm-bench
  for obj in pvc/${REL}-postgres pvc/${REL}-backups secret/${REL}; do
    kubectl -n $NS annotate $obj meta.helm.sh/release-name=$REL meta.helm.sh/release-namespace=$NS --overwrite
    kubectl -n $NS label $obj app.kubernetes.io/managed-by=Helm --overwrite
  done
  ```

- **Postgres reads `POSTGRES_PASSWORD` only when it initializes an empty data
  directory.** If the Secret's password ever diverges from the one inside the
  volume (a regenerated secrets file over a kept volume), the backend fails
  with `InvalidPasswordError`, and dropping the database does not help: the
  role's password lives in the cluster catalog. Restore the old password, or
  start over with a new volume.
- The Secret also holds `PLATFORM_SECRET_KEY`, which encrypts every stored
  endpoint API key. Rotating it makes those unreadable. To rotate deliberately,
  delete the Secret before reinstalling.

**Restore from a dump** (backups on, or any `pg_dump -Fc`):

```bash
kubectl -n llm-bench scale deploy -l 'app.kubernetes.io/component in (backend,worker)' --replicas=0
kubectl -n llm-bench exec deploy/llm-bench-postgres -- psql -U postgres -c 'DROP DATABASE llmbench; CREATE DATABASE llmbench;'
kubectl -n llm-bench exec -i deploy/llm-bench-postgres -- pg_restore -U postgres -d llmbench --no-owner --no-acl < backup.dump
kubectl -n llm-bench scale deploy -l 'app.kubernetes.io/component in (backend,worker)' --replicas=1
```

**Restore the datasets volume.** The claim holds academic data and the frozen
replay captures benchmarks replay, and nothing in the chart fills it: a
restore writes into the claim through a pod that mounts it. Any pod that
already does will serve — `kubectl -n llm-bench exec -i deploy/llm-bench-worker
-- tar -C /app/dataset -xf - < datasets.tar` — but during a restore the
workers are usually scaled to zero, so a throwaway pod of its own is the
general way:

```bash
kubectl -n llm-bench apply -f - <<'EOF'
apiVersion: v1
kind: Pod
metadata: { name: datasets-restore }
spec:
  restartPolicy: Never
  securityContext: { runAsUser: 0 }
  containers:
    - name: tar
      image: busybox:1.36
      command: [sleep, "86400"]
      volumeMounts: [{ name: data, mountPath: /app/dataset }]
  volumes:
    - name: data
      persistentVolumeClaim: { claimName: llm-bench-datasets }
EOF
kubectl -n llm-bench wait --for=condition=Ready pod/datasets-restore --timeout=10m
tar -xOf backup.tar datasets.tar.zst | zstd -dc \
  | kubectl -n llm-bench exec -i datasets-restore -- tar -C /app/dataset -xf -
kubectl -n llm-bench exec datasets-restore -- find /app/dataset -type f | wc -l
kubectl -n llm-bench delete pod datasets-restore
```

Stream it rather than copying the archive into the pod first: these volumes
run to tens of gigabytes and the pod has no room for both. The claim is
`ReadWriteMany` where several pods read it, so this works while the rest of
the release runs; the backend and workers pick up new files without a restart.

## An install that did not finish

`helm install --wait` gives up with `context deadline exceeded` and says
nothing about what it was waiting for. The release exists but is incomplete,
and `helm uninstall` may then report `release: not found` or fail in turn.
The pods hold the answer:

```bash
kubectl -n llm-bench get pods
kubectl -n llm-bench logs <pod> -c wait-for-db   # it names the address it tried
```

A backend or hook Job stuck at `Init:0/1` is waiting for Postgres; its
`wait-for-db` container says which name and port, and whether that name
resolves, then gives up after `initContainer.waitForDbSeconds` rather than
waiting for ever. A name that does not resolve while the database pod is
running points at the cluster's DNS, not at this release — CoreDNS that has
lost its connection to the API server keeps serving the records it already
had, so a Service created after that point resolves nowhere. `kubectl -n
kube-system logs deploy/coredns` says so, and restarting it fixes it.

Once the cause is fixed, `helm upgrade --install` again: same release, no
uninstall. Uninstall, and delete the namespace, only to start the data over
too.

## Accounts

`user` submits and reads; `admin` manages benchmarks, users and card types;
`super_admin` additionally grants and revokes admin. A super admin is never
granted through the API — set it in the database:

```bash
kubectl -n llm-bench exec deploy/llm-bench-postgres -- \
  psql -U postgres -d llmbench -c "UPDATE users SET role='super_admin' WHERE email='you@example.com';"
```

Roles are re-read on every request; the web UI picks the change up on the
user's next login. A forgotten password is reset by a super admin from the
Users page (reset requests), or, with no super admin, by
`scripts/reset-password.sh`.

## Diagnosing a stuck worker

The worker image ships `py-spy`, and `app.worker.enablePtrace` (on by default)
grants the capability it needs, so a wedged run can be inspected without
restarting the pod that holds the evidence:

```bash
kubectl -n llm-bench exec deploy/llm-bench-worker -- sh -c 'for p in $(pgrep -f dramatiq); do py-spy dump --pid $p; done'
```

A worker refreshes its Redis heartbeat every 20 seconds. For attempts older
than 90 seconds, the API checks for two consecutive misses 30 seconds apart.
A crashed submission can move from `running` back to `queued`. Poll the same
submission ID. Its next attempt starts with the original frozen inputs and
empty result fields. A final `failed` status requires an explicit resubmission.

Keep `SUBMISSION_MAX_ATTEMPTS` consistent on API and worker processes. It
defaults to 3 total starts per submission. Both the API reaper and the worker
enforce this limit. Deploy both together and drain old workers so they cannot
apply the previous retry policy to new terminal results. The upgrade needs no
schema change. API and worker connections use UTC for new timestamps, leaving
the database default and existing timestamps unchanged.

A `202` response means PostgreSQL accepted the submission. If dispatch is
interrupted, allow 90 seconds plus the next 30-second sweep for recovery after
Redis becomes reachable. A retry after a Python exception reserves up to 120
seconds for broker redelivery. For a longer wait, check worker capacity,
broker connectivity and the API reaper logs before resubmitting. A live queue
marker can also indicate a legitimate worker backlog.
