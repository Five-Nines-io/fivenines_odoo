# Fivenines Monitoring for Odoo

`fivenines_monitoring` brings the equivalent of the Odoo.sh "Monitor" tab to any Odoo 16, 17, 18,
19 or 20, Community or Enterprise, Odoo.sh or self-hosted. Add the module, paste a Fivenines
enrollment key, done: every minute the instance pushes its own metrics to Fivenines over HTTPS.
Nothing to open on the firewall, no agent to run.

- **Requests**: requests per minute by status class, p50 / p95 / p99 latency, SQL queries and
  SQL time per request. Each database counts only its own requests, even on a multi-database
  server.
- **Errors**: ERROR and CRITICAL counts, grouped by fingerprint (logger, message template,
  exception type and origin). The latest message and traceback of each group can contain
  business data (a partner name, an order reference), so they are **off by default**: your
  Fivenines organization turns them on (one setting for the whole organization), and each
  database can then turn them off with "Send error messages" in Settings. Credentials are masked
  in them either way.
- **Scheduled actions**: every active scheduled action with its state (ok, late, stuck, running
  and, Odoo 18+, failing), the ones to look at first.
- **Database**: size, connections by state, longest transaction, server connection usage.
- **System**: CPU, memory, disk, Odoo processes, with the real container limits from cgroup
  v1/v2 when there are some.
- **Restarts**: a new master process or a changed worker set is reported as an event, not a gap.

Design and open questions: issue #1. The wire format is in [docs/api-contract.md](docs/api-contract.md).

## Install

### Self-hosted, official Debian/Ubuntu package: one command

On a server running Odoo from the official package (`/etc/odoo/odoo.conf`, service `odoo`):

```sh
curl -fsSL https://github.com/Five-Nines-io/fivenines_odoo/releases/latest/download/install.sh | sudo bash
```

It downloads the latest release zip (checked against the release's `SHA256SUMS`), puts the module
in `/opt/odoo-addons` (replacing an older copy), adds `/opt/odoo-addons` to `addons_path` if it
is missing (after a backup of `odoo.conf`, next to it), and checks that the Odoo service user can
read it. It **never restarts Odoo**: it prints the restart command and the steps to do in Odoo:

1. `sudo systemctl restart odoo`, when it suits you.
2. In Odoo, as an administrator: activate the developer mode (Settings, at the bottom, or `?debug=1`
   in the URL); Apps > Update Apps List; search "Fivenines" and Activate (the module is listed under
   the default "Apps" filter since 1.1).
3. Settings > Fivenines Monitoring: paste the enrollment key, Save. The first run (within a minute)
   enrolls the instance. "Send now" pushes immediately. The key is used once: after the enrollment
   it is deleted from the database, and the instance keeps only its own secret.
4. If your organization approves new databases, the settings screen says "Waiting for approval in
   Fivenines as <name>" until someone clicks Monitor (or Ignore) in Fivenines.

Add `-s -- --dry-run` after `bash` to see what it would do without changing anything. On an
official Docker container it tells you which host directory is mounted on `/mnt/extra-addons` and
changes nothing; on any other installation it stops with instructions and changes nothing.
Details and options: [docs/install.md](docs/install.md).

### Self-hosted, by hand (Docker, source, other packaging)

One zip serves every Odoo version, 16 to 20:
[fivenines_monitoring.zip](https://github.com/Five-Nines-io/fivenines_odoo/releases/latest/download/fivenines_monitoring.zip)
(the latest release; each release also carries `fivenines_monitoring-<version>.zip`, `install.sh`
and `SHA256SUMS`).

1. Unpack the zip into an addons directory (it holds one `fivenines_monitoring/` directory) and make
   sure that directory is in `addons_path` in the Odoo configuration file. For example:
   `sudo mkdir -p /opt/odoo-addons && sudo python3 -m zipfile -e fivenines_monitoring.zip
   /opt/odoo-addons`, then `addons_path = <your current value>,/opt/odoo-addons`. With the official
   Docker image, use the host directory mounted on `/mnt/extra-addons`.
2. Restart Odoo, then steps 2 to 4 above.

Why not Odoo's "Import Module" button (Apps > Import Module)? It comes from `base_import_module`,
which only imports data modules (views, data, translations): it refuses any module that has Python
code, and this module is mostly Python (the collector, the scheduled push).

### Odoo.sh

From the Odoo Apps store: open
[apps.odoo.com/apps/modules/fivenines_monitoring](https://apps.odoo.com/apps/modules/fivenines_monitoring)
(this address serves the store's latest series; pick your Odoo version on the page) and click
"Deploy on Odoo.sh", then choose your project and branch. Install the module and paste the key in
each branch (production, staging, development) you want to monitor. See "Odoo.sh notes" below.

Or, as a fallback, add this repository as a Git submodule of your Odoo.sh repository, pinned to a
release tag (the same tree works on every Odoo version, so the tag does not depend on your
branch's version):

```sh
git submodule add https://github.com/Five-Nines-io/fivenines_odoo.git fivenines_odoo
git -C fivenines_odoo checkout v1.7        # the latest release tag (see the Releases page)
git add .gitmodules fivenines_odoo && git commit -m "Add Fivenines Monitoring" && git push
```

Odoo.sh adds the submodule to the addons path. To upgrade, check out the newer tag in the
submodule, commit and push; Odoo.sh updates the module.

### Upgrading

On the official package, run the same `install.sh` command again: it replaces the module files and
prints the next steps. Otherwise replace the `fivenines_monitoring` directory with the one from the
newer zip (or move the Odoo.sh submodule to the newer tag). Then restart Odoo and upgrade the module
in each database: in developer mode, Apps > Fivenines Monitoring > Upgrade, or
`odoo-bin -u fivenines_monitoring -d <database> --stop-after-init` while the service is stopped.

## Configuration

| What | Settings screen (per database) | Odoo config file `[options]` (server-wide) | Environment |
|---|---|---|---|
| Enrollment key | "Fivenines enrollment key" | `fivenines_enrollment_key` | `FIVENINES_ENROLLMENT_KEY` |
| API URL (default `https://api.fivenines.io`) | "Fivenines API URL" (developer mode) | `fivenines_api_url` | `FIVENINES_API_URL` |
| Pause this database (Fivenines then shows it as Paused: a heartbeat every 15 min, no metrics) | "Pause monitoring" | - | - |
| Send error messages and tracebacks (off until your Fivenines organization turns them on; then on by default) | "Send error messages" (read-only while your organization has not turned them on) | - | - |
| Allow plain `http://` API URLs (testing only) | - | `fivenines_allow_insecure_http = True` | `FIVENINES_ALLOW_INSECURE_HTTP` |
| Keep counting requests with `log_level = warn` (default on) | - | `fivenines_capture_quiet_werkzeug` | `FIVENINES_CAPTURE_QUIET_WERKZEUG` |
| Spool directory (default `<tmp>/fivenines-<uid>`) | - | `fivenines_spool_dir` | `FIVENINES_SPOOL_DIR` |
| Name of this node (replicas sharing machine-id AND hostname) | - | `fivenines_node_name` | `FIVENINES_NODE_NAME` |
| Each node pushes its own figures (default on; off: the scheduled action's push only) | - | `fivenines_node_push` | `FIVENINES_NODE_PUSH` |

The most specific value wins: Settings, then the config file, then the environment. A key in
the config file or the environment ships with your deployment and enrolls every database that has
the module installed (use "Pause monitoring" to exclude one). A server-wide key always goes to
the server-wide API URL (config file, environment or default), never to a URL set in one
database's Settings. Odoo 19 prints one "unknown option" warning per `fivenines_*` option at
startup: it is harmless, Odoo keeps the value.

## How it works

- A logging handler in every Odoo process counts the HTTP access lines (status code, SQL count,
  SQL time, other time: the `werkzeug` lines with Odoo's `perf_info` up to Odoo 19, the
  `odoo.http.server` lines of Odoo 20's own HTTP server) and the WARNING/ERROR/CRITICAL
  records, per database (`threading.current_thread().dbname`).
- Each process flushes its cumulative counters every 10 s to
  `<tmp>/fivenines-<uid>/<db>-<hash>/<pid>-<start>.json` (atomic rename).
- A scheduled action ("Fivenines: push metrics", every minute) sums the files, subtracts what
  Fivenines already acknowledged, adds crons, database and system gauges, and pushes. Files of
  dead processes are removed after their last counters were delivered. When Fivenines cannot be
  reached nothing is lost: the next push covers the longer window. Retries back off up to 15 min.
- The enrollment key is exchanged once for a per-instance secret, stored in
  `ir.config_parameter` (administrators only); a key pasted in Settings is then deleted. Every
  push also sends the URLs the database knows (`web.base.url` and the website domains), so
  Fivenines can match existing uptime monitors.
- A fingerprint of where the database runs (name, `database.uuid`, `web.base.url`, Odoo.sh
  stage, neutralized or not) is checked on every run. A copy (another name or uuid, another
  stage, a neutralized copy) announces itself to Fivenines with the secret it copied, and gets a
  new secret for a new database, proposed for approval: it never reports as the original. A
  `web.base.url` change alone (Odoo rewrites it on admin logins) is reported to Fivenines, which
  tells a second live copy apart.
- Odoo's neutralization (Odoo.sh staging, `odoo-bin neutralize`) is respected: it turns the
  push off and the module never turns it back on by itself. The copy's settings screen says
  "This database is a neutralized copy: monitoring is off", and one click on "Turn it on"
  starts it; the copy then announces itself as above.
- Waiting for approval, the module keeps its secret, sends nothing that would pile up and checks
  again every 15 minutes (or what Fivenines asks). "Ignored" in Fivenines is final: the module
  stops, and "Re-enroll" with a key proposes the database again.
- A refused secret (HTTP 401, e.g. revoked in Fivenines) stops the pushes; the module retries
  once a day and never re-enrolls on its own. "Re-enroll" in Settings (with a key) starts over.
- Secrets travel only in the `Authorization` header, over HTTPS, and are never logged.

## Odoo.sh notes

- Per the Odoo.sh FAQ (quoted in issue #1), scheduled actions on staging and development branches
  run only a few times a day, and Odoo's neutralization deactivates every scheduled action of a
  neutralized copy. Monitoring of staging/dev is best-effort. The production cadence and
  lateness under load are not verified on Odoo.sh yet.
- Each branch is its own database with its own fingerprint (`ODOO_STAGE` and the database name
  differ), so production and its copies never mix.

## Limitations

- Several Odoo servers sharing one database (behind a load balancer, or web replicas with a
  cron container): each node (machine or container) pushes its own figures once a minute,
  named by a `node_id`, from one elected process, and the scheduled action's push carries the
  database's own (contract section 5, "Multi-node Odoo"). Two replicas that share the machine-id
  AND the hostname need `FIVENINES_NODE_NAME` (docs/install.md). Never share the spool directory
  between containers. `FIVENINES_NODE_PUSH=0` (or `fivenines_node_push = False`) turns the
  nodes' own pushes off: the scheduled action's push alone, as before revision 5.
- With `log_level = debug_sql` Odoo itself logs every SQL statement with its values, including
  the row that stores the secret. Do not run production at that level.
- Once your Fivenines organization turns error messages on, messages and tracebacks are sent as
  logged (bounded: 2000 and 8000 characters) unless "Send error messages" is off for the
  database. Credentials in them (passwords and tokens in URLs, DSNs,
  `Authorization` headers, `password=`/`api_key:` pairs, bearer tokens, JWTs, long hex keys) are
  masked by patterns, which cannot recognize a secret in every shape (free text, an unnamed
  value).

## Development

```sh
# tests (Odoo test framework), e.g. Odoo 19 from source
odoo-bin -d fn_test -i fivenines_monitoring --test-tags=/fivenines_monitoring --stop-after-init \
  --addons-path=<odoo>/addons,<this repo>

# the stub server of the Fivenines API
python3 fivenines_monitoring/tests/stub_server.py --port 8899 --enrollment-key <64 hex chars>

# end-to-end on a real server: workers=0, workers=2 with two databases, a copied database
python3 tools/e2e_local.py --odoo-bin <odoo>/odoo-bin --python <venv>/bin/python \
  --addons-path <odoo>/addons --db-user $USER
```

CI (`.github/workflows/ci.yml`) runs the tests on Odoo 16, 17, 18, 19 and 20 with the official Docker
images and PostgreSQL 16, and checks on each that the release zip installs and upgrades
(`tools/build_zip.sh`, `tools/check_release_zip.sh`), also from and to the Odoo Apps store's
`<serie>.x.y` versions.

### Releasing

The manifest `version` is serie-free and in two parts, `x.y` (see the comment in
`__manifest__.py`): Odoo adds its own serie at load time (`17.0.1.0`), a serie-prefixed version
would be refused by the other series, and Odoo 16 never runs the migrations of a three-part
`x.y.z`. A release bumps `y` (migrations, if any, go in `fivenines_monitoring/migrations/x.y/`):

1. Set `'version': 'x.y'` in `fivenines_monitoring/__manifest__.py`, merge to `main`.
2. Tag and push: `git tag vx.y && git push origin vx.y`. The `Release` workflow
   (`.github/workflows/release.yml`) builds the zip, checks it on 16.0 to 20.0, and publishes the
   GitHub release marked latest, so the link above serves it at once. It then moves the Odoo
   Apps store branches `16.0` to `20.0` to the tag (one version-only commit per series, a
   fast-forward; see [docs/apps-store.md](docs/apps-store.md)).
3. Bump fivenines_server's `Odoo::ModuleRelease::TAG` (`app/services/odoo/module_release.rb`) to
   the new tag, with its spec (`spec/services/odoo/module_release_spec.rb`): the add flow's
   Odoo.sh submodule fallback is pinned to it.

To check a zip locally: `tools/build_zip.sh HEAD dist`, then
`tools/check_release_zip.sh dist/fivenines_monitoring.zip <new database> <python> <odoo-bin>
--db_host=localhost --db_user=$USER --addons-path-prefix=<odoo>/addons`.

## License

LGPL-3. See `LICENSE`.
