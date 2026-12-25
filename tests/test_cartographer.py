from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from repo_cartographer.analyzer import (
    analyze_directory,
    build_demo_repo_map,
    normalize_github_repo,
)
from repo_cartographer.config import Settings
from repo_cartographer.main import create_app


def test_normalize_github_repo() -> None:
    slug, url = normalize_github_repo("pallets/flask")
    assert slug == "pallets/flask"
    assert url == "https://github.com/pallets/flask.git"

    slug2, url2 = normalize_github_repo("https://github.com/encode/httpx.git")
    assert slug2 == "encode/httpx"
    assert url2 == "https://github.com/encode/httpx.git"

    with pytest.raises(ValueError):
        normalize_github_repo("https://evil.example.com/a/b")


def test_analyzer_skips_secrets_and_resolves_edges(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("SECRET=should_never_be_read\n", encoding="utf-8")
    (tmp_path / "secrets.enc.env").write_text("ENC=skip\n", encoding="utf-8")
    (tmp_path / "src" / "pkg").mkdir(parents=True)
    (tmp_path / "src" / "pkg" / "db.py").write_text(
        "class Store:\n    pass\n", encoding="utf-8"
    )
    (tmp_path / "src" / "pkg" / "app.py").write_text(
        "from fastapi import FastAPI\nfrom pkg.db import Store\napp = FastAPI()\n@app.get('/ping')\ndef ping(): return 'ok'\n",
        encoding="utf-8",
    )

    graph = analyze_directory(tmp_path, repo_name="test/pkg")
    paths = {n["path"] for n in graph["nodes"]}
    assert ".env" not in paths
    assert "secrets.enc.env" not in paths
    assert "src/pkg/app.py" in paths
    assert "src/pkg/db.py" in paths
    assert {"source": "src/pkg/app.py", "target": "src/pkg/db.py"} in graph["edges"]
    assert any("GET /ping" in r["route"] for r in graph["routes"])
    assert "flowchart LR" in graph["mermaid"]


def test_demo_repo_map_builds_rich_graph() -> None:
    graph = build_demo_repo_map()
    assert graph["repo_name"] == "demo/acme-commerce"
    assert graph["metrics"]["file_count"] >= 12
    assert graph["metrics"]["edge_count"] >= 10
    assert graph["metrics"]["route_count"] >= 2


def test_fastapi_routes_demo_map_and_passcode_gate(tmp_path: Path) -> None:
    app = create_app(Settings(DATA_DIR=tmp_path, SITE_PASSCODE="1243"))
    with TestClient(app) as client:
        health = client.get("/api/health").json()
        assert health["status"] == "ok"
        assert health["passcode_enabled"] is True

        # Protected before unlock
        assert client.get("/", follow_redirects=False).status_code == 303
        assert client.get("/api/maps").status_code == 401

        # Unlock with passcode
        res = client.post("/unlock", data={"passcode": "1243", "next": "/"}, follow_redirects=False)
        assert res.status_code == 303
        assert "cartographer_gate" in client.cookies

        assert client.get("/").status_code == 200
        demo = client.post("/api/maps/demo")
        assert demo.status_code == 200
        m = demo.json()
        assert m["repo_name"] == "demo/acme-commerce"
        assert m["brief"]["summary"]

        qa = client.post(f"/api/maps/{m['id']}/ask", json={"question": "What are the main hubs?"})
        assert qa.status_code == 200
        assert "demo/acme-commerce" in qa.json()["answer"]

        listed = client.get("/api/maps").json()
        assert len(listed) == 1
