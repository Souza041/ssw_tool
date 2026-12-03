"""IT-only account provisioning, run on the Nexus server with database access."""
from __future__ import annotations

import argparse
from getpass import getpass
from pathlib import Path

from modules.local_agent.config import load_server_settings
from modules.local_agent.private_env import load_private_environment
from modules.local_agent.repository import LocalAgentRepository


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["provision", "disable", "enable"])
    parser.add_argument("identity", help="DOMINIO/USUARIO")
    parser.add_argument("--env-file", type=Path, default=Path("/etc/nexus/local-agent.env"))
    args = parser.parse_args()
    load_private_environment(args.env_file, project_root=Path(__file__).resolve().parent.parent)
    settings = load_server_settings()
    repo = LocalAgentRepository(settings.database_path)
    if args.action == "provision":
        password = getpass("Senha Nexus (não é a senha SSW): ")
        confirmation = getpass("Repita a senha Nexus: ")
        if password != confirmation:
            parser.error("As senhas não coincidem.")
        repo.provision_nexus_account(identity_key=args.identity, password=password)
        print("Conta Nexus criada ou senha atualizada. Permissões existentes preservadas.")
    else:
        if not repo.set_nexus_account_disabled(identity_key=args.identity, disabled=args.action == "disable"):
            parser.error("Conta Nexus inexistente.")
        print("Estado da conta atualizado.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
