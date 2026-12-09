# resmon

A page showing the resource usage of the server it runs on: CPU, memory, disk,
process count, plus a history of readings if a database is available.

Section 2's subject. Where `proclist` was a *build* problem, this is a
*deployment* problem: it is a long-running service, it has a dependency, and it
has state.

```
http://77.42.88.41:8080   production   image tag 1.0.0
http://77.42.88.41:8081   staging      image tag sha-<commit>
```

## Endpoints

| | |
|---|---|
| `/` | the dashboard, auto-refreshing |
| `/api/metrics` | one JSON sample; also records it |
| `/api/history` | the last 20 readings |
| `/healthz` | what the deployment interrogates |

## Run it

```bash
pip install -r requirements.txt
python app.py                                  # no database: history disabled
DATABASE_URL=postgresql://... python app.py    # with history
```

With Docker, both containers:

```bash
export POSTGRES_PASSWORD=choose-one ENVIRONMENT=local HOST_PORT=8080
export IMAGE=ghcr.io/vcraciun/resmon IMAGE_TAG=1.0.0
docker compose up -d
```

## Two things that are not obvious

**A container does not see the host.** `psutil` reads `/proc`, and inside a
container that is the container's own namespace. To report the host, `compose.yaml`
mounts the host's `/proc` at `/host/proc` and points `psutil` at it with
`PROCFS_PATH`. Without this the dashboard shows plausible, wrong numbers, which
is worse than an error. Verified against the host: 7746 MB reported vs 7745 MB
real, 149.9 GB vs 150 GB, 160 processes vs 160.

**The same trick does not work for the hostname.** `/host/proc/sys/kernel/hostname`
still returns the container ID, because that file is resolved against the UTS
namespace of the *reading process*, not against the procfs mount it came from.
CPU and memory are per-mount; identity is per-namespace. The hostname is read
from `/host/root/etc/hostname` instead — an ordinary file, so it works.

**The database is optional on purpose.** With `DATABASE_URL` unset the service
starts, serves, and reports `database: disabled`. A service that refuses to boot
without every dependency makes deployment all-or-nothing and staging expensive.
One unit test asserts this, which is what keeps it true.

## The pipeline

```
test ──► image ──┬──► deploy-staging      (push to main)
                 └──► deploy-production   (push of a v* tag)
```

| job | what it proves |
|---|---|
| `test` | pytest, with **no** database — so the optional dependency really is optional |
| `image` | builds, pushes to GHCR, then runs the real image against a real Postgres |
| `deploy-*` | copies the stack over ssh, pulls, starts, and asserts the version |

Image tags:

| | tag | why |
|---|---|---|
| staging | `sha-abc1234` | unique per commit, so a stale deployment is visible |
| production | `1.2.3` | immutable by convention, so a redeploy is byte-identical |
| humans | `main` / `latest` | convenience only; never deployed from |

### Health is not proof of deployment

The old container is also healthy. So `deploy/check.py` asserts the *reported
version* matches the tag we asked for:

```bash
python3 deploy/check.py http://host:8080 --version 1.0.0 \
        --environment production --require-database
```

The same script runs in three places — against the freshly built image in CI,
against the host from inside during deployment, and against the public URL
afterwards — so "healthy" means one thing everywhere.

### Why the assertions are a file, not YAML

They began as `python3 -c "..."` inside a `run: |` block, and the workflow would
not parse: a block scalar ends at the first line indented no further than its
key, so Python at column 0 silently terminated the step. GitHub reported only
*"This run likely failed because of a workflow file issue"* — no job, no log, no
line number. Embedded code inside YAML inside a shell string has three levels of
quoting and no syntax check.

### A bug the pipeline caught

An early run failed the integration check with:

```
FAIL: database is 'error' - the app cannot reach Postgres
  history: 1 reading(s) stored and read back
```

Contradictory on purpose: writes worked, health said otherwise. The service
computed its database state **once, at import**. When it won the race against
Postgres, `/healthz` reported `error` for the rest of the container's life.

Fixed by evaluating it per request. Proven by starting the app *before* the
database and watching `/healthz` recover with no restart:

```
healthz before:  {"database":"error",     ...}
healthz after:   {"database":"connected", ...}
```

Two further reasons never to cache it: gunicorn runs several workers, each with
its own module state, so the answer would depend on which worker took your
request; and a database that disappears later would never be noticed.

## Costs worth stating

**Port 22 is open to the internet.** GitHub's hosted runners have no stable IP
range you can usefully allow, so agentless deployment means SSH accepts the
world. A self-hosted runner closes it — that is section 4.

**Postgres is not published.** It is reachable only on the compose network, so
there is no port to firewall and no password to brute-force from outside.
