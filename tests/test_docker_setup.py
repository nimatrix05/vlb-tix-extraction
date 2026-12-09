"""deploy/bild: the Bild workflow as a Docker image. Static checks + the entrypoint script (no Docker needed)."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import fields

import pytest
import yaml

from conftest import ROOT
from bild_service.config import Settings

BILD = ROOT / "deploy" / "bild"


def test_config_example_uses_known_settings_and_keeps_gates_closed():
    cfg = json.loads((BILD / "config.example.json").read_text(encoding="utf-8"))
    known = {f.name for f in fields(Settings)}
    assert set(cfg) <= known, set(cfg) - known
    assert cfg["vlbtix_live_enabled"] is False and cfg["vlbtix_permission_reference"] == ""
    assert cfg["gemini_enabled"] is False and cfg["gemini_mode"] == "off" and cfg["gemini_permission_reference"] == ""
    assert not any(re.search(r"(?i)key|token|password|secret", k) for k in cfg)


def test_dockerfile_copies_only_whitelisted_files_and_runs_as_user():
    df = (BILD / "Dockerfile").read_text(encoding="utf-8")
    ignore = (BILD / "Dockerfile.dockerignore").read_text(encoding="utf-8").splitlines()
    allowed = [line[1:].rstrip("*").rstrip("/") for line in ignore if line.startswith("!")]
    for src in re.findall(r"^COPY (\S+)", df, re.M):
        assert (ROOT / src).exists(), src                                   # path exists in the repository
        assert any(src == a or src.startswith(a + "/") or a.startswith(src + "/") for a in allowed), src
    assert "\nUSER app\n" in df and 'CMD ["api"]' in df and "tini" in df
    for secret in ("config.json\n", ".auth", "data/", ".env"):
        assert f"COPY {secret}" not in df                                   # nothing secret or licensed copied
    assert "*\n" in (BILD / "Dockerfile.dockerignore").read_text(encoding="utf-8")


def test_compose_publishes_to_localhost_only_and_holds_no_secrets():
    comp = yaml.safe_load((BILD / "docker-compose.yml").read_text(encoding="utf-8"))
    assert set(comp["services"]) == {"api", "cli", "login"}
    for name, svc in comp["services"].items():
        for port in svc.get("ports", []):
            assert port.startswith("127.0.0.1:"), (name, port)
        for k, v in (svc.get("environment") or {}).items():
            assert str(v).startswith("${"), (name, k)                        # values only from .env
        assert any(str(v).endswith(":/bild-home") for v in svc["volumes"])
    assert comp["services"]["login"]["stdin_open"] and comp["services"]["cli"]["profiles"] == ["tools"]
    env = (BILD / ".env.example").read_text(encoding="utf-8")
    assert re.search(r"^RUN_API_TOKEN=$", env, re.M) and re.search(r"^GEMINI_API_KEY=$", env, re.M)
    assert re.search(r"^BAI_KEY_BILD_EXTRAKTION=$", env, re.M)
    for name in ("api", "cli"):                       # DB service on the Docker host reachable, key only from .env
        svc = comp["services"][name]
        assert "host.docker.internal:host-gateway" in svc["extra_hosts"]
        assert svc["environment"]["BAI_KEY_BILD_EXTRAKTION"] == "${BAI_KEY_BILD_EXTRAKTION:-}"
        assert svc["environment"]["BAI_URL"].startswith("${BAI_URL:-http://host.docker.internal:")
    over = yaml.safe_load((BILD / "docker-compose.dbservice.yml").read_text(encoding="utf-8"))
    assert over["networks"]["bai"]["external"] is True and set(over["services"]) == {"api", "cli"}
    assert ".env" in (BILD / ".gitignore").read_text(encoding="utf-8").split()
    assert "*.sh text eol=lf" in (ROOT / ".gitattributes").read_text(encoding="utf-8")


def test_build_is_pinned_to_the_tested_versions_and_logs_are_rotated():
    df = (BILD / "Dockerfile").read_text(encoding="utf-8")
    assert re.search(r'pip install -c deploy/constraints\.txt "\.\[vlbtix,gemini,api\]"', df)
    assert "BILD_CONTAINER=1" in df                                     # selftest: version drift is a FAIL
    pins = [line for line in (BILD / "constraints.txt").read_text(encoding="utf-8").splitlines()
            if line and not line.startswith("#")]
    assert pins and all(re.fullmatch(r"[A-Za-z0-9_.\-]+==[0-9][0-9A-Za-z.]*", line) for line in pins), pins
    names = {line.split("==")[0].lower().replace("_", "-") for line in pins}
    assert {"playwright", "rapidocr-onnxruntime", "onnxruntime", "fastapi", "google-genai"} <= names
    assert "vlbtix-image-pipeline" not in names                         # the project itself is never pinned
    comp = yaml.safe_load((BILD / "docker-compose.yml").read_text(encoding="utf-8"))
    for svc in comp["services"].values():
        assert svc["logging"]["options"]["max-size"] and svc["logging"]["options"]["max-file"]
    ign = (BILD / ".gitignore").read_text(encoding="utf-8").split()
    assert {"run.json", "docker_run.json", "bild-home/"} <= set(ign)    # run answers hold book data


def test_run_endpoints_host_option():
    from api_service.__main__ import build_parser
    assert build_parser().parse_args(["runs"]).host == "127.0.0.1"
    assert build_parser().parse_args(["runs", "--host", "0.0.0.0"]).host == "0.0.0.0"


@pytest.mark.skipif(sys.platform == "win32" or not shutil.which("bash"), reason="needs bash (Linux/Mac)")
def test_entrypoint_links_home_folder_and_guards(tmp_path):
    app, home = tmp_path / "app", tmp_path / "home"
    (app / "deploy").mkdir(parents=True)
    shutil.copy(BILD / "config.example.json", app / "deploy" / "config.example.json")
    env = dict(os.environ, BILD_APP_DIR=str(app), BILD_HOME_DIR=str(home), BILD_USER_HOME=str(tmp_path / "u"),
               PYTHONPATH=str(ROOT / "src"))
    env.pop("VNC_PASSWORD", None)

    def run(*args, **extra):
        return subprocess.run(["bash", str(BILD / "entrypoint.sh"), *args], env=env | extra, capture_output=True,
                              text=True, timeout=120)

    r = run("login")                                                        # no VNC password: refused
    assert r.returncode == 2 and "VNC_PASSWORD" in r.stderr
    assert "aus dem Beispiel angelegt" in r.stdout and json.loads((home / "config.json").read_text())["gemini_enabled"] is False
    for d in ("data", "outputs", "logs", "input", "batches", "chatgpt_results"):
        assert (app / d).is_symlink() and (app / d).resolve() == (home / d).resolve()
    assert (app / ".auth").resolve() == (home / "auth").resolve() and (app / "config.json").is_symlink()
    assert oct((home / "auth").stat().st_mode)[-3:] == "700"                 # browser profile: owner only
    r = run("help")
    assert r.returncode == 0 and "run-book" in r.stdout and "login" in r.stdout
    (home / "config.json").unlink()
    (home / "config.json").mkdir()                                          # what Docker does for a missing file
    r = run("status")
    assert r.returncode == 2 and "ist ein Ordner" in r.stderr
