"""Garante que a operação offline não dependa de CDNs ou da internet."""

from __future__ import annotations

import re
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
STATIC_ROOT = PROJECT_ROOT / "static"


def test_rendered_page_only_references_local_assets(app_bundle):
    app, _socketio, _processor = app_bundle
    html = app.test_client().get("/").data.decode("utf-8")

    assert "http://" not in html
    assert "https://" not in html
    assert "cdn" not in html.lower()

    urls = re.findall(r'(?:src|href)="([^"]+)"', html)
    assert urls
    for url in urls:
        assert url.startswith("/static/"), url
        local = PROJECT_ROOT / url.lstrip("/")
        assert local.is_file(), local
        assert local.stat().st_size > 1000, local


def test_vendor_files_and_licenses_are_present():
    expected = {
        "static/vendor/socket.io.min.js": 45_000,
        "static/vendor/chart.umd.min.js": 100_000,
        "static/vendor/three/three.module.min.js": 100_000,
        "static/vendor/licenses/socket.io-client.LICENSE": 100,
        "static/vendor/licenses/chart.js.LICENSE.md": 100,
        "static/vendor/licenses/three.LICENSE": 100,
    }
    for relative, minimum in expected.items():
        path = PROJECT_ROOT / relative
        assert path.is_file(), relative
        assert path.stat().st_size >= minimum, relative


def test_own_source_files_have_no_remote_runtime_references():
    files = [
        PROJECT_ROOT / "templates" / "index.html",
        PROJECT_ROOT / "static" / "css" / "style.css",
        PROJECT_ROOT / "static" / "js" / "charts.js",
        PROJECT_ROOT / "static" / "js" / "dashboard.js",
        PROJECT_ROOT / "static" / "js" / "orientation.js",
    ]
    for path in files:
        text = path.read_text(encoding="utf-8")
        assert "http://" not in text, path
        assert "https://" not in text, path
        assert "cdn." not in text.lower(), path
        assert "@import url(" not in text, path


def test_local_three_module_is_used_by_orientation_script():
    text = (PROJECT_ROOT / "static" / "js" / "orientation.js").read_text(encoding="utf-8")
    assert 'from "../vendor/three/three.module.min.js"' in text
