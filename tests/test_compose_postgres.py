"""Render the actual Compose files in isolation. No daemon or live secrets required."""

import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
CLIENTS = ("raglex-api", "raglex-scheduler", "db-backup")


def render(tmp_path, **overrides):
    if not shutil.which("docker") or subprocess.run(
        ["docker", "compose", "version"], capture_output=True
    ).returncode:
        pytest.skip("Docker Compose plugin not installed")
    shutil.copy(ROOT / "docker-compose.yml", tmp_path)
    shutil.copytree(ROOT / "ops/postgres", tmp_path / "ops/postgres")
    # The production backup lives outside the checkout. Exercise its shared
    # service fragment in the same project as both application containers.
    (tmp_path / "backup.yml").write_text("""services:
  db-backup:
    extends:
      file: ./ops/postgres/${RAGLEX_DB_MODE:-bundled}.yml
      service: backup
    image: postgres:16
    command: ["pg_dump -d raglex"]
""")
    return subprocess.run(
        ["docker", "compose", "-p", "raglex-switch-test", "-f", "docker-compose.yml",
         "-f", "backup.yml", "config", "--format", "json"],
        cwd=tmp_path, capture_output=True, text=True,
        env={key: os.environ[key] for key in ("PATH", "HOME", "DOCKER_CONFIG") if key in os.environ}
        | overrides,
    )


def test_default_waits_for_bundled_postgres(tmp_path):
    result = render(tmp_path)
    assert result.returncode == 0, result.stderr
    services = json.loads(result.stdout)["services"]
    assert services["db"].get("scale", 1) == 1
    assert services["db"]["healthcheck"]
    for name in CLIENTS:
        assert services[name]["depends_on"]["db"]["condition"] == "service_healthy"
    for name in CLIENTS[:2]:
        assert "@db:5432/raglex" in services[name]["environment"]["RAGLEX_DB_URL"]
    assert services["db-backup"]["environment"]["PGHOST"] == "db"


def test_external_retires_db_and_routes_every_reader_and_backup(tmp_path):
    result = render(tmp_path, RAGLEX_DB_MODE="external", RAGLEX_EXTERNAL_DB_HOST="db.test",
                    RAGLEX_EXTERNAL_DB_PORT="5434", RAGLEX_EXTERNAL_DB_USER="owner",
                    RAGLEX_EXTERNAL_DB_PASSWORD="example@with:punctuation")
    assert result.returncode == 0, result.stderr
    services = json.loads(result.stdout)["services"]
    assert services["db"]["scale"] == 0
    for name in CLIENTS:
        service = services[name]
        assert "db" not in service.get("depends_on", {})
        env = service["environment"]
        assert (env["PGHOST"], env["PGPORT"], env["PGUSER"], env["PGPASSWORD"]) == (
            "db.test", "5434", "owner", "example@with:punctuation")
        if name == "db-backup":
            assert "psql" in " ".join(service["entrypoint"])
        else:
            assert env["RAGLEX_DB_URL"] == "postgresql:///raglex"
            guard = service["entrypoint"][-1]
            mount = next(v for v in service["volumes"] if v["target"] == guard)
            assert mount["read_only"] and Path(mount["source"]).is_file()
            assert service["restart"] == "unless-stopped"


@pytest.mark.parametrize("mode", ["external", "misspelled"])
def test_invalid_or_unconfigured_mode_cannot_start_a_fallback_catalogue(tmp_path, mode):
    assert render(tmp_path, RAGLEX_DB_MODE=mode).returncode != 0
