# Drone tiling server

Internal RGB orthophoto rendering service for Drone Data Viewer. The processing
API authorizes the flight and resolves its published scientific product; this
service authenticates that API and independently confines raster access.
No direct browser or database connection is required.

See [internal raster service contract](docs/raster-service-contract.md).

## Development on Atlas

Use the existing centralized Python 3.14 Apptainer environment. No native
virtual environment or repository-local environment is needed.

From the repository root, with Apptainer loaded:

```bash
VENV_APPTAINER="${VENV_DIRS[1]}/$(basename "$(git rev-parse --show-toplevel)")-apptainer-py314"
apptainer exec --cleanenv docker://python:3.14-bookworm \
    "$VENV_APPTAINER/bin/python" -m pip install --only-binary=:all: \
    -r dev.requirements.txt
apptainer exec --cleanenv docker://python:3.14-bookworm \
    "$VENV_APPTAINER/bin/python" -m pip check
apptainer exec --cleanenv docker://python:3.14-bookworm \
    "$VENV_APPTAINER/bin/python" -m unittest discover -s tests -v
```

The tests create temporary synthetic rasters and use an in-process ASGI client.
No service is exposed, no MongoDB access or ODM processing is needed.

The legacy Passenger and standalone OOD/compose launchers are historical
references, not supported launchers for this integration branch. Do not run
them. The coordinated two-service allocation launcher, fully locked dependencies,
pinned image digests and deployment validation remain separate work. The new
entry point is main.py (loopback by default); it requires explicit storage,
organization and service-token configuration before startup. No public listener
or browser access is intended.
