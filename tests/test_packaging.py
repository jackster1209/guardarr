from pathlib import Path

import yaml


def test_compose_defaults_limit_writable_access_and_exposure():
    config = yaml.safe_load(Path("compose.example.yml").read_text())
    service = config["services"]["guardarr"]
    assert service["read_only"]
    assert service["user"] == "${GUARDARR_UID:-1000}:${GUARDARR_GID:-1000}"
    assert service["ports"] == ["127.0.0.1:${GUARDARR_PORT:-8787}:8787"]
    assert service["cap_drop"] == ["ALL"]
    assert [(mount["target"], mount.get("read_only", False)) for mount in service["volumes"]] == [
        ("/config", False), ("/mnt", True), ("/data/media/tv", True)
    ]
    assert service["volumes"][1]["bind"]["propagation"] == "rslave"
    assert config["networks"]["media"]["external"]
    dockerfile = Path("Dockerfile").read_text()
    assert "USER 1000:1000" in dockerfile
    assert '"--workers", "1"' in dockerfile and "/healthz" in dockerfile
    assert ".env" in Path(".dockerignore").read_text().splitlines()
