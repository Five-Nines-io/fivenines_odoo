# Fivenines Odoo API contract (v1)

This is the contract between the `fivenines_monitoring` Odoo module and the Fivenines server.
The module side is implemented in this repository. The server side is not written yet: this
document is the spec for that later fivenines-server PR. A stub that implements it lives in
`fivenines_monitoring/tests/stub_server.py`. The module's tests and the end-to-end check use it.

Machine-readable schemas (JSON Schema 2020-12, the subset the stub validates):

- `fivenines_monitoring/tests/schemas/enroll_request.schema.json`
- `fivenines_monitoring/tests/schemas/push_payload.schema.json` (a full push)
- `fivenines_monitoring/tests/schemas/push_node.schema.json` (a node push, revision 5)
- `fivenines_monitoring/tests/schemas/heartbeat.schema.json`
- example bodies: `fivenines_monitoring/tests/schemas/examples/*.json`

When this document and a schema disagree, the schema wins. Fix both in the same PR.

## 1. Principles

- **Push only.** Each Odoo database ("instance") calls Fivenines once a minute. Fivenines never
  connects to Odoo. Up to revision 4 the push runs from a scheduled action (`ir.cron`); from
  revision 5 every node (machine or container) of the database also pushes its own counters on
  a timer, and the scheduled action's push carries the database-wide blocks (section 5,
  "Multi-node Odoo").
- **One enrollment key per organization, one secret per instance.** The key is pasted in every
  instance you want to monitor. The instance sends it once, to `POST /odoo/v1/enroll`, and gets
  back a secret (`token`) that belongs to that instance only. From then on only the secret is
  used. **The key is used once and never kept in the database:** a key pasted in Settings is
  deleted as soon as the enrollment succeeds (a key in the Odoo config file or the environment
  stays where the operator put it). A key pasted later is kept only while the database needs
  one (revoked, ignored, a copy that needs a key) and until it is used; otherwise the next run
  deletes it. This mirrors how the agent works today (`ApiController#authenticate_host!` and
  `#enroll_host_via_token`): an `EnrollmentToken` (`SecureRandom.hex(32)`, revocable,
  `hosts_registered_count`, `last_used_at`) is swapped for a per-host `client_token`. The
  difference is that the Odoo module has a dedicated enrollment call instead of the agent's
  "first `/collect` carries the enrollment token and the answer carries `token`" swap. That keeps
  the enrollment key out of every metrics request.
- **Revocation.** Revoking an instance secret cuts that instance only. The module stops pushing,
  never re-enrolls on its own, and tries the same secret again once a day (so a server-side
  mistake heals by itself). Revoking the enrollment key blocks new enrollments only.
- **Copies announce themselves with the secret they carry.** The module sends a location
  fingerprint. When the database name, `database.uuid`, Odoo.sh stage or the neutralized flag
  changes, the database is a copy: it calls `/enroll` with the COPIED secret (no key needed) and
  the server mints a new secret for a new database, proposed for approval. A `web.base.url`
  change alone is adopted and flagged; the server tells a second live place apart (section 5).
- **Approval.** The server may hold a new database as **pending** ("waiting for approval"):
  the module keeps its credentials, sends nothing that would accumulate, and only checks again
  every `retry_after` seconds (default 900). Once accepted it pushes normally. **Ignored** is
  final for that database: the module stops, like after a revocation, with its own status.
- **Neutralization is respected.** A neutralized copy (Odoo.sh staging, `odoo-bin neutralize`)
  keeps its secret, but Odoo deactivated its push cron and the module never re-activates it by
  itself. One click on the copy's settings screen ("Turn it on") does; the copy then announces
  itself as above and lands as pending.
- **Error messages are the organization's choice** (revision 6). Error messages and
  tracebacks can hold personal data, so they are off unless the Fivenines organization turns
  them on: one switch for the whole organization, sent to every database with every answer
  (section 4, "Error messages from Fivenines"). Once it is on, each database can still turn
  them off.
- **Unknown is `null`, never `0`.** A `0` in a payload is a measurement. Anything the module could
  not measure is `null` (or the whole block is `null`), and the reason may appear in
  `collector_errors`.

## 2. Transport

| | |
|---|---|
| Base URL | `https://api.fivenines.io` (overridable in the module, see the README) |
| Paths | `POST /odoo/v1/enroll`, `POST /odoo/v1/collect` |
| TLS | HTTPS only. The module refuses a plain `http://` URL except to a loopback IP literal or `localhost` (the stub; a DNS name such as `127.example.com` is not loopback) or when `fivenines_allow_insecure_http = True` is set in the Odoo config file. |
| URL source | When the enrollment key comes from the Odoo config file or the environment (server-wide), the API URL comes from the same level or the default, never from one database's Settings: a database administrator cannot redirect the organization key. |
| Timeout | The module waits 10 s for the connection and 10 s per read, then gives up until the next minute. |
| Redirects | Not followed. Answer at the URL. |
| Secret endpoint | An instance secret is only ever sent to the API URL that issued it (recorded at enrollment), whatever the Settings or config say later. |

### Request headers

| Header | Value |
|---|---|
| `Authorization` | On `/enroll`: `Bearer <enrollment key>`, or `Bearer <instance token>` when a copy announces itself with the secret it carries (the body's `credential` says which). On `/collect`: `Bearer <instance token>`. The ONLY place a credential appears: never in the URL or the body. The server reads it like `ApiController#client_token`: last space-separated word. |
| `Content-Type` | `application/json`: the body is UTF-8 JSON. **All strings are valid Unicode; lone surrogates are replaced by U+FFFD** (Python can hold them, e.g. surrogateescape-decoded bytes in a log message or a path; escaped, `\udc80`, they would break strict parsers). The module does this for every string it sends, keys included; a valid surrogate pair is kept. The server does NOT repair them: a body with an escaped lone surrogate is malformed, answered 400. |
| `Content-Encoding` | `gzip`. The module always compresses. The server must inflate (the agent API already does this in its middleware) and apply its body cap AFTER inflation. 2 MB is plenty: a real push is 3-30 KB of JSON before compression. |
| `Accept` | `application/json` |
| `User-Agent` | `fivenines-odoo/<module version> (Odoo <release.version>; Python <x.y.z>)`, e.g. `fivenines-odoo/19.0.1.0 (Odoo 19.0; Python 3.12.3)` |

### Response format

JSON object. Success: `{"status": "ok", ...}`. Error: `{"status": "error", "message": "..."}`, the
envelope `/collect` already uses for agents. The module logs `message` (truncated to 300 chars)
and shows it on its settings screen, so it must never contain a secret.

## 3. Enrollment: `POST /odoo/v1/enroll`

Sent:

- with the **enrollment key**: when the instance has no secret (first run after a key is
  configured), when an administrator clicks "Re-enroll" (which needs a key: without one the
  module forgets nothing), or when a copy's secret is refused (401) and a key is available;
- with the **instance secret** the database carries: when the fingerprint shows a copy
  (section 5), or after a 409 on `/collect`.

### Request body

```json
{
  "schema_version": 1,
  "credential": "enrollment_key",
  "reason": "first_enrollment",
  "previous_instance_id": null,
  "changed": [],
  "key_source": "settings",
  "instance": {
    "fingerprint": "7eaf547f64ce6a8de124c6ef4fbe1814536c18f13b0b3b205a40fff2ba2f3722",
    "fingerprint_components": {
      "database": "odoo",
      "database_uuid": "69bc4150-e9e8-11f1-9a52-06616917c26d",
      "base_url": "https://odoo.example.com",
      "odoo_stage": null,
      "neutralized": false
    },
    "database": "odoo",
    "database_uuid": "69bc4150-e9e8-11f1-9a52-06616917c26d",
    "base_url": "https://odoo.example.com",
    "odoo_stage": null,
    "urls": ["https://odoo.example.com", "https://shop.example.com"],
    "odoo_version": "19.0",
    "odoo_serie": "19.0",
    "odoo_version_info": [19, 0, 0, "final", 0, ""],
    "edition": "community",
    "module_version": "19.0.1.0",
    "python_version": "3.12.3",
    "hostname": "odoo-vm",
    "workers": 0,
    "max_cron_threads": 2
  }
}
```

| Field | Meaning |
|---|---|
| `schema_version` | Always `1` for this contract. |
| `credential` | `enrollment_key` or `instance_secret`: what the `Authorization` header carries. |
| `reason` | `first_enrollment`, `fingerprint_changed` (a copy, section 5; also a copy enrolling with a key after its secret was refused), `conflict` (after a 409), `manual` ("Re-enroll" button). The reason and `previous_instance_id` are kept until an enrollment succeeds, so a retry after a failure carries them too. |
| `previous_instance_id` | The instance this database reported as before. `null` on a first enrollment. Lets the server show "copied from X" or offer to merge a move. |
| `changed` | The fingerprint components that differ from the stored ones (e.g. `["database_uuid"]`, `["neutralized"]`). Empty when not a copy, and after a 409 (the module saw no change). |
| `key_source` | Where the module found the key: `settings` (this database), `odoo.conf`, `environment`. `null` when `credential` is `instance_secret`. |
| `instance.fingerprint` | sha256 hex of the canonical JSON (sorted keys, `json.dumps(..., sort_keys=True)`) of `fingerprint_components`. |
| `instance.fingerprint_components.database` | PostgreSQL database name. |
| `instance.fingerprint_components.database_uuid` | `ir.config_parameter` `database.uuid`. |
| `instance.fingerprint_components.base_url` | `web.base.url`, normalized: lowercase scheme and host, default port dropped, trailing `/` dropped. |
| `instance.fingerprint_components.odoo_stage` | The `ODOO_STAGE` environment variable (`production`, `staging`, `dev` on Odoo.sh). `null` when self-hosted. |
| `instance.fingerprint_components.neutralized` | `database.is_neutralized` (set by Odoo's neutralization). A fingerprint stored before this component existed compares it as `false`. |
| `instance.urls` | Every URL the database knows, for matching existing uptime monitors: `web.base.url` first, then each `website.domain` (`https://` added when it has no scheme), normalized like `base_url`, without duplicates, at most 50. NOT part of the fingerprint: adding a website is not a copy. |
| `instance.odoo_version` / `odoo_serie` / `odoo_version_info` | `odoo.release.version`, `.serie`, `.version_info`. Enterprise builds look like `17.0+e`. |
| `instance.edition` | `enterprise` when `web_enterprise` is installed, else `community`. |
| `instance.module_version` | Manifest version of the module, e.g. `19.0.1.0`. |
| `instance.workers`, `max_cron_threads` | From the Odoo config. `workers = 0` means threaded mode. |

The `base_url` is the public URL: the server may offer to create an uptime monitor on it at
enrollment (the issue's install flow, step 4), or attach the existing monitors whose URL is in
`urls`.

### Responses

| Status | Body | Module behaviour |
|---|---|---|
| `201` (`200` when a secret's own, unchanged database announces itself again) | `{"status": "ok", "state": "monitored", "instance_id": "<string>", "token": "<secret>", "name": "<display name>"}` | Stores `token` and `instance_id` in `ir.config_parameter` (admins only), committed on their own cursor so a rolled-back transaction cannot cause a double enrollment, deletes a key pasted in Settings, then pushes in the same run. A 2xx without `token` or `instance_id` is treated as a retryable failure. |
| `202` | `{"status": "pending", "state": "pending", "instance_id": "<string>", "token": "<secret>", "name": "<display name>", "retry_after": 900}`: the database is proposed and waits for approval. | Stores the credentials like a 201 (the key is used: it is deleted), records the `pending` status with `name`, pushes nothing and checks again after `retry_after` seconds (see "Pending" below). |
| `410` | `{"status": "error", "code": "ignored", "name": "<display name>", "message": "..."}`: an administrator chose Ignore for this database (e.g. the same copy announcing itself again). | Records the `ignored` status (final, see below). |
| `401` | invalid or revoked credential | With the enrollment key: remembers the refused key (as a hash) and makes no more requests until the key changes or an admin clicks a button. With a copy's secret (the original was revoked): enrolls at once with the enrollment key if one is configured, else records `copy_needs_key` and waits for a key. |
| `402` | organization subscription inactive (same meaning as `/collect` today) | Retries in 1 hour. |
| `403` | instance limit reached (`PlanFeatures#instances_limit_reached?`) | Retries in 1 hour. |
| `422` / `400` / `413` | payload refused (contract drift) | Bounded backoff (section 7), warning logged at most every 15 min. |
| `429` | rate limited | Waits `Retry-After` seconds (capped at 1 hour), else 60 s. |
| `404`, `5xx`, timeout, connection error | not deployed yet / transient | Bounded backoff (section 7). |

Revision 6: every 2xx answer (`201`, `200`, `202`) also carries the `config` object (section 4,
"Error messages from Fivenines").

#### Pending and ignored

- **Pending** (`202`, `state: "pending"`, on `/enroll` or `/collect`): the module keeps its
  secret and instance id, and does not accumulate anything for later: on a `202` to a push it
  drops the counters of that window (fresh baseline, spool files of dead processes deleted)
  because the server stored nothing. It checks again (one push) every `retry_after` seconds:
  the body's `retry_after`, else the `Retry-After` header, else 900, bounded to 300..21600. The
  first push after the database is accepted carries `window.baseline_reset = true` and only
  counts from the previous check. "Send now" checks at once.
- **Ignored** (`410` with `code: "ignored"`, on `/enroll` or `/collect`): final. The module
  keeps its secret but makes no automatic request at all any more. "Send now" asks once (a
  database un-ignored in Fivenines answers 200 and resumes); "Re-enroll" with a key proposes
  the database anew. The status is recorded with the copy it applies to: an ignored copy stays
  silent. A new copy of an ignored database announces itself once with the copied secret (its
  fingerprint changed), and the server answers it `410` too: **an ignored database's secret gets
  `410` whatever it announces**, and nothing opens. Ignore is final for that database and for
  what is copied from it (no spam chains of proposals). The copy then holds as ignored; only
  "Re-enroll" with a key proposes it (the key path, a new proposal). A `410` WITHOUT `code: "ignored"` (a retired path, a CDN) is a retryable failure,
  never the final state; likewise a `202` without `state: "pending"` is not an acknowledgement.
- **A copy whose copied secret cannot announce it** enrolls with the enrollment key at once,
  sent to the URL of the key's own level (section 2), never to the endpoint that issued the
  secret; as a copy (`fingerprint_changed` or `conflict`) it lands pending. Without a key it
  records `copy_needs_key` and makes no request until a key is configured or "Send now" is
  clicked. This happens on:
  - `401`: the secret's own database is revoked (or the secret is unknown);
  - `403`: the secret's own database is disabled;
  - `409`: this copy was already ACCEPTED (monitored) in Fivenines and announces itself again
    with the copied secret (e.g. staging refreshed from production), whatever its silence. It
    never gets its own secret back and never takes over.
- Pending and ignored show on the settings screen with the `name` the server returned.
- The holds above (ignored, `copy_needs_key`) are recorded with the copy they apply to (its
  database name, uuid, stage and neutralized flag, not `base_url`): an admin login that rewrites
  `web.base.url` on an ignored copy keeps it silent.

Server notes:

- Look the key up like `EnrollmentToken.active.lock.find_by(token:)`, bump
  `hosts_registered_count` and `last_used_at`, and refuse with 401 when it is unknown or revoked.
  The same organization key can serve agents and Odoo instances: the issue asks for "one
  enrollment key per Fivenines organization".
- `token`: `SecureRandom.hex(32)`, unique, revocable on its own, like `Host#client_token`.
- Store the fingerprint (hash + components) on the instance (needed for the 409 rule).
- An enrollment with `credential: "instance_secret"`: authenticate the secret like `/collect`
  (401 when unknown or revoked, 403 when that secret's own database is disabled, **410
  `{"status":"error","code":"ignored"}` when that database is ignored, whatever the body
  announces: nothing opens**). If the fingerprint equals the instance's stored one and the
  reason is not `conflict`, answer that same instance (200, nothing changes). Otherwise this is a
  copy of that instance, in the same organization: create a NEW instance with a new token,
  `previous_instance_id` = the secret's instance, state `pending`, and answer 202. The original
  instance and its token are untouched. If the same copy (copy of the same instance, same
  database name, uuid, stage and neutralized flag; `base_url` aside, an admin login rewrites it)
  already exists, answer that one (after a `conflict`, whose copy differs from the original by
  its place only, the same copy is the one with the same full fingerprint): an ignored copy stays ignored (410), a pending one
  gets its token back, an ACCEPTED one is answered **409**, whatever its silence (its token is
  never handed out again, and the announcing place never takes over).
- With the enrollment key:
  - `reason` `fingerprint_changed` or `conflict` (a copy, e.g. one whose copied secret got a
    401 and fell back to a configured key, possibly server-wide): **always pending (202)**, never
    monitored without a click: a copy is proposed, never added (nor billed). `copy_of` is
    `previous_instance_id` when that database belongs to the key's organization (otherwise the
    proposal has no `copy_of`).
  - `first_enrollment` and `manual`: monitored (201), unless the organization approves new
    databases (its policy: pending, 202).
- Dedup (optional, mirrors `host_for_dedup`): a `first_enrollment` whose fingerprint equals an
  active instance of the same organization may get that instance back with a rotated token.
  This covers a module that lost its parameters. Never dedup `fingerprint_changed`, `conflict`
  or `manual`, and never dedup onto an instance that pushed in the last 15 minutes (that
  instance is alive: rotating its token would cut it off).

## 4. Push: `POST /odoo/v1/collect`

One per minute per node, with `Authorization: Bearer <instance token>`. Two kinds of body share
this endpoint: a metrics push (`kind: "metrics"`, below; a body without `kind` is a metrics push)
and, while monitoring is paused in Odoo, a paused heartbeat (`kind: "heartbeat"`, "Paused
heartbeat" below, `heartbeat.schema.json`).

A metrics push is one of two kinds (revision 5, `push_kind`):

- **full** (`push_kind: "full"`, `push_payload.schema.json`): sent by the scheduled action, so
  one per minute for the whole database. It carries the node's own blocks AND the database
  blocks (`crons`, `database`, and the instance's database fields). A push without `push_kind`
  (revision 4 and before) is a full push.
- **node** (`push_kind: "node"`, `push_node.schema.json`): sent by each node on its own timer.
  It carries the node's own blocks and the database's identity, and OMITS the database blocks:
  absent means "not read by this push", never `null` (`null` keeps its meaning: read and
  failed).

| Block | Scope | Full push | Node push |
|---|---|---|---|
| `node_id`, `stream_id`, `seq`, `attempt`, `window` | node | yes | yes |
| `http`, `logs` (counters) | node | yes | yes |
| `process`, `events`, `system` (gauges) | node | yes | yes |
| `instance.instance_id`, `fingerprint`, `fingerprint_components`, `fingerprint_change` | database (each node computes it every run) | yes | yes |
| `instance.hostname`, `workers`, `max_cron_threads` | node | yes | yes |
| `instance.database`, `database_uuid`, `base_url`, `odoo_stage`, `urls`, the versions, `edition`, `module_version`, `python_version` | database | yes | absent |
| `crons`, `database` (PostgreSQL, size) | database | yes | absent |
| `database_read_at` | database | yes | absent |
| `collector_errors` | the push | yes | yes |

The full push is also its node's push: it carries the spool of the node the scheduled action
ran on, in that node's stream. So a node sends one push a minute, full or node, never both.

### Counters and gauges

Two kinds of values travel in a push:

- **Window counters** (everything in `http`, `logs`): what happened during
  `[window.start, window.end]`. Every Odoo process keeps cumulative counters since it started.
  The cron subtracts the snapshot of the last push the server ACKNOWLEDGED. So **a failed push
  loses nothing**: the next one covers a longer window. Rates must be computed as
  `count / window.seconds`, never assumed per minute.
- **Gauges** (`crons`, `database`, `system`, `process`): the state at `sent_at`. Percentages that
  need two samples (CPU) cover `system.sample_interval_seconds` before `sent_at`.

`stream_id` names a counter stream: a random id created with every baseline (enrollment, or
`state.json` lost on a reboot or a container redeploy). `seq` is `1 +` the seq of the last
acknowledged push **of that stream**, and restarts at 1 with a new `stream_id`. Dedup on
`(stream_id, seq)`, never on `seq` alone. A push that failed is resent with the SAME stream and
seq and a longer window. If the server gets a (stream, seq) it already accepted, the module never saw the
answer (timeout after the server processed it): the window overlaps the accepted one. The server
should then accept the gauges and keep only the part of the counters it has not stored yet
(window from the previous `window.end`), or drop the counters of that push. It must answer 200
either way, or the module will keep resending.

Revision 5 adds `attempt`, so a resend no longer depends on the clocks: equal window ends
cannot prove equal counters (a resend after the Odoo host's clock stepped back can carry the
same `window.end` and more counters). Both sends of one `(stream_id, seq)` count from the same
acknowledged baseline, so:

- `attempt` higher than the accepted push's: the counters not stored yet are this push's minus
  the accepted push's, field by field (histogram buckets included, never below 0). Error groups
  are subtracted per `fingerprint`; a group that left the top 50 since counts nothing more.
- `attempt` equal or lower: the same body again (a proxy or client retry): drop its counters.
- no `attempt` (revision 4): the rule above, by window ends.

The module stores the attempt in `state.json` before it sends, so a send interrupted by a
crash is never repeated under the same number.

`window.baseline_reset = true` means the counters restarted from zero at `window.start`: first
push after an enrollment, or after the module's spool directory was lost (host reboot, `/tmp`
wiped). The counters are correct for the window, but nothing before it was counted. Every new
`stream_id` starts with it, and only a new `stream_id` carries it.

From revision 5 a stream belongs to one node: the server keys streams by `(node_id, stream_id)`
and dedups on `(node_id, stream_id, seq)` (section 5, "Streams per node").

### Units

- Timestamps: Unix time in seconds, float (`sent_at`, `window.*`, `*_at`, cron `nextcall`).
- Request latency: milliseconds. Other durations: seconds (field names say `_ms` or `_seconds`).
- Sizes: bytes. Percentages: 0-100.

### Body, top level

| Field | Type | Meaning |
|---|---|---|
| `schema_version` | int | `1` |
| `kind` | string | `metrics`. |
| `push_kind` | string | Revision 5: `full` or `node` (above). Absent: a full push from a revision 4 module. |
| `node_id` | string | Revision 5: 32 lowercase hex chars naming the node (section 5, "Multi-node Odoo"). Absent: a revision 4 module. A body with `node_id` also carries `push_kind` and `attempt` (the schema requires them): a revision 5 body never arrives half-tagged. |
| `sent_at` | float | When the payload was built. |
| `stream_id` | string | See above. |
| `seq` | int >= 1 | See above. |
| `attempt` | int >= 1 | Revision 5: `1` for the first send of this `(stream_id, seq)`, `+1` on each resend (see above). Absent: a revision 4 module. |
| `final` | bool | Revision 5, optional: `true` on the last push of a node that stops cleanly (section 5, "A clean end"). Absent means `false`. |
| `window.start` / `window.end` / `window.seconds` | float | Counter window. |
| `window.baseline_reset` | bool | See above. |
| `instance` | object | The enrollment `instance` object (section 3), plus `instance_id` and `fingerprint_change`. |
| `process` | object or null | Odoo server process (below). |
| `events` | array | Restarts and worker changes (below). |
| `http` | object or null | Requests in the window. `null` = request capture impossible (access logging disabled): unknown, not zero. |
| `logs` | object or null | WARNING / ERROR / CRITICAL in the window. |
| `crons` | object or null | Scheduled actions (gauge). |
| `database` | object or null | PostgreSQL (gauge). |
| `system` | object or null | Host and container (gauge). |
| `database_read_at` | float | Revision 5, required on a full push that says `push_kind: "full"`: when the database blocks were read, on PostgreSQL's clock (`clock_timestamp()` in the reading transaction), so every node reads one clock. At the push, or earlier (at most 60 s) when the scheduled action handed them to its node's next push (section 5, "The push model"). The server orders the database blocks by it, never stores an older read than the one it holds, and takes it as the read time of `crons`. Freshness is the module's guarantee (handed blocks older than 120 s on its monotonic clock are dropped); the server never compares it with `sent_at`, which is on another clock. |
| `collector_errors` | array | `{collector, type, message}` for each collector that failed (its block is then `null` or partial). `message` is at most 200 chars. |

`instance.fingerprint_change` is `null`, or `"base_url_changed"` on every push from the moment
the module adopted a new `web.base.url` until one push is acknowledged (section 5).

### `process`

| Field | Meaning |
|---|---|
| `pid`, `started_at` | Odoo master process (prefork) or server process (threaded). |
| `mode` | `prefork` (workers > 0), `threaded` (workers = 0), `gevent`, or `null` if unknown. |
| `workers` | `[{pid, started_at, last_flush_at}]`: live processes that flushed counters for this database (HTTP workers that served it, the cron worker...). |
| `request_capture` | `native` (the access log is at INFO: the `werkzeug` logger up to Odoo 19.0, `odoo.http.server` from 20.0), `forced` (Odoo runs with `log_level = warn`; the module lowered only the access logger and filtered the other handlers, so the log output is unchanged), `disabled` (then `http` is `null`). |

### `events`

Computed against the last acknowledged push, so an event is resent until the server got it.

| `type` | Fields | Meaning |
|---|---|---|
| `server_restart` | `at` (new start time), `previous` and `current` (`{pid, started_at, mode}`) | The master process changed since the last acknowledged push: restart or redeploy. The previous identity is stored in the database, so this survives a reboot or a new container. |
| `workers_changed` | `at`, `started` (pids), `exited` (pids) | The set of live processes changed: worker recycling (`limit_request`, memory limits) or restart. |

### `http`

Built from the HTTP access log record. Up to Odoo 19.0 that is the `werkzeug` record: status =
`record.args[1]` (Werkzeug 2+; Werkzeug 1.x, e.g. Debian bullseye's in the official `odoo:16`
image, logs the line pre-formatted and the status is parsed from its end), time and SQL from
`record.perf_info` = `query_count query_time remaining_time` (Odoo 12+). Odoo 20.0 serves HTTP
itself (h11): its access line is an INFO record of the `odoo.http.server` logger with
`http_response_status`, `query_count`, `query_time` and `remaining_time` as record attributes.
Total time = `query_time + remaining_time`. Only requests served for THIS database are counted.

| Field | Meaning |
|---|---|
| `requests_total` | Requests in the window. |
| `requests_by_status` | `{"1xx", "2xx", "3xx", "4xx", "5xx", "other"}` counts. |
| `requests_per_minute` | `requests_total * 60 / window.seconds`. `null` when the window is empty. |
| `timed_requests` | Requests that carried a usable `perf_info`. Latency and SQL figures are over these. |
| `latency_ms.p50` / `p95` / `p99` / `mean` | Milliseconds. Percentiles are interpolated in the histogram below. Values above the last bound read as that bound (60000). `null` when `timed_requests = 0`. |
| `latency_histogram.bounds_ms` | Bucket upper bounds: `[5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000, 30000, 60000]`. |
| `latency_histogram.counts` | 14 counts: `counts[i]` = latency in `(bounds[i-1], bounds[i]]`, the last one = above 60 s. Lets the server merge windows and compute its own percentiles. |
| `sql_queries_total`, `sql_time_ms_total` | Sums over timed requests. |
| `sql_queries_per_request`, `sql_time_ms_per_request` | Averages. `null` when `timed_requests = 0`. |

Long-polling and websocket requests are counted like any request.

### `logs`

| Field | Meaning |
|---|---|
| `messages` | `on` or `off`: whether the `last_*` texts below are sent. `on` only while Fivenines allows error messages (`config.error_messages`, section 4, "Error messages from Fivenines") and this database's "Send error messages" is on (its default once allowed). `off` by default: before any answer carried `config`, while Fivenines does not allow them (the organization's setting or the database's override there), or when a database administrator turned them off in Odoo. Modules 1.0 to 1.8 sent `on` by default. |
| `warning_count`, `error_count`, `critical_count` | Records at that level for this database in the window. |
| `fingerprints` | Top 50 ERROR/CRITICAL groups by count: `{fingerprint, count, logger, level, message_template, exception_type, exception_origin, location, last_seen_at, last_message, last_traceback}`. |
| `fingerprints_truncated` | More groups existed (or a process hit its 100-group cap). |

Grouping key: logger, level, the message TEMPLATE (`record.msg` before `%` substitution, so no
argument value ever leaves the instance), exception type, and the innermost
traceback frame (`exception_origin`, `path:line function`) or else the log call site
(`location`). `fingerprint` is 16 hex chars, stable across processes and restarts.
A message formatted before logging (an f-string, `'x %s' % v`, `str(e)`, Werkzeug 1.x lines) has
no template: its values are masked before grouping and sending (emails, URLs, query values,
`Key (col)=(value)`, quoted strings, long hex ids and numbers become `<email>`, `<url>`, `?`,
`=(?)`, `'?'`, `<hex>`, `N`), so its variants also share one fingerprint. A pre-formatted
message longer than 2000 characters is cut: only its text before the first quote or `=(` is kept
(without either, up to the last whitespace before the cut), masked the same way, and ends with
` [cut]`.

The latest occurrence of each group is sent as is, with its values, when `messages` is `on`.
The sample is taken at most once every 10 seconds per group (masking runs under the logging
lock), and one push carries at most 200,000 characters of texts, given to the groups in count
order; the groups past that budget go without texts.

| Field | Meaning |
|---|---|
| `last_seen_at` | When the latest occurrence was logged. Sent in both modes. |
| `last_message` | The formatted message (`record.getMessage()`), at most 2000 chars (cut at a whitespace, ends with `[cut]`). `null` when `messages` is `off` or past the budget. |
| `last_traceback` | The formatted traceback (and stack info), its LAST 8000 chars (starts with `[cut] `), `null` without one, when `messages` is `off` or past the budget. |

Credentials are masked in both texts, always, whatever the switch: `user:password@` in URLs and
DSNs becomes `***:***@`; the value of an `Authorization` header, of a secret-named key
(`password`, `passwd`, `pwd`, `secret`, `token`, `api_key`, `access_key`, `private_key`,
`session_id`, `signature`, `credentials`, also as a suffix: `smtp_password`, `x-api-key`) after
`=` or `:` becomes `***`; `Bearer <token>` becomes `Bearer ***`; JWTs become `<jwt>`; hex runs of
32+ chars (Fivenines secrets, most API keys) become `<hex>`. The masks are a deny-list with
bounded quantifiers (linear time), applied BEFORE the length cut on a window a little larger
than the bound, so a cut never separates a secret's name from its value: a secret in another
shape (free prose, an unnamed value) is not recognized.

### `crons`

Read with Odoo's own cursor (no extra connection), excluding the module's own job.

| Field | Meaning |
|---|---|
| `active_count` | Active scheduled actions. |
| `due_count` | `nextcall <= now`. |
| `overdue_count` | `nextcall` older than `late_threshold_seconds` (300). |
| `running_count` | Jobs whose `ir_cron` row is locked right now (Odoo holds `FOR NO KEY UPDATE` on a running job). Probed with `SKIP LOCKED` on a separate cursor, never waits. `null` if the probe failed. |
| `late_count` | Overdue and NOT running: nobody picks it up (cron threads saturated or disabled). |
| `stuck_count` | Running and overdue by more than `stuck_threshold_seconds` (1800). |
| `failing_count` | Jobs with `failure_count > 0`. `null` on Odoo 16 and 17 (the field exists from Odoo 18, saas-17.3). |
| `failure_fields_available` | Whether `failure_count` / `first_failure_date` exist. |
| `jobs` | **Every active scheduled action** except the module's own push job (module 1.2+): `{id, name, state, nextcall, lastcall, lateness_seconds, interval, priority, running, failure_count, first_failure_at}`, at most 300. The attention jobs come first (`stuck`, `late`, `failing`, `running`, the most overdue first), then the `ok` ones by next run, so a truncation never hides a problem. |
| `jobs[].state` | `ok` (nothing to look at), `late` (overdue and not running; also when the running probe failed, then `running` is `null`), `stuck`, `running`, `failing` (`failure_count > 0`, not late, stuck nor running). |
| `jobs[].failure_count`, `first_failure_at` | Odoo 18+; `null` before. |
| `jobs_complete` | `true` (module 1.2+): `jobs` is the full set of active scheduled actions, up to the cap. Modules 1.0 and 1.1 send only the attention jobs (late, stuck, running, failing; at most 50) and no `jobs_complete`: when it is absent, read `jobs` as that subset (no `ok` state), and the counts above as the only view of the healthy ones. |
| `jobs_truncated` | More than 300 active jobs (more than 50 attention jobs before 1.2): the list was cut after the attention jobs. |

### `database`

| Field | Meaning |
|---|---|
| `size_bytes` | `pg_database_size(current_database())`. |
| `connections.total` / `active` / `idle` / `idle_in_transaction` / `waiting_on_lock` | `pg_stat_activity` rows for this database. |
| `longest_transaction_seconds` | Oldest open transaction on this database (excluding the module's own), measured at the read (`clock_timestamp()`, on a fresh `pg_stat_activity` snapshot), never negative. `null` if none. Modules 1.0 to 1.4 measured it from the reading transaction's start (`now()`), so a transaction that began after it read as negative (and the push was refused, `422`); module 1.5 fixed it. |
| `server_connections_total` | Client backends on the whole PostgreSQL server. |
| `server_max_connections` | `SHOW max_connections`. |
| `odoo_db_maxconn` | Odoo's pool size (`db_maxconn`). |
| `postgresql_version_num` | `SHOW server_version_num`. |

### `system`

| Field | Meaning |
|---|---|
| `host.cpu_count`, `host.cpu_usage_percent` | psutil. The percentage is over all host cores, between two cron runs (`null` on the first run). |
| `host.load_average` | `[1, 5, 15]` minutes. |
| `host.memory_total_bytes`, `memory_available_bytes`, `memory_used_percent`, `swap_total_bytes`, `swap_used_bytes`, `process_count` | psutil, host-wide. In a container this is the HOST: use `cgroup` for the real limits. |
| `cgroup` | `null` when no cgroup is readable. Otherwise: |
| `cgroup.version` | `1` or `2`. |
| `cgroup.path` | Our cgroup path from `/proc/self/cgroup` (`/` in a container namespace; `/system.slice/odoo.service` for a systemd service). |
| `cgroup.cpu_limit_cores` | CPU quota in cores (`cpu.max` or `cfs_quota/period`). `null` = no quota. |
| `cgroup.cpu_usage_percent` | Usage over the sample interval, as a percentage of the quota (or of all host cores without a quota). |
| `cgroup.cpu_throttled_seconds` | Throttled time during the sample interval. |
| `cgroup.memory_usage_bytes`, `memory_working_set_bytes` | Usage, and usage minus inactive file cache (what the OOM killer looks at). |
| `cgroup.memory_limit_bytes`, `memory_unlimited` | Limit in bytes; `null` + `memory_unlimited: true` when there is no limit. |
| `cgroup.pids_current`, `pids_limit` | `pids` controller (`null` limit = `max`). |
| `disk` | `{path, total_bytes, used_bytes, free_bytes, used_percent}` of the partition holding the filestore. |
| `odoo_processes` | `{count, rss_bytes, cpu_usage_percent}` for the Odoo master and all its children. CPU is a percentage of ALL host cores. |
| `sample_interval_seconds` | Time since the previous sample (for the CPU percentages). |

### Paused heartbeat

While "Pause monitoring" is on in Odoo, the module sends no metrics. Instead, every 15 minutes
(`every_seconds`, 900) it sends a small body to `/odoo/v1/collect` so Fivenines shows Paused
instead of firing "stopped sending":

```json
{
  "schema_version": 1,
  "kind": "heartbeat",
  "state": "paused",
  "sent_at": 1764240000.123,
  "paused_since": 1764236400.5,
  "every_seconds": 900,
  "instance": { "...": "the push payload's instance object, fingerprint_change null" }
}
```

- No counters, no `stream_id`/`seq`, no window, no gauges. The server must not apply the 409
  rule to it, adopt its fingerprint, nor touch the metrics streams; it records "paused, last
  heard at".
- The server shows **Paused** while the last heartbeat is newer than the last metrics push and
  younger than 3 x `every_seconds`, and holds the "stopped sending" alert meanwhile. If the
  heartbeats stop too, it reads it as not receiving, as usual.
- A heartbeat whose copy components (database name, uuid, stage, neutralized flag) differ from
  the instance's is answered `200` but NOT recorded: a copy carrying the secret never marks the
  original Paused (the module does not send one from a copy anyway).
- Answers: `200` (`{"status": "ok", "state": "paused"}`), and like a push: `202` pending,
  `410` ignored, `401` revoked (the module records these statuses). Anything else: the module
  tries again at the next heartbeat, never sooner.
- Only the database the secret belongs to sends it: a copy (other copy components than the
  stored fingerprint) stays silent, and a revoked or ignored database sends nothing unless an
  administrator clicks "Send now", which also sends one at once.
- Unpausing resumes metrics pushes at the next minute with a fresh baseline
  (`window.baseline_reset: true`, a new `stream_id`): nothing of the paused period is sent.

### Responses

| Status | Meaning | Module behaviour |
|---|---|---|
| `200` (any 2xx but 202) | Accepted. Body `{"status": "ok", "state": "monitored", "config": {"error_messages": false}}` (`config`: revision 6, below; ignored by modules before 1.9). | Marks the counters as acknowledged, deletes the spool files of dead processes, resets the failure count, clears a `revoked`, `pending` or `ignored` status. |
| `202` | Waiting for approval: nothing was stored. Body `{"status": "pending", "state": "pending", "name": "<display name>", "retry_after": 900}`. | Keeps the credentials, drops the window's counters, checks again after `retry_after` (section 3, "Pending"). |
| `410` | Ignored in Fivenines. Body `{"status": "error", "code": "ignored", "name": "<display name>", "message": "..."}`. | Records `ignored`: no automatic request any more (section 3). |
| `401` | Unknown, revoked or disabled instance token. | Keeps the secret, records `revoked`, stops pushing and tries again once every 24 h ("Send now" tries at once). It never re-enrolls on its own: that would undo the revocation. A later 2xx resumes on the same instance; an administrator's "Re-enroll" starts over as a new instance. A copy of a revoked database (new fingerprint) may enroll. |
| `402` | Subscription inactive. | Keeps the secret, retries in 1 hour. |
| `403` | Instance disabled or refused by policy. | Keeps the secret, retries in 1 hour. |
| `409` | Fingerprint conflict: this token is in use from another location (section 5). | Announces itself at once with the same secret: `/enroll` with `credential: "instance_secret"`, `reason: "conflict"` and `previous_instance_id`. The server treats it as a copy (new pending instance). |
| `400` / `413` / `422` | Payload refused. | Bounded backoff. The counters are kept (the window grows), warning logged at most every 15 min. Put a short reason in `message`. |
| `429` | Rate limited. | Waits `Retry-After` (capped at 1 hour), else 60 s. |
| `404`, `5xx`, timeout, connection error | Transient. | Bounded backoff (section 7). |

### Error messages from Fivenines: `config` (revision 6)

Every 2xx answer of `/enroll` (`201`, `200`, `202`) and of `/collect` (`200`, `202`, the paused
heartbeat's `200` too) carries the `config` object, reserved since revision 2 and defined here:

```json
{"status": "ok", "state": "monitored", "config": {"error_messages": false}}
```

| Field | Meaning |
|---|---|
| `config.error_messages` | Whether this database may send error messages and tracebacks (`last_message`, `last_traceback`): the EFFECTIVE value for this database. Fivenines computes it from the organization's setting (one switch for the whole organization, off by default) and, where set, that database's own override in Fivenines (the organization's default, on, or off). |

Module side (1.9+):

- It stores the value of every answer that carries one (`fivenines.config_error_messages`),
  and writes it only when it changes. An absent `config` (a server before revision 6), or an
  `error_messages` that is not a boolean, keeps the last stored value: off if none was ever
  stored.
- It sends the texts only while the stored value allows them AND the database's own "Send error
  messages" is on, which is its default once Fivenines allows them. Before any answer carried
  one (a fresh install, or a server before revision 6) it sends none: `logs.messages` is `off`.
- While Fivenines does not allow them, "Send error messages" is read-only in Settings, with the
  note "Turned off in Fivenines" (the organization's setting or the database's override), or
  "Off until Fivenines turns them on" before any answer. The module never writes the database
  administrator's own switch (`fivenines.error_messages_off`): saving the settings meanwhile
  keeps that choice for when Fivenines allows them.
- A change applies from the next push: the push whose answer brought it was built before.

Server side: while the value is off for a database, the server drops any `last_message` and
`last_traceback` it receives from it (modules 1.0 to 1.8 send them by default), and it answers
every 2xx with `config`. Modules 1.0 to 1.8 ignore the object: they read only named keys of an
answer.

## 5. Fingerprint and copies

The module compares the current fingerprint with the one stored at enrollment, before every run
(before any backoff, so a copy never waits for the original's retry schedule):

- **Equal**: push.
- **Only `base_url` changed**: Odoo rewrites `web.base.url` on every administrator login
  (unless `web.base.url.freeze` is set), so this is a first login from the real URL or an alias
  (a LAN IP, a second domain), not a copy. The module adopts the new fingerprint, keeps its
  secret and sends `instance.fingerprint_change = "base_url_changed"` on every push until one is
  acknowledged.
- **The database name, `database.uuid`, `ODOO_STAGE` or `neutralized` changed**: the database
  was copied (staging from production, a restore under another name, Odoo's duplicate which
  regenerates the uuid, a neutralized copy). Before any push, the module announces itself to
  `/enroll` with the secret it carries (`credential: "instance_secret"`,
  `reason: "fingerprint_changed"`, `changed`, `previous_instance_id`), without waiting for the
  original's backoff (its own failed announcements back off, section 7). The
  server mints a new secret for a new, proposed (pending) database; the copy stores it and the
  copied secret is gone. The secret of an IGNORED database gets `410` instead, whatever the copy
  announces: Ignore covers the copies too, and the copy holds as ignored (section 3). Until that succeeds the copy pushes nothing with the copied secret.
  Production keeps its own secret, so the two never report as one.
- **Neutralized copies** (Odoo.sh staging/dev, `odoo-bin neutralize`, neutralized duplicates):
  the module adds nothing to Odoo's neutralization, so the copy keeps the secret, the instance id
  and the fingerprint. Neutralization deactivates every cron, ours included (the cron record is
  `noupdate`, so an upgrade does not re-activate it), and the module never re-activates it by
  itself. The copy's settings screen says "This database is a neutralized copy: monitoring is
  off" with a "Turn it on" button that re-activates the push cron. The next run sees
  `neutralized` changed and announces the copy as above.

Server side, the "409 rule" decides what the module cannot see (two live places with the same
database name and uuid: a PostgreSQL-level copy on another server). The server stores, per
instance, the fingerprint and the identity of the last accepted push: `instance.hostname`,
`process.pid` and `process.started_at`. When a push carries a fingerprint different from the
stored one:

1. the server looks at the accepted pushes it has for the instance, up to the last 3, and
   adopts the change when EVERY one of them shares the current pusher's identity and
   `stream_id` (the same running server changed its URL):
   - 0 accepted pushes: adopt (nobody else used the token);
   - 1 or 2, all from the current pusher's identity and stream: adopt, so a fresh install
     whose administrator logs in during the first minutes (Odoo rewrites `web.base.url`) never
     becomes a false copy;
   - any mismatch in that window: rule 2.

   One matching push is not enough: a PostgreSQL-level copy with the same fingerprint (same
   name, uuid and URL) is accepted alongside production until its fingerprint differs, and it
   may well be the last pusher when its administrator logs in;
2. otherwise, **answer 409, whatever the time since the last accepted push**. The module that
   gets it announces itself with the token (`reason: "conflict"`), and the server always
   creates a new pending instance for it: a copy is proposed, never added. The server never
   adopts a new place on its own, even after a silence: a production database restored on a
   test server while production is down must not take over production's identity.

A move is never guessed. The administrator who knows a proposal is a move says so on the
proposal ("Replaces an existing database"); until then the two stay apart.

Consequence: a URL change seen with another identity (the first push after a restart that also
changed `web.base.url`, or from a second node) becomes a proposal too. The module cannot tell
those cases from a copy; the administrator's choice on the proposal resolves them.

`fingerprint_change` is informational (show "URL changed"); it never bypasses this rule. A copy
whose fingerprint and identity both equal the original's cannot be told apart by anyone: it is
treated as the same instance.

With several nodes (revision 5), rule 1 reads per node and then per database: "Multi-node
Odoo", "Rule 1 under several nodes" below.

### Multi-node Odoo (revision 5)

A node is one spool directory (section 8): one machine or container, one OS user, one
temporary directory, one PostgreSQL target. Several nodes share one database behind a load
balancer, or split the work (web replicas with `--max-cron-threads=0` and a cron container).

Up to revision 4 a stream is one spool directory, but the push runs from the shared scheduled
action, which Odoo hands to whichever cron worker locks it first (`FOR NO KEY UPDATE SKIP
LOCKED`). So a node is only seen when its cron worker wins the job, a node without cron
threads (a web replica) is never seen (its requests and logs read 0, not null), the gauges flip
between machines, and rule 1 sees two nodes as one interleaving place. Revision 5 fixes this
with a `node_id` on every push and a push from every node.

#### `node_id`

```
node_id = sha256("fivenines-node-v1\n" + machine_id + "\n" + hostname + "\n" + spool_dir)[:32]
```

- `machine_id`: `/etc/machine-id`, else `/var/lib/dbus/machine-id`, else empty.
- `hostname`: `socket.gethostname()` (the container id in Docker, the pod name in Kubernetes,
  unless set).
- `spool_dir`: the node's spool directory path for this database
  (`<tmp>/fivenines-<uid>/<db>-<hash8>`), which holds the OS user, the temporary directory, the
  database name and the PostgreSQL target. Two Odoo services on one machine with their own
  spool directories are two nodes, as they are two streams.
- An operator can name the node instead: `fivenines_node_name` in the Odoo config file, or the
  `FIVENINES_NODE_NAME` environment variable, replaces `machine_id` and `hostname` (still hashed
  with `spool_dir`). For the rare setup where two replicas share both (below).

Never personal data: a one-way hash, salted with the spool directory, so the same machine gives
a different `node_id` for each database and the server cannot link them. It adds nothing to
what a push already says (`instance.hostname` is sent as before, for rule 1). Every process of
a node derives the same value at start; nothing is stored.

What happens to the node and its stream:

| Event | Node | Stream |
|---|---|---|
| Odoo restart (service, `docker restart`, a worker recycled) | same | same (the spool and `state.json` stay) |
| Reboot of a VM or a server | same (machine-id and hostname stay) | same, or a new one when `/tmp` is wiped: it ends the old one at once |
| Docker container recreated (a new image, `compose up` after a pull) | new (the hostname is the new container id) and the old one ages out; same when the hostname is set (`hostname:`) | new (fresh `/tmp`) |
| Kubernetes container restart inside its pod (crash, liveness probe) | same (the pod name stays) | new (fresh writable layer): it ends the old one at once |
| Kubernetes pod replaced (rollout, eviction; a Deployment) | new (new pod name), the old one ages out; same for a StatefulSet pod (`odoo-0`) | new |
| Odoo.sh rebuild | new container: same node if Odoo.sh keeps the hostname, else a new node and the old one ages out (to be confirmed by the Odoo.sh test); both are handled | new |
| Two containers from one image with a baked machine-id | two nodes: their hostnames differ (container ids, pod names) | one each |
| Two replicas with the same machine-id AND the same hostname (a compose `hostname:` on a scaled service, host networking) | one `node_id` for two spools: a collision. The server detects it ("Streams per node"); the fix is `FIVENINES_NODE_NAME` per replica (`docs/install.md`), or distinct hostnames | one each |

A node ages out after 10 minutes without an accepted push: its stream ends and its gauges are
no longer current. "Stopped sending" stays per database: no push at all from any node.

#### The push model

Every node pushes its own spool, once a minute, whether or not its cron worker wins the shared
scheduled action:

- **One elected process per node and database.** In every Odoo process that counts for the
  database (prefork HTTP and cron workers, the threaded server; never the prefork master nor
  the gevent process, which serves long polling), a thread of the module tries every 10 s a
  non-blocking `flock` on `pusher.lock` in the node's spool directory. The holder keeps it for
  its life and pushes on a timer; the others only flush their counters, as today. Taken after
  the fork, so a worker never inherits it.
- **Database access.** The holder opens its own cursor on the process's registry, outside any
  request: it reads in one short transaction and commits BEFORE any network call, then records
  the answer in another short transaction (a slow Fivenines never holds a transaction open).
  It uses the process's connection pool; only a process that loaded the database (served it
  once) takes part, so a node that never served the database pushes nothing until it does.
  Outside any request nothing refreshes the process's caches, so before each run the thread
  calls `registry.check_signaling()` and reads `web.base.url` (and the other fingerprint
  parameters) with a direct SQL query, never through the ORM cache: a stale cache would push
  the old URL and fingerprint.
- **The scheduled action is kept**, one run per minute for the whole database: its run makes
  the node it runs on push a full push (the database blocks). It is also the fallback when a
  node's timer is not running.
- **Never two pushes per node per minute.** Both paths take `state.lock` (as today) and
  check, under it, when this node last pushed (`state.json`, on the monotonic clock, so a
  wall-clock step causes neither a burst nor a silence):
  - the timer pushes when the node's last push is 60 s old, or 90 s when the scheduled action
    itself sent that last push (the scheduled action keeps its node);
  - the scheduled action pushes a full push at once when the node's last push is 60 s old, or
    when the node's timer is not running (its pusher did not tick in the last 15 s: the
    fallback); otherwise it reads the database blocks and hands them to the node's next push (a
    file next to `state.json`), which goes out as full within 60 s with `database_read_at` set.
    Blocks
    handed more than 120 s before (on the node's monotonic clock) are dropped, never sent: that
    check is the guarantee of freshness (the server never compares `database_read_at`, on
    PostgreSQL's clock, with `sent_at`, on the node's).
  - "Send now" pushes at once (an administrator's click), and a node that stops cleanly sends
    its final push (below), whatever the pacing.
- **What the timer obeys.** The push job's `active` flag (neutralization or an administrator
  deactivating it stops the timers too), Pause (only the scheduled action sends the heartbeat),
  and the database's status: while pending, ignored, revoked, `copy_needs_key` or
  `enrollment_refused`, only the scheduled action talks to Fivenines, as in revision 4. A copy
  (fingerprint changed beyond `base_url`) is announced by the scheduled action's run; a node's
  timer pushes nothing meanwhile. Its own backoff (section 7) is per node. A `409` to a node
  push is answered at once, as today (the new secret is the database's, so every node uses it).
- **A SIGKILLed holder** (OOM killer, `limit_memory_hard`, a crash) leaves no lock behind: the
  kernel releases a `flock` with the process. The files stay (empty, harmless), a half-written
  temporary file is removed after 300 s (as today), and another process takes the lock at its
  next 10 s tick: the node's push is at most 70 s late. A push in flight either never reached
  Fivenines (the next one covers a longer window: nothing lost) or reached it without the
  answer being recorded (resent with the same stream and seq: dedup, `attempt`).

Per mode:

- **prefork**: the HTTP and cron workers take part; a recycled worker (`limit_request`, memory
  limits) releases the lock with its exit and another worker takes it. The push thread costs a
  worker a few milliseconds of CPU a minute (its `RLIMIT_CPU` is per process).
- **threaded** (`workers = 0`): one process; its thread pushes, the scheduled action runs in
  the same process and both share the pacing above.
- **gevent**: the long-polling process flushes its counters (every 2 s), the other processes
  push them.
- **Odoo.sh**: each container elects its own process, so whether Odoo.sh runs the scheduled
  actions in the HTTP workers' container only decides which node sends the full push.
- **a web-only container with no cron** (`--max-cron-threads=0`): its timer is its only push;
  the full push comes from the cron container.

So the server gets, per database and minute, one push per live node, one of which is full.
When no full push arrives for 5 minutes while node pushes keep arriving, the scheduled actions
of the database are not running (cron threads saturated or off, the job deactivated): the
server carries it on its existing not-reporting alert and reads the last `crons` block as stale,
never as fine.

#### A clean end

When a node stops cleanly, its pusher sends a last push flagged `final: true`, so the server
knows the node counted everything up to its end:

- **When.** On the holder's clean exit (its exit path: `atexit`), the holder first waits for
  the node's other counting processes to exit (their own exit flushes their last counters),
  then reads the spool and sends a node push with `final: true`. All of it is bounded at 7 s:
  the wait at most 5 s (an idle prefork worker sleeps in its 4 s beat before it sees the stop),
  the push the rest (the connection and read timeouts cut to fit). It never holds the shutdown
  past it: a push that does not fit is not sent.
- **Only when the node stops.** If another counting process of the node is still alive at
  the deadline, the node is not stopping (a recycled worker hands over) or not cleanly: the
  holder sends nothing and the next holder goes on with the same stream.
- **No database access.** Odoo closes its connections while it stops, so the final push uses
  what the holder's last run kept in memory (the secret, the instance id, the fingerprint and
  its components, the endpoint) and records its answer in `state.json` only. It is never sent
  while the database is pending, ignored, revoked, `copy_needs_key` or `enrollment_refused`,
  nor while paused.
- **How the holder gets the signal:**
  - **prefork**: the master's first SIGTERM is a graceful stop: it SIGKILLs the gevent process,
    then sends SIGINT to every HTTP and cron worker, whose loop ends after its current request;
    the worker then exits normally (`sys.exit`), which runs the exit path. A worker's own
    SIGTERM is the default action (instant death: no final push), and so is a second signal to
    the master (a forced stop).
  - **threaded**: SIGTERM ends the server's main loop (Odoo's handler), Odoo stops and the
    process exits normally, running the exit path. A second signal forces the exit
    (`os._exit`): no final push.
  - **gevent**: the long-polling process is never the holder; Odoo SIGKILLs it at the start of
    a graceful stop, so its counters since its last flush are not in the final push. It
    flushes every 2 s (the other processes every 10 s): it never holds the lock, so that is one
    small file write, and the loss is at most its last 2 s.
  - **A container stop** (Docker, Kubernetes) sends SIGTERM to Odoo, then SIGKILL after the
    grace period (10 s in Docker, 30 s in Kubernetes by default): the final push fits when
    Odoo's own stop leaves it 7 s.
- **What the server reads.** A node that ended with a final push (no later push of its stream)
  counted its windows whole up to the final push's `window.end`, except at most the gevent
  process's last 2 s. A node that ended without one
  (aged out, or a new stream on the node after a crash, a SIGKILL, a forced stop) is unproven
  for its last period: from its last accepted `window.end` to its end. A final push followed by
  another push of the same stream is a handover, not an end: the node goes on.

#### What the server keeps per node and per database

- **Per node** (keyed by `node_id`): the streams and their counters (`http`, `logs`), the
  gauges `process` and `system` (host and container CPU and memory, the filestore disk, the
  Odoo processes, `process.workers`), the `events`, the identity of rule 1. A node's
  `server_restart` compares with that node's last acknowledged identity (the module keeps one
  per node, in the database, written only on a restart).
- **Per database**: `crons`, `database` (PostgreSQL, size) and the instance's database fields,
  from the full push with the newest `database_read_at` (PostgreSQL's clock, one clock for every
  node; never `sent_at`, the nodes' clocks may differ). A revision 4 full push counts as read at
  its arrival. The server never stores an older read than the one it holds; their freshness is
  the module's (handed blocks are dropped past 120 s on the node's monotonic clock). They are
  gauges of one PostgreSQL: never summed, never keyed by node.
- **Totals and percentiles**: the database's requests and errors are the sum over its nodes;
  its p95 comes from the `latency_histogram`s summed over the nodes (same bounds on every node),
  never from averaging the nodes' percentiles.
- **Window-gated verdicts** (the 5xx share, the p95 threshold, the error spike) are given over
  the nodes that counted the window whole; a node that aged out or whose stream ended no longer
  holds a window open. A node that ended with a final push counted its last windows whole (but
  at most the gevent process's last 2 s); one
  that ended without is unproven for its last period ("A clean end").

#### Streams per node

- A stream is `(node_id, stream_id)`; dedup is on `(node_id, stream_id, seq)`. Baselines stay
  per node: each node's `state.json` holds its own acknowledged baselines, and the server keeps
  per stream the last accepted `seq` and `window.end`.
- **A new stream on a known node ends the old one at once**: an accepted push whose
  `stream_id` differs from the node's current stream (it carries `window.baseline_reset:
  true`) closes the old stream. Nothing more is expected from it: its windows are whole up to
  its last accepted `window.end` if that push was final, and unproven for its last period
  otherwise (whatever it did not send was lost with its spool). This
  shortens the pause after a reboot or a container restart to one push.
- **A collision**: an ended stream that pushes again on the same node means two spools share one
  `node_id` (above). The server accepts the push (its counters add up, as in revision 4), stamps
  the node as shared and stops ending streams on that node for 24 hours. What it shows is the
  server's choice; the fix is `FIVENINES_NODE_NAME` per replica (`docs/install.md`). Likewise one `stream_id` under two `node_id`s (a spool directory shared or
  copied between containers, see "Do not share a spool directory").
- **Upgrade**: a stream first seen without a `node_id` (revision 4) is adopted by the first
  node that pushes it with one: same stream, no reset, dedup continues.

#### Rule 1 under several nodes

Rule 1 stays per database: the fingerprint and its adoption are the database's. A push from
node N whose fingerprint F2 differs from the stored F1:

1. **N is the only live node** (no other node pushed in the last 10 minutes): revision 4's
   rule. The instance's last accepted pushes (up to 3, whichever node sent them) must all share
   N's identity (`instance.hostname`, `process.pid`, `process.started_at`) and stream: adopt;
   otherwise `409`. So N's own pushes are stable too, and a production that went silent (no
   longer live) but is among the last 3 still says another place used the token: a database
   restored elsewhere while production is down is proposed, never adopted on silence.
2. **Several live nodes**: convergence alone decides; the database must move as a whole.
   `web.base.url` is the database's, and every node computes the fingerprint on every run, so
   every real node pushes F2 within a minute or two. A PostgreSQL-level copy on another server
   is a new node of the same instance until its fingerprint differs: then it alone pushes F2.
   So the server:
   - adopts F2 once every node that was live when the first F2 push arrived has pushed F2 too
     (a node that ages out meanwhile no longer counts);
   - answers `409` to every F2 push from then on if any node pushes F1 more than 300 s after
     that first F2 push (two live places: the F2 side announces itself as a copy, and lands
     pending).
3. **While F2 is pending**, its pushes are acknowledged (`200`), but their counters count only
   once F2 is adopted, and never on a `409`: the server holds them aside. The module changes
   nothing for that (an acknowledged push moves its baseline, and the held counters are the
   server's). So a copy's pushes never count into production.
4. **A fleet wholly replaced on a new URL** (every node new: none of them pushed before the
   change, e.g. a redeploy that recreates every container under new hostnames and changes
   `web.base.url` at the same time) cannot be told from a copy: only a node the server saw
   before the change can carry it. It lands as a proposal (pending), never as an adoption. The
   customer accepts the proposal with "Replaces an existing database" (section 5), which moves
   it onto the original. Changing the URL before or after the redeploy, not with it, or keeping
   the nodes known (stable hostnames, `FIVENINES_NODE_NAME`), avoids the proposal.

A move is still never guessed: a production that changes its URL while a copy with the old
fingerprint lives is proposed, as in revision 4.

`fingerprint_change` is sent by the node whose run adopted the change (the others find the
stored fingerprint already equal). Revision 4 pushes (no `node_id`) count as one node, `null`,
whose identity is the push's, as in revision 4.

A copy detected by the module (database name, uuid, stage, neutralized) is per database too:
the first node's run announces it and stores the new secret in the database, and the other
nodes use it. Two nodes announcing at once get the same pending copy (section 3: the same copy
gets its token back).

#### Compatibility

- **A revision 4 push** (no `node_id`, no `push_kind`) is a full push of node `null`, handled
  exactly as today: streams by `(stream_id, seq)`, rule 1 as in section 5, the gauges of the
  last push.
- **A mixed fleet** (some nodes on a revision 5 module, some on revision 4, e.g. during a
  rolling upgrade, the module's code being per node): the revision 4 nodes push only when their
  cron worker wins, all as node `null`, with revision 4 behaviour among themselves; the revision
  5 nodes push as themselves. The database blocks come from the newest full push of either.
- **Nodes upgrading one by one**: a node keeps its spool and `state.json`, so its stream goes on
  with a `node_id` from its first revision 5 push (adopted, above). The server never needs
  every node upgraded.
- **The order**: the server vendors the revision 5 schemas and deploys first. A node push to a
  revision 4 server is refused (`422`: `crons`, `database` and the instance's database fields
  are required there), so the module is tagged after the server.

#### Limits

- At most **16 live nodes** per database. Past it, the server still accepts every push (a `4xx`
  would make the module back off and grow its windows forever): the 17th node and later are
  untracked. Their counters count into the database's totals, but they get no per-node gauges
  and no window-gated verdict waits for them. An untracked node becomes tracked when a tracked
  one ages out.
- The stream bound is per node: the live stream and the last ended one, so 32 at 16 nodes, plus
  up to 8 streams without a `node_id` (revision 4 modules). It no longer thrashes past a flat
  20.
- The rate limit is per secret (the server cannot read `node_id` before inflating the body):
  about 300 requests a minute, far above 16 nodes pushing once a minute. Past it, `429` with
  `Retry-After` (section 4).

#### Do not share a spool directory

Never point several containers at one spool directory (a volume mounted in each). A spool is
per node: `process_alive` checks pids, which differ per pid namespace, so the live workers of
the other containers would read as dead, their files would be deleted and their baselines
dropped, and every push would resend each worker's whole cumulative history. The server sees it
as one `stream_id` under several `node_id`s.

## 6. Security

- The enrollment key and the instance token travel only in the `Authorization` header, over
  HTTPS. They are never put in a URL, a payload, a log line or an error message. The module's
  tests check that neither appears in any log record nor in any payload.
  Exception outside the module's control: with `log_level = debug_sql`, Odoo itself logs every
  SQL statement with its values, including the `ir.config_parameter` row that holds the token.
- The token is stored in `ir.config_parameter` (`fivenines.instance_secret`), readable by
  administrators only. The settings screen never displays it.
- The server must not log the `Authorization` header (Rails `filter_parameters` does not cover
  headers; check the request logging).
- **Error messages and tracebacks are off by default** (revision 6): they can contain customer
  data (a partner name, an order reference, a value from a failed constraint). The push carries
  only groups and counts (`logs.messages = "off"`) until the Fivenines organization turns error
  messages on (section 4, "Error messages from Fivenines"); a database administrator can then turn
  them off again for one database ("Send error messages" in Settings). Credentials are masked in
  every message and traceback (section 4). While the organization's setting is off, the server
  drops any text it receives. The rest of the payload is message templates, cron names, URLs,
  counts and sizes.

## 7. Retry and backoff (module side)

The cron runs every minute and does not hang on a slow answer: one run makes at most four
requests (a copy's announcement, an enrollment with the key when that secret is refused, a push,
and an announcement after a 409), each with a 10 s timeout on the
connection and on every read (requests' timeout is per read, not a total deadline: a server
that trickles bytes can hold a run longer; on prefork servers `limit_time_real` still kills the
cron worker). It never raises (Odoo 18+ deactivates a cron that keeps failing), and each SQL
collector runs in a savepoint, so a failing query only nulls its block.

After a retryable failure (`404`, `5xx`, `400`/`413`/`422`, timeout, connection error):

| Consecutive failures | Next attempt |
|---|---|
| 1, 2, 3 | next minute |
| 4 | +2 min |
| 5 | +4 min |
| 6 | +8 min |
| 7 and more | +15 min (cap) |

Paused: one heartbeat every 15 minutes, whatever its answer (section 4).
`429` uses `Retry-After`; `402`/`403` wait 1 hour; `401` waits 24 hours; `202` (pending) waits
`retry_after` (default 15 min, 5 min to 6 h); `410` (ignored) stops; `409` announces the copy at
once. A copy announces itself without waiting for the original's backoff; a failed announcement
(`404`, `5xx`, timeout...) then follows this same bounded backoff, so copies do not call
`/enroll` every minute while Fivenines is down. A success resets the count. During the backoff the counters keep accumulating: nothing is lost
unless the Odoo processes die AND their spool files are wiped before the next successful push.

From revision 5 the backoff and the pacing are per node (`state.json`): each node's timer and
the scheduled action's run on that node share them (section 5, "The push model").

## 8. Module-side storage (for reference)

| Where | What |
|---|---|
| `ir.config_parameter` | `fivenines.enrollment_key` (if pasted in Settings, deleted once an enrollment succeeds), `fivenines.api_url`, `fivenines.paused`, `fivenines.error_messages_off` (the database's own switch), `fivenines.config_error_messages` (revision 6: `config.error_messages`, `on` / `off`, unset before any answer carried it), `fivenines.instance_secret`, `fivenines.instance_id`, `fivenines.endpoint` (the API URL that issued the secret), `fivenines.fingerprint` (hash + components), `fivenines.enrolled_at`, `fivenines.status` (`pending` / `ignored` with the server's name, `revoked`, `enrollment_refused`, `copy_needs_key`), `fivenines.server_identity` (last acknowledged master pid + start time; from revision 5 one per `node_id`, at most 16, written only on a restart). Written rarely: every write invalidates the ORM caches of all workers. On Odoo 20.0 they go through the typed `get_str`/`set_str` API. |
| `<tmp>/fivenines-<uid>/<db>-<hash8>/<pid>-<start>.json` | Cumulative counters of one Odoo process, flushed every 10 s (every 2 s in the gevent process, revision 5) and at exit (atomic rename). |
| same dir, `state.json` | Acknowledged baselines, `stream` and `seq`, backoff, a pending enrollment reason, a pending `fingerprint_change`, `paused_since` and `last_heartbeat_at` while paused, last result. `state.lock` serializes pushes (flock). Revision 5: the `attempt` of the current `seq`, when this node last pushed and whether the scheduled action sent it. |
| same dir, `pusher.lock` (revision 5) | The node's elected pusher holds a `flock` on it for its life (section 5, "The push model"). |
| same dir, the handed database blocks (revision 5) | The database blocks a scheduled action read for this node's next push, with their read time (PostgreSQL's clock) and the node's monotonic time of the handover; dropped past 120 s on the monotonic clock. |

Uninstalling the module (module 1.3+) removes every `fivenines.*` parameter (the secret,
instance id, fingerprint, status, endpoint, a key pasted in Settings, the switches), the Settings
form's stored copies of the key and this host's `state.json`: a reinstall starts clean, with a
first enrollment. Before 1.3 they stayed, and a reinstalled module pushed with the old secret.
A key saved in Settings on a `revoked` database (one Fivenines no longer knows, revoked or deleted
there) re-enrolls it at once (`reason: manual`); a key refused in turn is remembered as refused
until it changes.

`<hash8>` = sha1 of `db_host:db_port:dbname`, so two Odoo servers on one machine with the same
database name do not mix. `<pid>-<start>` keeps a dead process's last counters from being
overwritten by a new process that got the same pid (common in containers). A file is deleted
only once its process is dead (pid gone, or another start time) and its last counters were
acknowledged; a live worker keeps its file however long it has been idle.

## 9. Implementing the server side (checklist for the fivenines-server PR)

1. Routes `POST /odoo/v1/enroll` and `POST /odoo/v1/collect` (API host, JSON, gzip inflate, body
   cap after inflation).
2. A model for Odoo instances (or `Host` with a new `source`), belonging to an organization and
   to the `EnrollmentToken` that created it: `instance_id` (public string), `token` (unique,
   `SecureRandom.hex(32)`), `state` (`monitored`, `pending`, `ignored`), `revoked_at`,
   `disabled`, fingerprint hash + components, `previous_instance_id`, `urls`, `last_push_at`,
   `last_identity` (hostname, pid, started_at), `last_stream_id`, `last_seq`,
   `last_window_end`.
3. Enrollment: section 3 (key or a copy's secret; 201 / 202 / 410 / 401 / 402 / 403,
   `hosts_registered_count`, `last_used_at`, uptime monitors matched on `urls`).
4. Collect: authenticate by token (401), ignored (410), pending (202, store nothing), a
   paused heartbeat (`kind: "heartbeat"`: record it, 200, nothing else),
   subscription (402), 409 rule (section 5: never adopt another identity on silence alone),
   validate against the schema (422 with a short
   `message`), dedup by `(stream_id, seq)` (section 4), store, 200.
5. UI: list instances under the organization, Monitor / Ignore a pending one, "Replaces an
   existing database" on a proposal (section 5; never guessed), revoke one, show
   "copied from" via `previous_instance_id`, show `server_restart` as an event, not as a gap,
   show `last_message` / `last_traceback` per error group.
6. Contract tests: post the stub's fixtures (`tests/schemas`) and the payloads the module's
   tests produce.
7. Revision 5 (section 5, "Multi-node Odoo"): validate a `push_kind: "node"` body against
   `push_node.schema.json` and any other metrics push against `push_payload.schema.json`; key
   streams, dedup, `process`/`system` gauges, `events` and rule 1's identity by `node_id`
   (`null` for revision 4); the database blocks from the newest full push by arrival; a new
   stream on a known node ends the old one; a final push ends a node whole; collisions; rule 1
   (one live node: per node; several: convergence, pending counters held); the resend rule by
   `attempt`; the database blocks ordered by `database_read_at`; "scheduled actions not
   running" after 5 minutes without a full push, on the not-reporting alert; 16 tracked nodes
   and a stream bound per node; the rate limit per secret.
8. Revision 6 (section 4, "Error messages from Fivenines"): one error messages setting per
   organization, off by default, and a per-database override; the effective value as
   `config: {"error_messages": <bool>}` in every 2xx answer of
   `/enroll` and `/collect`; while it is off, drop any `last_message` / `last_traceback` received.

## 10. The stub

```sh
python3 fivenines_monitoring/tests/stub_server.py --port 8899 \
    --enrollment-key "$(openssl rand -hex 32)" --log-file /tmp/pushes.jsonl
```

It implements sections 3 to 5 (including the 409 rule, copies announced with a secret, pending
and ignored; revision 5: node pushes validated against `push_node.schema.json`, rule 1 under
several nodes with its held pushes, `converge_after` in its state), validates the bodies against
the schemas (422 on drift), and offers test-only
endpoints on loopback: `GET /_stub/state`, `POST /_stub/revoke {"instance_id"}`,
`POST /_stub/revoke_key {"key"}`, `POST /_stub/fail {"status", "count", "path", "retry_after"}`,
`POST /_stub/accept {"instance_id"}` (Monitor a pending database),
`POST /_stub/ignore {"instance_id"}` (Ignore it), `POST /_stub/disable {"instance_id",
"disabled"}` (403 on its pushes and on `/enroll` with its secret), `POST /_stub/policy {"new", "retry_after"}`
(new databases start `monitored` or `pending`; the pending check interval),
`POST /_stub/reset`. It records paused heartbeats in `heartbeats` (`paused_at` on the instance).
Revision 6: `POST /_stub/policy {"error_messages": true|false|null}` sets the
`config.error_messages` it sends with every 2xx answer (`null`, the default: no `config`, like a
server before revision 6).

Example bodies, valid against the schemas and kept so by the module's tests, live in
`fivenines_monitoring/tests/schemas/examples/`: the server vendors them byte-identical.

## 11. Revisions

- **v1, revision 2** (fivenines_odoo #3-#7, before any server shipped, so `schema_version` stays
  `1`): Odoo 20.0 (access log from `odoo.http.server`); the key is used once and not kept; copies
  announce themselves with the copied secret (`credential`, `changed`, the `neutralized`
  component; `neutralize.sql` and the `neutralized_copy` reason are gone, neutralization is
  respected and "Turn it on" is one click); pending (`202`) and ignored (`410`) on both
  endpoints; `instance.urls`; error messages and tracebacks by default with `logs.messages`,
  credentials always masked; a 409 is answered with a copy announcement; the 409 rule never
  adopts another place on silence (rule 3 removed): it proposes it, and a move is never
  guessed; failed copy announcements back off; rule 1 adopts only from a place stable over the
  accepted pushes it has (up to 3); a paused heartbeat (`kind: "heartbeat"`) every 15 minutes;
  canonical example bodies next to the schemas; a key enrollment of a copy (`fingerprint_changed`
  or `conflict`) is always pending; every string is valid Unicode (lone surrogates replaced by
  U+FFFD, 400 otherwise); `/enroll` answers 409 to an accepted copy announcing itself again and
  401/403 when the secret's own database is revoked/disabled; a heartbeat from other copy
  components is answered 200 but not recorded.
- **v1, revision 3** (module 1.2, fivenines_odoo #16; additive, `schema_version` stays `1`):
  `crons.jobs` carries every active scheduled action (the module's own job excluded) with its
  state, `ok` added, attention jobs first, at most 300; `crons.jobs_complete: true` says it is the
  full set (absent from modules 1.0 and 1.1, which send the attention subset). Canonical example
  changed: `push_full.json` (`crons.jobs` holds the two scheduled actions of a fresh database,
  `jobs_complete` added). Also (fivenines_odoo #13): an ignored database's secret gets `410`
  on `/enroll` whatever it announces, and nothing opens; a copy of an ignored database then
  holds as ignored.
- **v1, revision 4** (module 1.3, fivenines_odoo #20; no wire change): uninstalling wipes the
  module's parameters, its stored key and the host's `state.json` (section 8); a key saved on a
  `revoked` database re-enrolls (`manual`).
- **v1, revision 5** (module 1.6, multi-node, fivenines_odoo #22, fivenines_server #2631; additive,
  `schema_version` stays `1`): every push names its node (`node_id`); every node pushes its own
  spool once a minute from one elected process (a node push, `push_kind: "node"`,
  `push_node.schema.json`, without the database blocks), and the scheduled action's push is the
  full push (`push_kind: "full"`, `database_read_at`) that carries them; `attempt` on every push
  (a resend's new counters no longer depend on the clocks); streams, gauges, events and rule 1
  per node, the database blocks per database, ordered by `database_read_at` (PostgreSQL's
  clock); a new stream on a known node ends the old one; a node that stops cleanly sends a final
  push (`final: true`), whole but at most the gevent process's last 2 s (it flushes every 2 s); with several live nodes rule 1 adopts a URL change only when the
  database moves as a whole, and holds the pending pushes' counters; at most 16 tracked nodes;
  the rate limit per secret; never a spool directory shared across containers. New canonical examples: `push_rev5_full.json` and
  `push_rev5_node.json`; the earlier ones are unchanged (a revision 4 push stays valid).
- **v1, revision 6** (module 1.9, the founder's decision of 2026-12-07; additive, no schema
  change, `schema_version` stays `1`): error messages are the organization's choice. One
  setting for the whole Fivenines organization, off by default (and a per-database override
  in Fivenines), sent as the effective `config: {"error_messages": <bool>}` with every 2xx
  answer of `/enroll` and `/collect`, the `config` object reserved since revision 2 (section 4,
  "Error messages from Fivenines"); the module sends `last_message` / `last_traceback` only
  while it allows them and the database's own switch is on (on by default once allowed), none
  before any answer carried it, and locks the switch in Settings meanwhile; the server drops the
  texts while the value is off. Modules 1.0 to 1.8 ignore the field and send texts by
  default.
