from io import BytesIO

import pytest
from fastapi import HTTPException

from modules.local_agent.releases import ReleaseStore
from modules.local_agent import routes


def test_publish_activate_and_rollback(tmp_path):
    store = ReleaseStore(tmp_path / "releases")
    first = store.publish(BytesIO(b"installer-one"), version="0.2.8", policy="recommended",
                          minimum_version="0.2.4", changelog="Primeira versão", actor="admin")
    assert store.current() == first
    assert store.installer("0.2.8").read_bytes() == b"installer-one"
    second = store.publish(BytesIO(b"installer-two"), version="0.2.9", policy="required",
                           minimum_version="0.2.8", changelog="Segunda versão", actor="admin")
    assert [item["version"] for item in store.list()] == ["0.2.9", "0.2.8"]
    store.activate("0.2.8", actor="admin")
    assert store.current() == first
    assert len((store.root / "history.jsonl").read_text().splitlines()) == 3
    assert second["size"] == len(b"installer-two")


def test_release_rejects_traversal_and_overwrite(tmp_path):
    store = ReleaseStore(tmp_path / "releases")
    with pytest.raises(ValueError):
        store.publish(BytesIO(b"x"), version="../escape", policy="optional",
                      minimum_version="0.2.0", changelog="", actor="admin")
    store.publish(BytesIO(b"first"), version="0.2.8", policy="optional",
                  minimum_version="0.2.0", changelog="", actor="admin")
    with pytest.raises(FileExistsError):
        store.publish(BytesIO(b"second"), version="0.2.8", policy="optional",
                      minimum_version="0.2.0", changelog="", actor="admin")
    assert store.installer("0.2.8").read_bytes() == b"first"


def test_required_update_blocks_only_new_claims(monkeypatch, tmp_path):
    store = ReleaseStore(tmp_path / "releases")
    store.publish(BytesIO(b"installer"), version="0.2.8", policy="required",
                  minimum_version="0.2.8", changelog="", actor="admin")
    monkeypatch.setattr(routes, "ReleaseStore", lambda: store)
    monkeypatch.setattr(routes, "_agent_context", lambda *_: (object(), object(), "agent", frozenset()))
    body = routes.ClaimRequest(capabilities=["system.ping"], agent_version="0.2.7")
    with pytest.raises(HTTPException) as error:
        routes.claim(body, "agent", "Bearer token")
    assert error.value.status_code == 426
