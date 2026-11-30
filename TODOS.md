# TODOS

## Server contract (fivenines-server PR)

### 409 rule: same place after a restart or across nodes

**What:** Recognise "the same place" by more than (hostname, master pid, started_at) when a fingerprint changes.

**Why:** Since the 409 rule never adopts another identity (revision 2, "a copy is proposed, never added"), a URL change in the first push after a restart, or seen from a second node (web + dedicated cron node), gets a 409 and becomes a proposal: the administrator picks "Replaces an existing database" (a move is never guessed), and the data has a gap.

**Context:** docs/api-contract.md section 5, rule 1. Proof of continuity must not travel with a database copy: `events[].server_restart.previous` and `base_url_changed` do (they come from the database), so they cannot adopt. A candidate: the push's `stream_id` equals the last accepted one (it lives in the host-local `state.json`, not in the database, so it survives a process restart but not a restore elsewhere; not a VM snapshot either). The stub (`tests/stub_server.py`, collect) implements the current rule.

**Effort:** S
**Priority:** P2
**Depends on:** the server PR

### Two live places with the same fingerprint

**What:** Detect a PostgreSQL-level copy that pushes the same fingerprint (same name, uuid and URL) from another server.

**Why:** Both streams are accepted on one instance (dedup is per `stream_id`), so their counters add up. The contract says the server tells copies apart; for this case it does not.

The takeover through rule 1 is closed (lead decision): a URL change is adopted only from the same identity and stream over the last 3 accepted pushes (`test_same_fingerprint_copy_pushing_last_cannot_take_production`). The interleaving itself remains.

**Context:** answer 409 (or flag) when the fingerprint is equal but identity and `stream_id` differ from the last accepted push within 15 minutes. Conflicts with the multi-node limitation below (two nodes look exactly like this), so it needs node awareness first.

**Effort:** S
**Priority:** P2
**Depends on:** the server PR

### Node-aware multi-node Odoo

**What:** Model several Odoo nodes sharing one database: send a stable `node_id` (e.g. `/etc/machine-id` hashed with the database name, or a random id kept in the host-local `state.json`) with each push, key `system`/`process` gauges and streams by node on the server, and apply rule 1's stability per node.

**Why:** Up to contract revision 4 pushes alternate between nodes, gauges flip between machines and every URL change becomes a proposal.

**Status:** contract revision 5 merged (#26); the module implements it (#22, not released: the release waits for the server's revision 5 deploy).

**Context:** module: one field in the payload and the schema (cheap); server: per-node gauges and the per-node rule 1 (the real work). Each node's cron run only sees its own spool, so per-node counters already come apart by `stream_id`.

**Effort:** M (server), S (module)
**Priority:** P3
**Depends on:** the server PR

## Module: enrollment and state

### Keep previous_instance_id across a second Re-enroll

**What:** Re-enroll takes `previous_instance_id` only from `fivenines.instance_id`. Copies and 409s now keep the instance id until a new enrollment succeeds (#7), but a Re-enroll whose enrollment failed, followed by a second Re-enroll, has already forgotten it.

**Why:** The link to the old instance is lost (contract section 3 says it is kept until an enrollment succeeds).

**Context:** `models/fivenines_monitor.py` `_fn_run_locked` reenroll branch: `previous = params.get(P_INSTANCE) or (state.get('pending_enroll') or {}).get('previous_instance_id')`.

**Effort:** S
**Priority:** P2
**Depends on:** None

### Pending enrollment and backoff are per host

**What:** `pending_enroll` and `next_attempt_at` live in the host-local `state.json`, while the secret is per database.

**Why:** On several nodes, or a staging host refreshed nightly under the same name, a stale or missing state changes the enrollment reason. (Copies no longer depend on it: they are detected from the fingerprint stored in the database, #7.)

**Context:** store `pending_enroll` in `ir.config_parameter` (written rarely), or drop it when the database has neither secret nor fingerprint.

**Effort:** S
**Priority:** P3
**Depends on:** None

### Settings: say when the API URL field is ignored

**What:** With a key from odoo.conf/env, the Settings API URL is not used (enrollment goes to the server-wide URL; a secret goes to the URL that issued it, `fivenines.endpoint`). The field gives no hint.

**Why:** An administrator may change a field that has no effect.

**Context:** `views/res_config_settings_views.xml`, `models/res_config_settings.py`.

**Effort:** S
**Priority:** P4
**Depends on:** None

### Counters dropped during a revoked hold

**What:** While revoked (24 h retry), dead workers' spool files are swept; a healed push then claims the whole window with `baseline_reset: false`.

**Why:** Silent under-counting after a server-side 401 mistake.

**Context:** do not sweep while a secret is kept, or set `baseline_reset` on the first push after the hold. Also: a new `stream` created on an upgraded `state.json` does not restart `seq` at 1 (`_fn_build_payload`).

**Effort:** S
**Priority:** P3
**Depends on:** None

## Module: log masking (privacy)

### Masking is a deny-list

**What:** Pre-formatted messages are masked by patterns; some shapes pass: an apostrophe in prose pairs with a value's opening quote ("Can't find partner 'John Smith'"), psycopg2 "Failing row contains (...)", unquoted names, a message with args whose template was partly pre-formatted (f-string + %s).

**Why:** Error messages are now sent by default (#6), so this only matters with "Send error messages" off, where the module still promises to send templates only; these are common Odoo error shapes.

**Context:** `lib/collector.py` `_MASKS`, `log_fingerprint`. Options: mask every template (also with args); mask parenthesized lists; send only logger/location/exception type when there is no lazy template. Long messages (> 2000 chars) keep only the text before the first quote (decision D8): safe, but less diagnostic, and a root cause can split into two fingerprints around 2000 chars.

**Effort:** M
**Priority:** P2
**Depends on:** None

### Review notes on revision 2 (below the blocking floor)

**What:** From the PR #2 review of 41e9fb2..HEAD, not fixed:
- `lib/collector.py` `_masked_bounded`: when the last limit+4608 chars of a traceback hold no newline in the margin, the window opens at the first whitespace; if that whitespace sits between a secret's name and its value (`password: value`) and masks then shrink the window, the value can reach the output unmasked. Predates the range.
- `lib/collector.py` masks: a DSN password containing an unencoded `@` or `/` is only partly masked.
- Odoo 20: a failure while sending a response body is logged on `odoo.http.server` at ERROR; that request is not counted in `http`, it becomes an error group.
- `fivenines.endpoint` pinning: an operator who moves `fivenines_api_url` (migration, region) only reaches enrolled databases through a per-database Re-enroll.
- Error samples are built even when "Send error messages" is off (they reach spool files, not the payload).
- Settings: the "Turn it on" button is always visible (founder wording); `_fn_status` returns an unused `messages` key.
- A status written before revision 2 (no `copy_key`) on a copy: the copy announces once more, then is held.

**Why:** Each is a real but narrow edge; none fails a test, breaks production or loses data in the intended case.

**Context:** review log of PR #2 (pass 1, pass 2, fix-check).

**Effort:** S each
**Priority:** P3
**Depends on:** None

### Codex outside review of the whole module (2026-11-29): not fixed

**What:** Findings of the Codex adversarial and structured passes (against the first commit) left for later; the blocking ones were fixed in the same PR.
- `lib/client.py`: `timeout=10` is per read, not a total deadline, and the response body is not bounded: a trickling or huge answer holds the cron and the spool lock.
- Spool: dead-process files are kept through every retryable failure; a long outage with worker churn has no quota (each file can hold ~1 MB of error samples).
- Lost acknowledgement: a retried `(stream_id, seq)` is rebuilt with more counters; a server that drops a duplicate's counters (allowed by the contract) loses the difference, and the stub does not dedup. Needs an immutable outstanding payload or a counter-replacement rule in the contract.
- Enrollment has no idempotency key: a lost answer creates another instance on retry.
- Baselines (enrollment, unpause) read other workers' files, which lag up to 10 s: a few counts from before the baseline can be sent after it.
- SQL collectors have no `statement_timeout` / `lock_timeout`.
- `install.sh`: the module swap is not atomic when `/opt/odoo-addons` is its own mount, and concurrent runs are not locked (a failed move now restores the previous copy).
- `lib/system.py`: limits imposed by an ancestor cgroup (a systemd slice) are not read.
- Uninstalling unregisters the database only in the process that runs it; other workers keep collecting until they restart.
- Masking: an unquoted value stops at `;` (`password=abc;rest` keeps `rest`), a deny-list limit.

**Why:** Each is real but outside the intended case or needs a design decision (contract).

**Context:** PR "Codex outside review findings; an ignored secret gets 410 (#13)".

**Effort:** S to M each
**Priority:** P2 (deadline, spool quota, lost ack), P3 (the rest)
**Depends on:** the server for the lost-ack and enrollment-idempotency items

## Module: settings UX

### Notification and status wording

**What:** The "revoked" toast still says "revoked" as a certainty; a timeout shows "Fivenines answered: retry"; the conflict toast says "another place"; `fivenines_last_error` still shows the server's message text.

**Why:** Admins get misleading or unclear messages; the last-error field echoes text from a possibly non-Fivenines URL.

**Context:** `models/res_config_settings.py` `_fivenines_notify`, `_compute_fivenines_status`.

**Effort:** S
**Priority:** P3
**Depends on:** None

## Tests

### Test gaps from the review

**What:** Assert the URL/query/quote/hex masks and the exact output of the no-quote cut branch; test `_register_hook`'s prefork-master detection; make the collector_errors assertion ignore `system.*` entries; a self-test for the `tools/run_tests.sh` gate; run `tools/e2e_local.py` in CI; record red-first proof for the pass-1 regression tests.

**Why:** These paths are covered only partly or by end-to-end runs.

**Context:** `tests/test_lib.py`, `tests/test_push.py`, `.github/workflows/ci.yml`.

**Effort:** M
**Priority:** P3
**Depends on:** None

## Performance

### Bounded but measurable per-record cost; slow endpoints

**What:** Masking a 2000-char pathological message still costs ~20 ms under the handler lock; requests' 10 s timeout is per read (no total deadline); `pg_database_size` runs every minute.

**Why:** Only matters under error floods, a trickling server, or very large databases on slow storage.

**Context:** `lib/collector.py` `mask_values`, `lib/client.py` `_post`, `_fn_collect_database`.

**Effort:** S
**Priority:** P4
**Depends on:** None

## Odoo.sh

### Verify on a real Odoo.sh project

**What:** Minimum cron interval and lateness under load, outbound HTTPS from the cron, readable cgroup files, the `ODOO_STAGE` variable name, whether staging databases are neutralized, and staging/dev cadence.

**Why:** Open questions of issue #1 that need an Odoo.sh project.

**Context:** the module's payload reports what is needed (`window.seconds`, `system.cgroup`, `instance.odoo_stage`, `last_error`).

**Effort:** M
**Priority:** P2
**Depends on:** an Odoo.sh project with admin rights

## Completed

- A failing copy announcement retried every minute: its own failures now follow the bounded backoff (`state.json` `backoff_fingerprint`), test `test_failed_copy_announcement_backs_off`. (PR #2, lead review)

- Server-wide key moved the push URL of existing enrollments: a secret is now sent to the API URL that issued it (`fivenines.endpoint`). (fivenines_odoo #7)
- Neutralized copies: `neutralize.sql` is gone; a neutralized copy keeps its secret, stays off until "Turn it on" and announces itself with the copied secret. (fivenines_odoo #7)
