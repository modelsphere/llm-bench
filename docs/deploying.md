# Deploying LLMBench

[Campaign 双平台 Helm 安装与验收](https://github.com/modelsphere/llm-autotune/blob/poc/campaign/docs/helm-install.zh-CN.md) · Follow this guide for a paired installation on the PoC branch.

For a versioned PoC or development build, use the [preview chart](../deploy/helm/PREVIEWS.md).

Two supported ways to run it:

| | For |
|---|---|
| `docker compose` at the repository root | One machine: trying it, a small team, CI. See the [README](../README.md). |
| The Helm chart, `deploy/helm/llm-bench` | A Kubernetes cluster. This page. |

For a paired deployment, install LLMBench first. LLM AutoTune can read the
service key from the same namespace. Its `deploy/quickstart.sh` remains an
option for a local trial.

## Install

Use a cluster with a default StorageClass and access to the images. Build
from this checkout or use matching CI images. Set `REGISTRY` to the registry
and project prefix and use an immutable tag for each image. The default
0.3.0 tags predate the quick benchmark. The following example also prepares
a service account for AutoTune.

```bash
set -e
: "${REGISTRY:?}" "${BENCH_BACKEND_TAG:?}" "${BENCH_FRONTEND_TAG:?}"
helm upgrade --install llm-bench deploy/helm/llm-bench \
  -n llm-bench --create-namespace --wait --timeout 15m \
  --set-string image.backend.repository="$REGISTRY/llm-bench-backend" \
  --set-string image.backend.tag="$BENCH_BACKEND_TAG" \
  --set-string image.frontend.repository="$REGISTRY/llm-bench-frontend" \
  --set-string image.frontend.tag="$BENCH_FRONTEND_TAG" \
  --set secrets.serviceAccount=true
helm test llm-bench -n llm-bench --timeout 5m
kubectl -n llm-bench logs job/llm-bench-test
kubectl -n llm-bench port-forward svc/llm-bench-frontend 8080:80
```

Open <http://localhost:8080>. The first administrator is `admin`. Retrieve the
initial password in a private terminal with
`kubectl -n llm-bench get secret llm-bench -o jsonpath='{.data.ADMIN_PASSWORD}' | base64 -d`.
For a standalone instance set `secrets.serviceAccount=false`.
The chart generates missing passwords and signing secrets once and keeps them
across upgrades. Use `imagePullSecrets` for a private registry.

The initial `-schema-init` Job runs alongside PostgreSQL. The API, worker,
optional dataset builder and seed Job wait for Alembic to reach the image's
schema revision. Upgrades run `-schema` as a pre-upgrade hook against the
existing database. The `-migrate` post-install/post-upgrade hook runs
`seed.py --skip-migrations`. Check both Jobs when troubleshooting. A rollback
across schema versions may require restoring the matching database backup.

The seed creates the first administrator and three benchmarks,
`perf-suite-v1`, `bench-smoke-v1` and [`bench-quick-v1`](#quick-integration-test).
A matching slug keeps its existing owner and settings. AutoTune creates and locks its own
`autotune-screen-v1` after connecting. Select `bench-smoke-v1` in LLMBench,
supply a reachable OpenAI-compatible endpoint and model, then submit to
check throughput, uptime, TTFT and inter-token latency. The score baseline
is illustrative. No request is sent to a model during installation.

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

A module's `processor_path` parameter overrides both. A Hugging Face repo id
works there too; it is downloaded at first use, through `HF_ENDPOINT` if set.

## Quick integration test

Build the backend and frontend from this checkout and pass their immutable
image references to Helm. The API, worker, seed Job and test Job use the same
backend image. A Helm upgrade adds missing benchmarks. The released 0.3.0
images predate these examples.

1. Run `helm test llm-bench -n llm-bench`. It checks the frontend
   health route, validates the replay file against its metadata and checks
   the six questions against all 541 IFEval rows. With a service key it also
   reads the active template and verifies its module order and dataset links.
   A modified starter can fail these checks. Inspect the current configuration
   before deciding whether to restore it.
2. As an administrator open **Replay Datasets** and find the frozen sample
   `quick-replay-v1`. It is read-only, downloadable and linked to **Quick replay,
   sweep and quality check**. If a dataset already has that name on a mounted
   volume, it keeps the name and the sample appears as `builtin.quick-replay-v1`.
   The benchmark always replays the bundled file.
3. Select **Quick replay, sweep and quality check** (`bench-quick-v1`).
   Enter the URL reachable from a worker, the served model name and a key
   if required. Leave concurrency overrides blank. Submit once, then open the
   submission and check all three runs and their metrics.

| Stage | Work | What to verify |
| --- | --- | --- |
| Replay | 12 synthetic English and Chinese chat requests, concurrency 4, up to 64 output tokens per request, 45 s module cap | `total_requests=12`, `uptime` at least 0.95, TTFT and total time |
| GuideLLM sweep | Synthetic 256 input / 64 output tokens, concurrency 1 and 4, six requests per slot (6 and 24 target requests), 30 s cap per level | Both `c1` and `c4`, output tokens/s, TTFT and ITL. The peak level supplies the reported metrics |
| OpenCompass | Six fixed IFEval prompts, one response each, three workers, up to 256 output tokens each, 60 s cap | Six results, `ifeval` score, no failed requests. Missing scores fail this check. Truncated answers score zero |

The caps apply to the measurement stages. Queueing, tokenizer setup and
teardown add time. Use this small sample to validate the pipeline. The
throughput baseline and weights are illustrative. No judge, traffic source,
collector, extra volume or cluster internet access is needed. To try a file
import as well, mount a writable shared dataset volume
(`datasets.enabled=true`, `datasets.accessMode=ReadWriteMany`), download the
sample and import it under a new name. Compare SHA-256 and count, then use the
new path in a copy of the benchmark. Rolling collection is a separate test.

### Bundled academic data

LLMBench implements the `opencompass` module in its worker. It grades IFEval
locally. The Dockerfile fetches [Google IFEval](../NOTICE) at a pinned revision
and verifies SHA-256 when building the backend. To use a local copy of that
file during a build, place the original `ifeval_input_data.jsonl` in an
otherwise empty directory as `input_data.jsonl`. From the LLMBench root run

```bash
docker build --build-context ifeval="$IFEVAL_DIR" -f platform/backend/Dockerfile \
  -t "$REGISTRY/llm-bench-backend:$BENCH_BACKEND_TAG" .
```

Other build inputs, including the tokenizer and dependency layers, still
need their respective caches or network access. Helm installation and worker
startup do not contact Hugging Face.

To try all 541 questions, duplicate the benchmark, select only `ifeval` in
OpenCompass, clear `dataset_dir`, set `sample_cap_ifeval=0` and raise the
time and token budgets for the model. At the default location the worker
prefers `/app/dataset/opencompass/data/ifeval/input_data.jsonl` when present,
then uses `/app/bundled/ifeval/input_data.jsonl`. The quick benchmark always
selects its six prompts from `/app/bench/examples/quick`. Additional academic
suites require separate data and may require license acceptance. See
[Storage](#storage) for the volume layout.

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
needs the datasets volume mountable from several nodes (ROX/RWX).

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
| Datasets (`datasets.enabled`) | ROX/RWX | Academic data and replay captures the workers read; the rolling collector writes here |
| Backups (`backup.enabled`) | RWO | Daily `pg_dump`, also `keep` |

**ReadWriteOnce across nodes.** A RollingUpdate of an RWO-backed workload
deadlocks when the new pod lands on another node — it cannot mount the volume
the old pod still holds. Postgres, Redis and the dataset collector therefore
roll with `Recreate`. Check this before adding any RWO-backed component.

**Network storage.** Postgres crash recovery replays WAL, and on network
storage the final checkpoint has been seen to take ~50 s; the startup probe
allows 10 minutes so liveness cannot kill it mid-recovery and loop.

**Datasets.** For additional suites run `scripts/fetch_academic_datasets.py`
on a connected machine, then copy the selected folders from
`dataset/opencompass/data` to `/app/dataset/opencompass/data` on the shared
volume. Supply your own replay captures as JSONL. The bundled examples work
with `datasets.enabled=false`.

## Rolling replay datasets

`datasetBuilder.enabled` adds the collector: it samples live gateway traffic
into replay datasets on a schedule (see [replay-datasets.md](replay-datasets.md)).
It needs `datasets.enabled`, and a source:

```yaml
datasets:
  enabled: true
  storageClass: nfs-client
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
authenticates as a **service account**: a `service`-role user that can create
and lock the benchmarks it runs (and only those), read and trigger rolling
dataset builds, and preflight endpoints — never manage users or other people's
benchmarks.

The example above generates `SERVICE_API_KEY` in the `llm-bench` Secret.
Set AutoTune's `llmbench.apiKeySecret.name=llm-bench` and
`llmbench.url=http://llm-bench-backend.llm-bench:8000` in that namespace.
The existing `secrets.serviceApiKey` option also accepts a value directly,
which puts the value in Helm release history.

For an external key, create a Secret in the same namespace with a
cryptographically random key prefixed with `llmb_` and at least 32 random
characters after the prefix. Set the following on LLMBench.

```yaml
secrets:
  serviceUsername: autotune
  serviceApiKeySecret:
    name: bench-integration
    key: bench-key
```

On AutoTune set `llmbench.apiKeySecret` to the same `name` and `key`.
The external reference takes precedence over automatic generation. The seed
and test Jobs read the key directly. Do not also supply `secrets.serviceApiKey`
or service credentials via `app.extraEnv`. A key that already belongs to a
different user will fail initialization. Verify with `helm test` after each
change. When updating a Secret in place, restart the AutoTune API and worker
to refresh their environment after seeding the new key.

The contract AutoTune relies on — routes, metric names, run identity — is in
[api/for-autotune.md](api/for-autotune.md).

For uninterrupted rotation, put the new key in a second Secret. Upgrade Bench,
then change AutoTune to the new Secret and test both releases. The old key
remains valid by default. Once all consumers have switched, run one more Bench
upgrade with the full new values and
`--set-string secrets.serviceApiKeySecret.revokePreviousSecret=bench-integration-v1`.
Use the old Secret name and the same data field in both Secrets. The seed Job
checks the complete credential, account and seeded name before deleting the
old key. Verify the old credential gets 401 and the new one gets 200 from
`/api/auth/me`. Omit the one-time setting on subsequent upgrades. Keep stale
references out of rollback manifests since Bench can seed a deleted key again.
For an old key generated in the release Secret, copy **only** its
`SERVICE_API_KEY` field into a separate protected Secret before switching
to external references, or revoke that specific key via the account API.

### Optional Console integration

For a separate Console reader on a fresh database, use the following values.
With `createUser: true` the seed Job creates a missing ordinary user with a
random discarded password. An existing user must have the ordinary user role.
The default (`false`) requires an existing account. Keep the integration key
above and this credential separate. Use a raw `llmb_` key generated from 32
random bytes without whitespace. Store it in the named Secret in this namespace.

```yaml
consoleApiKey:
  createUser: true
  username: pocreader
  existingSecret: autotune-llmbench-read
  key: LLMBENCH_READ_API_KEY
```

The seed Job registers the key hash and fails for a missing required user, malformed
key or conflicting owner. The test Job checks `/auth/me`. The user keeps
their existing privileges. The proxy is responsible for restricting which
routes are accessible. Removing these values stops seeding. Revoke obsolete
keys separately and remove any stale provisioning source to prevent re-seeding.

For the Console credential, use the same two-stage process with
`consoleApiKey.existingSecret` and `consoleApiKey.revokePreviousSecret`.
Neither operation changes user roles. A one-step swap is possible during
a maintenance window when all clients are stopped.

## Pinned nodes and uninstall

On a fresh install with a hostname selector, set `preflight.minFreePods` to the
number of free slots needed for the installation. Allow room for hooks and
surge Pods. The paired example budgets 15 for the two small releases. The Helm
caller needs to list nodes and all Pods. Use a live cluster or server-side dry
run. Zero disables the check. It runs only on install and reserves no capacity.

Before uninstalling, stop producers, wait for queued and running submissions
to finish and back up the databases, Secrets and datasets. The upload PVC
can be removed on uninstall. The seed Job uses packaged data and no longer
mounts this claim. With `uninstall.drainWorkers: true`, a pre-delete Job scales
the release worker to zero and waits for terminating Pods before Helm removes
Redis and PostgreSQL. This leaves the long rollout grace period intact.
The option defaults to false and is enabled in the paired example. It adds a
dedicated ServiceAccount and namespaced Role to read the worker Deployment,
patch its scale and list Pods. Allow the drain Pod to reach the Kubernetes API.
Leave a Pod slot available. Use `helm uninstall --wait --timeout 10m` with the
default `uninstall.timeoutSeconds: 240`. If draining fails, inspect the
`<fullname>-drain` Job and any terminating Pods before retrying. The worker
may already be scaled down. Restore its previous replica count if cancelling
the uninstall. Without these grants, scale the worker to zero yourself and
wait for its Pods to disappear before running Helm uninstall.

## Upgrades

A `helm upgrade` rolls the worker. Workers **drain**: on SIGTERM a worker stops
taking new jobs and finishes the one it has, for up to
`app.worker.drainBudgetSeconds` (12 h), while new pods take new work. There is
no mid-run resume, so this is what keeps a deploy from killing runs.

Two consequences:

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
# wait until nothing is running (admin → All Submissions, or GET /submissions/admin/all)
helm upgrade llm-bench deploy/helm/llm-bench -n llm-bench -f secrets.prod.yaml
kubectl -n llm-bench exec deploy/llm-bench-redis -- redis-cli DEL platform:cordon
```

| Change | Plain upgrade, or cordon? |
|---|---|
| Frontend only; API handlers; an additive column or table | Plain |
| A new benchmark module | Plain |
| Dropping or renaming a column; a new enum value that new code writes | Cordon |
| Anything that changes how scores are computed | Cordon — mixing old and new scoring fails silently |
| A dramatiq major version, a renamed actor, a changed Redis key prefix | Cordon |

**If `helm upgrade` fails before anything changed**, read the `-schema` Job's
log: the migration preflight refuses while a long transaction would block the
migration, and says which. **If `helm upgrade --wait` times out** after that,
look at pod readiness: the migrate Job (seeding) is a post-upgrade hook and
only runs once the release is up, so a timeout usually means a component failed
to start, not a migration.

## Data safety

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

A run whose worker dies is not lost silently: workers heartbeat each running
submission to Redis, and the backend's reaper marks one FAILED once its
heartbeat stops.
