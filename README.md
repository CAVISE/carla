# CAVISE CARLA

This repository contains the Docker image configuration and process API for CARLA in CAVISE.

## Build and run with CAVISE

Place this checkout at `$CAVISE_ROOT/carla`.
Run the commands below from the CAVISE workspace root on Linux or WSL with Docker Compose 2.22+, BuildKit, and an NVIDIA GPU available to Docker at runtime.

```bash
./run.sh build carla
./run.sh up carla
```

Use `carla-extended` in both commands to include the additional maps, including `Town06_Opt`.
Both targets use the same container name, `carla`.
The default CARLA release is 1.0.
See the [CAVISE build guide](https://github.com/CAVISE/CAVISE#choose-a-carla-image) for archive overrides and checksum verification.

The CAVISE Compose service starts the process API.
To start the API manually in a container where it is not already running, run `python -m api` from `/workspace` with the `api/` directory mounted there.

## Test the process API

From this repository root, use a Python 3.12 virtual environment:

```bash
python -m pip install -r api/tests/requirements.txt
python -m pytest -q api/tests
```

These tests do not require the CARLA server, Docker, or a GPU.

## Publish an official Python wheel

Get the Linux server archive for the matching upstream release from the [CARLA downloads page](https://carla.org/download/).
Record the official archive URL and verify its SHA-256 against the expected digest before extracting anything.
List the archive members with `tar -tzf` and find the wheel under `PythonAPI/carla/dist/`.
Extract the exact member path shown in the listing with `tar -xzf "$archive" -C "$staging" -- "$member"`, where `$staging` is an existing empty directory.

Do not rename or rebuild the wheel.
Compute its SHA-256 with `sha256sum`, attach the wheel and a `SHA256SUMS` file to a release in `CAVISE/carla`, and record the upstream archive URL and checksum in the release notes.
Download the published wheel and verify its checksum before changing the OpenCDA dependency URL.
Check that the pinned URL installs and imports in a clean Linux x86-64 Python 3.12 environment without the server image.

For the first migration, reuse the existing `carla-1.0-cp312-cp312-linux_x86_64.whl` from the [legacy CAVISE release](https://github.com/CAVISE/CAVISE/releases/tag/carla-1.0-python-api).
Its expected SHA-256 is `d5c2058c7c08c7c2cac7396a9125db8a4557e5751b5bdf6d29ce03c4bf11e651`.
Keep the legacy release available for existing consumers.
