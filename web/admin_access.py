"""Autorização local para visualizações administrativas. Nunca confiar em flags de cookie."""
import os
import unicodedata
from fastapi import HTTPException, Request
from ssw.domains import DEFAULT_DOMAIN, account_name, client_domain
from web.session_store import obter_client

# Nomes de usuário SSW não são segredos; CPFs e senhas não devem ser usados na allowlist.
# Em produção configure NEXUS_ADMIN_USERS=dhionata,outro_usuario no ambiente do serviço.
# Nomes sem domínio valem só em ROD; para outro domínio, use DOMINIO/usuario.
DEFAULT_ADMINS = "dhionata"

def _normalize(value: str) -> str:
    return unicodedata.normalize("NFKC", value or "").strip().casefold()

def is_admin(request: Request) -> bool:
    client = obter_client(request)  # consulta a sessão ativa, não o cookie de role
    if client is None:
        return False
    allowlist = {_normalize(u) for u in os.getenv("NEXUS_ADMIN_USERS", DEFAULT_ADMINS).split(",") if u.strip()}
    return _normalize(account_name(client)) in allowlist


def exigir_dominio_central(request: Request) -> None:
    """Módulos que leem ou gravam a base central da ROD não atendem sessões de outros domínios."""
    client = obter_client(request)
    if client is not None and client_domain(client) != DEFAULT_DOMAIN:
        raise HTTPException(403, f"Módulo vinculado à base central da {DEFAULT_DOMAIN}; "
                                 f"indisponível em {client_domain(client)}.")
