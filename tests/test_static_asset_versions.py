import os
from hashlib import sha256

import pytest

from web import templates_assets


@pytest.mark.parametrize("mount, filename", [
    ("static", "nexus.css"),
    ("incidentes-static", "dashboard.js"),
    ("metricas-static", "dashboard.css"),
])
def test_template_url_changes_with_content(tmp_path, monkeypatch, mount, filename):
    monkeypatch.setitem(templates_assets._STATIC_DIRS, mount, tmp_path)
    asset = tmp_path / filename
    asset.write_bytes(b"first")
    templates = templates_assets.Jinja2Templates(directory=tmp_path)
    template = templates.env.from_string("{{ asset_url(url) }}")
    url = f"/{mount}/{filename}"
    first_url = f"{url}?v={sha256(b'first').hexdigest()}"
    assert template.render(url=url) == first_url
    assert template.render(url=url) == first_url

    stat = asset.stat()
    asset.write_bytes(b"other")
    os.utime(asset, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
    assert template.render(url=url) == f"{url}?v={sha256(b'other').hexdigest()}"


def test_query_version_is_attached_to_real_nexus_asset():
    assert templates_assets.asset_url("/static/nexus.css").startswith("/static/nexus.css?v=")
