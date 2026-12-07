# Guardarr

Guardarr reviews manually acquired InfiniDysk jobs in the dedicated `guardarr` category. It searches the complete cached Sonarr inventory by episode title, displays conflicts, and saves explicit mappings and dry-run plans in SQLite. Services are read-only. Mapping approval records your decision locally. Import execution is disabled in this build.

## Run the offline demo

Use Python 3.12 or later. The demo uses synthetic HTTP responses and pointer metadata in memory, with no connections to your services.

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements-dev.txt
GUARDARR_FIXTURES=true GUARDARR_DB=config/demo.db python -m uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8787 --workers 1
```

In PowerShell, use `py -3.14 -m venv .venv` (or your installed version), then run:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
$env:GUARDARR_FIXTURES = 'true'
$env:GUARDARR_DB = 'config/demo.db'
.\.venv\Scripts\python.exe -m uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8787 --workers 1
```

Open [the Guardarr dashboard](http://127.0.0.1:8787). Review the completed Johnny Test pack and select the **2005** series. Include the 13 video files, keeping the sample excluded. Confirm unresolved or conflicting evidence per file. Preview the dry run, verify the exact episode IDs, and approve the selected mappings. To remember that convention, preview offset `0` and span `2` from the approved plan. Rules apply to future suggestions for the same Sonarr instance, series, season and named release group.

## Connect your private server

Create the dedicated `guardarr` category in InfiniDysk and use it for manual Prowlarr downloads. Keep Sonarr's existing download client categories and completed-download handling as configured. Confirm isolation and unassigned-category pointer retention in the sandbox checklist before depending on the category for unattended staging.

On the Linux Docker host, use Docker Compose 2.24 or later:

```sh
cp .env.example .env
chmod 600 .env
mkdir -p config
```

Edit `.env` locally. Set your service URLs and API keys (or use `SONARR_API_KEY_FILE` and `INFINIDYSK_API_KEY_FILE` with read-only secret files visible to the process). Set `GUARDARR_NETWORK` to the services' existing Docker network and match the completed-folder, stable mount and library paths from each container. Set `GUARDARR_UID` and `GUARDARR_GID` to a non-root identity with write access to `./config` and metadata access to the read-only mount and TV library. Set stable distinct instance labels when changing service instances. The example maps `/mnt` with `rslave` propagation and maps the TV library separately. If the views differ, configure longest-prefix path translations and keep actual stable link targets visible from both Guardarr and Sonarr.

```sh
docker compose -f compose.example.yml config --quiet
docker compose -f compose.example.yml up --build -d
docker compose -f compose.example.yml exec guardarr python -m app.probe
curl --fail http://127.0.0.1:8787/healthz
```

The web UI binds to loopback on the host. For access from another machine, use an SSH tunnel or an authenticated private reverse proxy with an explicit allowed host and origin. The UI has no login of its own. For a consistent backup while Guardarr is running, use SQLite's backup API or CLI `.backup` command on the Guardarr database.

### Standalone deployed probe

With `.env` populated, `GUARDARR_FIXTURES=false`, and the services reachable from the current host:

```sh
python -m app.probe
```

The probe prints a JSON summary of endpoint shapes and types, numeric version strings where available, and small pagination/category samples. It omits IDs, titles, keys and paths. Plan diagnostic exports include local source paths and mapping evidence for inspection. Keep those exports private. See the [integration contract](docs/integration-contract.md) for exact routes and scope.

## Test

```sh
python -m pytest -q -rs
docker compose -f compose.example.yml config --quiet
docker build -t guardarr:local .
```

On a Linux Docker host, an image-only offline smoke test can use synthetic fixtures:

```sh
docker run --rm --network none --read-only --tmpfs /tmp:rw,mode=1777 \
  -e GUARDARR_FIXTURES=true -e GUARDARR_DB=/tmp/guardarr-smoke.db \
  guardarr:local python -m app.probe
```

For the service smoke test, start the fixture-mode container with a writable `/tmp`, publish `127.0.0.1:8787:8787`, and check `/healthz` plus the dashboard. Tests use mock HTTP and temporary pointer trees. Linux is the intended target for real symlink and mount testing. Phase C and live import verification are tracked in the integration checklist.
