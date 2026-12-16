import os
from pathlib import Path

import pytest

from modules.local_agent.windows_credentials import load_config, protect_token, save_config, unprotect_token


ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(os.name != "nt", reason="DPAPI é exclusivo do Windows")
def test_dpapi_roundtrip_does_not_store_plaintext():
    token = "individual-agent-token-with-more-than-thirty-two-characters"
    encrypted = protect_token(token)
    assert token not in encrypted
    assert unprotect_token(encrypted) == token


def test_packaging_is_per_user_hidden_and_contains_no_embedded_credentials():
    setup = (ROOT / "deploy/local_agent/NexusAgentSetup.iss").read_text(encoding="utf-8")
    spec = (ROOT / "deploy/local_agent/NexusAgent.spec").read_text(encoding="utf-8")
    build = (ROOT / "scripts/build_windows_agent.ps1").read_text(encoding="utf-8")
    combined = (setup + spec + build).casefold()
    assert "privilegesrequired=lowest" in combined
    assert "{userstartup}" in combined
    assert "console=false" in combined
    assert "playwright-browsers" in combined
    assert "nexus_local_agent_token=" not in combined
    assert "proxy_pass=" not in combined
    assert "ssw_password=" not in combined


@pytest.mark.skipif(os.name != "nt", reason="DPAPI é exclusivo do Windows")
def test_existing_agent_configuration_survives_0216_upgrade(tmp_path):
    """Os campos persistidos pelas versões anteriores continuam aceitos."""
    token = "existing-private-token-with-more-than-thirty-two-characters"
    path = tmp_path / "agent.json"
    legacy = {
        "server_url": "https://nexus.rodobrastransp.com.br",
        "agent_id": "windows-existing-01",
        "token_dpapi": protect_token(token),
        "tasks": ["system.ping"],
        "identity": "rod/usuario",
    }
    save_config(path, legacy)
    loaded = load_config(path)
    assert loaded == legacy
    assert unprotect_token(loaded["token_dpapi"]) == token
    assert token not in path.read_text(encoding="utf-8")


def test_0216_installer_keeps_upgrade_identity():
    from modules.local_agent.config import INDIVIDUAL_AGENT_VERSION

    setup = (ROOT / "deploy/local_agent/NexusAgentSetup.iss").read_text(encoding="utf-8")
    assert INDIVIDUAL_AGENT_VERSION == "0.2.17"
    assert '#define MyAppVersion "0.2.17"' in setup
    assert "AppId={{C80DEBF4-04D8-4D5D-961B-C6007B7F2CB2}" in setup
    assert "DefaultDirName={localappdata}\\Programs\\Nexus Local Agent" in setup
