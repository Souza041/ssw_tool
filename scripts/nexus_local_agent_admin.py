"""Administração local na VPS: chave corporativa, revogação e recuperação de acesso."""

from __future__ import annotations

import argparse
import getpass
import os
from pathlib import Path
import sys


PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from modules.local_agent.config import load_server_settings
from modules.local_agent.delegation import initial_individual_grants
from modules.local_agent.private_env import load_private_environment
from modules.local_agent.repository import LocalAgentRepository


def _operator() -> str:
    """Quem executou o comando: o usuário por trás do sudo, quando houver."""
    return "vps-cli:" + (os.environ.get("SUDO_USER") or getpass.getuser())


def _print_status(status: dict) -> None:
    print(f"Identidade: {status['identity']} | histórico: {'sim' if status['known'] else 'não'}"
          f" | bloqueada: {'sim' if status['disabled'] else 'não'}")
    for agent in status["agents"]:
        print(f"  {agent['agent_id']} | {agent['machine_name']} | "
              f"{'revogado' if agent['revoked_at'] else 'ativo'} | último contato: {agent['last_seen_at'] or '-'}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Administra agentes Nexus sem exibir tokens.")
    parser.add_argument("--env-file", type=Path, default=Path("/etc/nexus/local-agent.env"))
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--pair", metavar="DOMINIO/USUARIO")
    action.add_argument("--rotate-registration-key", action="store_true")
    action.add_argument("--revoke", metavar="AGENT_ID")
    action.add_argument("--status", metavar="DOMINIO/USUARIO", help="Mostra bloqueio e dispositivos, sem alterar nada.")
    action.add_argument("--recover", metavar="DOMINIO/USUARIO",
                        help="Emite um código de uso único para recadastrar um computador; exige --reason.")
    parser.add_argument("--reason", default="", help="Motivo registrado na auditoria da recuperação.")
    parser.add_argument("--unblock", action="store_true",
                        help="Com --recover: também desbloqueia a identidade no Access Center.")
    args = parser.parse_args()
    if (args.reason or args.unblock) and not args.recover:
        parser.error("--reason e --unblock só valem com --recover.")
    if args.recover and len(" ".join(args.reason.split())) < 10:
        parser.error("--recover exige --reason com ao menos 10 caracteres.")
    load_private_environment(args.env_file, project_root=PROJECT_ROOT)
    settings = load_server_settings()
    repository = LocalAgentRepository(
        settings.database_path,
        max_payload_bytes=settings.max_payload_bytes,
        max_result_bytes=settings.max_result_bytes,
        max_log_bytes=settings.max_log_bytes,
    )
    if args.rotate_registration_key:
        if not settings.pairing_enabled:
            parser.error("NEXUS_LOCAL_AGENT_PAIRING_ENABLED está desativado.")
        print(repository.rotate_registration_key(actor=_operator()))
        return 0
    if args.pair:
        if not settings.pairing_enabled:
            parser.error("NEXUS_LOCAL_AGENT_PAIRING_ENABLED está desativado.")
        if repository.registration_key_configured():
            parser.error("O pareamento por código foi substituído pela chave corporativa.")
        code = repository.create_pairing(
            identity_key=args.pair,
            tasks=initial_individual_grants(settings),
            created_by="vps-admin",
            ttl_seconds=settings.pairing_ttl_seconds,
        )
        print(f"Código de uso único (expira em {settings.pairing_ttl_seconds}s): {code}")
        return 0
    if args.status:
        try:
            _print_status(repository.identity_status(args.status))
        except ValueError as exc:
            parser.error(str(exc))
        return 0
    if args.recover:
        if not settings.pairing_enabled:
            parser.error("NEXUS_LOCAL_AGENT_PAIRING_ENABLED está desativado.")
        try:
            status = repository.identity_status(args.recover)
            if status["disabled"]:
                if not args.unblock:
                    parser.error("Identidade bloqueada no Access Center. Repita com --unblock para desbloqueá-la.")
                repository.set_nexus_account_disabled(
                    identity_key=args.recover, disabled=False, actor=_operator())
            code = repository.issue_recovery_code(
                identity_key=args.recover, tasks=initial_individual_grants(settings), operator=_operator(),
                reason=args.reason, ttl_seconds=settings.pairing_ttl_seconds)
        except (LookupError, PermissionError, ValueError) as exc:
            print(f"ERRO: {exc}", file=sys.stderr)
            return 1
        print(f"Código de recuperação de uso único (expira em {settings.pairing_ttl_seconds}s): {code}")
        print("No computador: Nexus Local Agent > Adicionar perfil SSW > informe o código.")
        print("As permissões e a lista de administradores não foram alteradas.")
        return 0
    if not repository.revoke_agent(args.revoke, actor=_operator()):
        print("ERRO: agente dinâmico ativo não encontrado.", file=sys.stderr)
        return 1
    print(f"OK: agente {args.revoke} revogado; token rejeitado imediatamente.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
