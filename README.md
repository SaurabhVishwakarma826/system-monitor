# Health Monitor

A dead-man switch for the Calicut edge server.

Every 60 seconds the Calicut box sends a small message to the cloud.
**The message arriving is the health signal.** When it stops arriving,
someone gets an email.

If the power is out, the internet is down, or the machine is on fire, the
result is the same — silence. Silence is what triggers the alarm.

Nothing existing is modified. The Flask API and the ML pods are never
touched. Everything here is new and additive.

---

## The three programs

| Program | Runs where | Its whole job |
|---|---|---|
| **hb-agent** | Calicut server, as a systemd service | Every 60s: read CPU, RAM, VRAM, disk, uptime. Send it. If sending fails, try again next minute. |
| **hb-ingest** | Cloud cluster, always running | Receive the message, check the token, check the shape, save it using the database's own clock. |
| **hb-watchdog** | Cloud cluster, wakes every minute | Look at every site. Gone quiet? Number too high? Email if the answer changed. |

The agent never holds a database password. It knows one URL and one token.

---

## Folder structure

```
health_monitor/
├── agent/                  the program that runs ON the Calicut machine
│   ├── hb_agent.py           collects metrics, sends them, nothing else
│   ├── requirements.txt      one dependency: requests
│   └── Dockerfile            for local testing only, NOT for the real deploy
│
├── ingest/                 the cloud program that RECEIVES messages
│   ├── app.py                the web service. One route: POST /v1/heartbeat
│   ├── models.py             the shape a valid message must have
│   ├── db.py                 writes to Postgres
│   └── Dockerfile            builds the image for the cluster
│
├── watchdog/               the program that NOTICES silence and emails
│   ├── watchdog.py           main pass: read all sites, decide, alert
│   ├── state.py              the decision rules (OK/DEGRADED/DOWN, timing)
│   ├── notifier.py           how alerts are delivered (SMTP today)
│   ├── messages.py           the actual words in each email
│   ├── db.py                 reads and updates alert state
│   ├── test_state.py         47 tests for the timing rules
│   └── Dockerfile            builds the image for the cluster
│
├── db/migrations/          the two new database tables
│   ├── 001_...up.sql         creates them
│   └── 001_...down.sql       removes them again
│
├── deploy/
│   ├── cloud/                for the cloud MicroK8s cluster
│   │   ├── configmap.yaml      all non-secret settings
│   │   └── secrets.example.env template for the 3 secrets (placeholders)
│   └── edge/                 [not written yet] systemd unit, env template
│
└── local/                  run the whole thing on your own machine
    ├── docker-compose.yml    brings up 5 services so you can test safely
    ├── .env.example          documents every knob
    └── run-agent-host.sh     run the agent natively, for real GPU numbers
```

Not written yet: `local/inject-failures.sh`, the cloud Deployment /
Service / CronJob / PVC manifests, the edge files, and `DEPLOYMENT.md`.

---

## How it connects

```
   CALICUT                    |            CLOUD
                              |
  ┌───────────┐   POST every  |   ┌───────────┐   UPSERT   ┌────────────┐
  │ hb-agent  │──── 60s ──────┼──▶│ hb-ingest │───────────▶│ PostgreSQL │
  │ (systemd) │  bearer token |   │ (Deploy)  │  NOW()     │ .124:5432  │
  └───────────┘               |   └───────────┘            └─────┬──────┘
                              |                                  │ reads
  ┌───────────┐               |                            ┌─────▼──────┐
  │ MicroK8s  │  no link      |                            │ hb-watchdog│
  │ + ML pods │  by design    |                            │ (CronJob)  │
  └───────────┘               |                            └─────┬──────┘
                              |                                  │ email
                              |                            ┌─────▼──────┐
                              |                            │  on-call   │
                              |                            │   inbox    │
                              |                            └────────────┘
```

Traffic only ever goes outward from Calicut. Nothing in the cloud
connects into the edge site, because there is no inbound path.

**The agent has no connection to MicroK8s.** That is deliberate. If it
ran as a pod, a cluster crash would look exactly like a dead server and
you would be paged for a power outage that never happened.

### One minute in the life of the system

1. The agent reads `/proc` (CPU, memory, uptime), `statvfs` (disk) and
   `nvidia-smi` (GPU). If a collector fails it reports `null` and carries
   on — losing a number must never cost us the heartbeat.
2. It sends one HTTPS POST with a bearer token. **It does not send a
   timestamp.** If the POST fails it logs it and forgets it. No retry
   queue. Next minute is the retry.
3. hb-ingest checks the token, then the shape. Bad token = `401`.
   Malformed body = `422`. Both happen *before* any database code runs,
   so a broken sender can never make a dead site look alive.
4. The database stamps the time itself: `last_seen_at = NOW()`. This is
   why the clock on the Calicut box is irrelevant — it could be ten
   minutes fast and the outage record would be unaffected.
5. hb-watchdog reads every row and asks: has it gone quiet, and is any
   number too high?

---

## The three states

| State | Means | Decided by |
|---|---|---|
| `OK` | Spoke recently, all numbers fine | Age under 300s, nothing over threshold |
| `DEGRADED` | Alive and talking, but running out of something | Fresh message, but CPU / RAM / VRAM / disk over 90% |
| `DOWN` | Gone quiet | No message for over 300s (five missed beats) |

**DOWN always beats DEGRADED.** If a site has gone quiet, the readings we
hold are out of date, so there is nothing meaningful to say about its
disk.

GPU temperature is collected and shown in the email, but is deliberately
**not** a trigger.

### You do not get 60 emails an hour

The watchdog checks every minute, but re-alerts follow a ladder:
**15 minutes, then 1 hour, then every 6 hours.** Over a 13-hour outage
that is 5 emails out of 780 checks.

The ladder position is worked out from *how long the site has been in
this state*, not from a counter. That is why killing and restarting the
watchdog mid-outage does not produce a duplicate email — it reads the
same row and reaches the same answer.

### Three protections that are easy to miss

- **An email only counts as sent if it was actually sent.** The
  "last alerted" timestamp is written only after the mail server accepts
  the message. If SMTP is down the ladder does not advance and the next
  run retries.
- **If the database is unreachable, that is its own alert.** It does not
  appear as "all sites down". When the table cannot be read we know
  nothing about any site, and the email says exactly that.
- **Two watchdogs cannot double-alert.** Each run takes a Postgres
  advisory lock; a second run exits quietly.

---

## The two tables

| Table | Holds | Growth |
|---|---|---|
| `site_heartbeat` | **Now.** One row per site: when it last spoke, its last readings, its alert state. | 1 row per site, forever |
| `site_heartbeat_history` | **The past.** Every message received, for looking back at what the box looked like before it died. | 1,440 rows/site/day, auto-deleted after 30 days |

Both are new. The migration only ever adds.

---

## Testing locally

You never have to touch the Calicut server to test this.

```bash
cd local
docker compose up -d --build
```

Then open **http://localhost:8025** — that is the fake inbox. Alerts
land there instead of being delivered.

| Port | What |
|---|---|
| 8080 | hb-ingest, curl it directly |
| 8025 | MailHog, read the captured alerts |
| 55432 | Postgres, inspect the tables |

### Useful commands

```bash
# watch heartbeats arriving
docker compose logs -f ingest

# current state of every site
docker compose exec postgres psql -U hb -d hb \
  -c "SELECT site_id, alert_state, age(now(), last_seen_at) FROM site_heartbeat;"

# make the edge go dark, then watch the alert arrive at :8025
docker compose stop agent

# bring it back and get the recovery email
docker compose start agent

# see real GPU / VRAM numbers (containers have no nvidia-smi)
./run-agent-host.sh

# run the timing tests
cd .. && python3 -m pytest watchdog/test_state.py -q
```

### Timings are compressed so a 3-minute outage takes 20 seconds

| Setting | Production | Local | Env var |
|---|---|---|---|
| Heartbeat interval | 60s | 5s | `HB_TICK_SECONDS` |
| Grace before DOWN | 300s | 20s | `HB_GRACE_SECONDS` |
| Escalation ladder | 15m, 1h, 6h | 15s, 60s, 360s | `HB_ESCALATION_LADDER` |
| Watchdog interval | 60s (cron) | 5s (loop) | `HB_WATCHDOG_INTERVAL_S` |

Every value is an environment variable whose default is the production
value. Nothing is hardcoded differently for tests — the local stack just
passes different numbers.

### Identical to production vs swapped for local

**Identical:** all three programs (same source, no test-only branches),
the ingest and watchdog images, the migration file, token checking, shape
validation, all status codes, the full state machine and ladder, and the
email subjects and bodies.

**Swapped:** Postgres is a throwaway container (**not** 192.168.1.124),
email goes to MailHog, the CronJob becomes a plain loop, the agent runs
in a container instead of systemd, and plain HTTP replaces HTTPS.

### What local testing cannot prove

- **Real network flakiness.** Docker's network is far too reliable to
  imitate a consumer link. You can stop containers, but not get packet
  loss or a link that half works.
- **TLS.** Locally the agent talks plain HTTP. Certificate verification
  and CA bundles are untested until the real endpoint exists.
- **GPU collection in a container.** There is no `nvidia-smi`, so the
  heartbeat reports an empty GPU list. Use `run-agent-host.sh` for real.
- **systemd behaviour.** `Restart=always`, boot ordering and journald
  cannot be tested in Docker.
- **Whether the cluster can reach 192.168.1.124.**

---

## Deployment: what goes where

| What | Machine | Path / how |
|---|---|---|
| `hb_agent.py` + venv | Calicut server | `/opt/hb-agent/` |
| Agent env file (holds the token) | Calicut server | `/etc/hb-agent/hb-agent.env`, root-owned, `0600` |
| `hb-agent.service` | Calicut server | `/etc/systemd/system/`, then `systemctl enable --now` |
| hb-ingest image | Cloud cluster | Deployment + Service |
| hb-watchdog image | Cloud cluster | CronJob, `*/1 * * * *` |
| `configmap.yaml` | Cloud cluster | `kubectl -n NS apply -f` |
| 3 Secrets | Cloud cluster | `kubectl create secret generic` |
| Small PVC for watchdog state | Cloud cluster | 1Mi at `/var/lib/hb-watchdog` |
| Migration `001` | Postgres host | `psql -f 001_...up.sql`, once |

### Secrets

| Secret | Cloud side | Calicut side |
|---|---|---|
| Bearer token | Secret `hb-ingest-token` | Same value, in the 0600 env file |
| Database password | Secret `hb-db` | **Never** — the agent has no DB access |
| SMTP password | Secret `hb-smtp` | **Never** |

If someone gets root on the Calicut box, all they win is the ability to
write heartbeats. They cannot read your database and cannot send mail as
you.

Host, port, database name and user are **not** secret and live in the
ConfigMap in plain sight. Only the password is a Secret.

---

## Configuration

Every configurable value is an environment variable with a documented
default. See `local/.env.example` for the full list and
`deploy/cloud/configmap.yaml` for the production values.

The ones you are most likely to change:

| Variable | Default | What it does |
|---|---|---|
| `HB_TICK_SECONDS` | `60` | How often the agent sends |
| `HB_GRACE_SECONDS` | `300` | Silence allowed before DOWN |
| `HB_ESCALATION_LADDER` | `15m,1h,6h` | Re-alert spacing |
| `HB_THRESHOLD_CPU_PCT` | `90` | DEGRADED trigger |
| `HB_THRESHOLD_MEM_PCT` | `90` | DEGRADED trigger |
| `HB_THRESHOLD_VRAM_PCT` | `90` | DEGRADED trigger |
| `HB_THRESHOLD_DISK_PCT` | `90` | DEGRADED trigger |
| `HB_DISK_MOUNTS` | `/` | Comma-separated mounts to watch |
| `HB_HISTORY_RETENTION_DAYS` | `30` | How long history is kept |

---

## Still to be decided

Before this can be deployed:

- **SMTP details** — host, port, auth mode, from-address, recipients.
  No email can be sent without them. Local testing works without it.
- **Namespace** — dedicated `monitoring`, or an existing one?
- **Registry** — private registry, or import straight into MicroK8s?
- **Exposure** — Ingress, NodePort or LoadBalancer, and what hostname?
  The agent must verify TLS; a self-signed cert means shipping a CA
  bundle to Calicut.

**Check this first:** is `192.168.1.124` on the cloud network or the
Calicut network? If that database lives on the Calicut LAN the design
breaks — the watchdog would sit inside the failure domain it is
watching, so an edge power cut would take out the alerting too and you
would get silence instead of an email. It must be on the cloud side.

---

## Known gap

**Nothing watches the watchdog.** If the CronJob stops running you get
silence, which is exactly what a healthy system looks like too.

Two ways to close it, to be decided:

1. An external dead-man ping to a third-party service.
2. A daily "all sites OK" digest, so silence is never ambiguous.

Neither is built, and neither will be without a decision.

---

## Current status

Built and tested: all three programs, the migration, the local stack.
47 unit tests pass on the timing rules, and a full DOWN -> recovery cycle
has been verified end to end against the local stack.

Next: `local/inject-failures.sh` (ten failure scenarios), then the
cluster and edge deployment files, then `DEPLOYMENT.md`.
