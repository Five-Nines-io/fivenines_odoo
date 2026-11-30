# Installing on a self-hosted Odoo: `install.sh`

`install.sh` is attached to every release. On a server running Odoo from the official
Debian/Ubuntu package, one command installs or upgrades the module:

```sh
curl -fsSL https://github.com/Five-Nines-io/fivenines_odoo/releases/latest/download/install.sh | sudo bash
```

It works on Odoo 16 to 20 (the release zip is the same for every version) and is checked in CI
against the official package of each of them (`tools/check_install_debian.sh`).

## What it does

It first finds out what kind of Odoo runs on the machine:

| Found | What the script does |
|---|---|
| The official Debian/Ubuntu package: `/etc/odoo/odoo.conf` and the `odoo` package (or the `odoo` systemd service) | Installs the module (below). |
| The official Docker image: `docker ps` shows a container from an `odoo` image | Prints, for each container, the host directory mounted on `/mnt/extra-addons` and the commands to put the module there. **Changes nothing.** |
| The inside of an official Docker container (its `addons_path` holds `/mnt/extra-addons`) | Says to run it on the Docker host instead. **Changes nothing.** |
| Anything else (source install, other packaging) | Stops with the manual steps. **Changes nothing.** |

On the official package:

1. Downloads `fivenines_monitoring.zip` from the latest release and checks it against the
   release's `SHA256SUMS`.
2. Puts the module in `/opt/odoo-addons/fivenines_monitoring`: the new copy is prepared next to
   `/opt/odoo-addons`, then swapped in, so an older copy is replaced in one move. Files are owned by
   root, readable by everyone (directories 755, files 644). Other modules in `/opt/odoo-addons` are
   not touched.
3. Reads the active `addons_path` of the `[options]` section of `/etc/odoo/odoo.conf`:
   - `/opt/odoo-addons` already there: nothing changes;
   - otherwise it copies `odoo.conf` to `odoo.conf.fivenines-backup-<date>` (same directory, same
     owner and mode) and sets `addons_path = <the current value>,/opt/odoo-addons`. The official
     package ships `addons_path` commented out; the line then becomes
     `addons_path = /usr/lib/python3/dist-packages/odoo/addons,/opt/odoo-addons` (the package's own
     addons first). `odoo.conf` keeps its owner and mode.
4. Checks that the Odoo service user (the `User=` of the `odoo` service, usually `odoo`) can read
   the module.
5. **Never restarts Odoo** (it may be a production ERP). It prints:
   - the restart command, `sudo systemctl restart odoo`, to run when it suits you;
   - on a first install, the steps in Odoo: activate the developer mode, Apps > Update Apps List,
     search "Fivenines", Activate, then Settings > Fivenines Monitoring to paste the key;
   - when it replaced an older copy, the upgrade step instead: in each database that uses the
     module, Apps > Fivenines Monitoring > Upgrade (developer mode).

Running it again later upgrades the module files the same way; `odoo.conf` is not touched again.

## Options

Pass arguments after `bash -s --`, environment variables after `sudo`:

```sh
curl -fsSL .../install.sh | sudo bash -s -- --dry-run          # say what it would do, change nothing
curl -fsSL .../install.sh | sudo FIVENINES_VERSION=1.1 bash     # a given release
```

| Option | Default | Meaning |
|---|---|---|
| `--dry-run` | | Prints every step without changing anything (no root needed). |
| `FIVENINES_VERSION=x.y` | the latest release | Installs that release (`releases/download/vx.y/`). |
| `FIVENINES_REF=<branch, tag or commit>` | | Installs the module from that point of the repository (testing before a release; no checksum: GitHub's source archive). |
| `FIVENINES_ZIP=<path>` | | A release zip already on the machine. |
| `FIVENINES_ODOO_CONF=<path>` | `/etc/odoo/odoo.conf` | Another configuration file (the script then treats it as a package-like installation). |
| `FIVENINES_ADDONS_DIR=<path>` | `/opt/odoo-addons` | Another addons directory. |
| `FIVENINES_ODOO_USER=<user>` | the `odoo` service's `User=`, else `odoo` | The user Odoo runs as. |

## Several Odoo nodes on one database

From the module release that sends contract revision 5 (fivenines_odoo #22), each node
(machine or container) of a database pushes its own figures, named by a `node_id` derived from
the machine-id and the hostname. Two replicas sharing machine-id AND hostname (a scaled compose
service with a fixed `hostname:`, host networking): set `FIVENINES_NODE_NAME` (or
`fivenines_node_name` in `odoo.conf`) to a different value on each. Never share the module's
spool directory (`/tmp/fivenines-<uid>`) between containers.

## Why not Odoo's "Import Module" button?

Apps > Import Module comes from `base_import_module`, which only imports data modules (views, data
files, translations): it refuses a module with Python code. This module is mostly Python (the
logging collector, the scheduled push, the settings screen), so it must be on the server, in a
directory of `addons_path`.

## Testing a branch before a release

```sh
curl -fsSL https://raw.githubusercontent.com/Five-Nines-io/fivenines_odoo/<branch>/tools/install.sh \
  | sudo FIVENINES_REF=<branch> bash
```
