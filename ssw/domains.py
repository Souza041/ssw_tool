"""Domínios SSW atendidos pelo Nexus. O cliente nunca escolhe um domínio fora da allowlist."""

from __future__ import annotations

import os
import re

DEFAULT_DOMAIN = "ROD"
ALLOWED_DOMAINS_ENV = "NEXUS_SSW_ALLOWED_DOMAINS"


def normalize_domain(value: object) -> str:
    return str(value or "").strip().upper()


def allowed_domains() -> tuple[str, ...]:
    """Lê a allowlist na ordem configurada. Sem configuração, somente ROD."""
    raw = os.getenv(ALLOWED_DOMAINS_ENV, "").strip()
    if not raw:
        return (DEFAULT_DOMAIN,)
    domains = tuple(dict.fromkeys(normalize_domain(item) for item in raw.split(",") if item.strip()))
    if not domains or any(not re.fullmatch(r"[A-Z0-9_-]{1,32}", item) for item in domains):
        raise RuntimeError(f"{ALLOWED_DOMAINS_ENV} inválido.")
    return domains


def domain_allowed(value: object) -> bool:
    return normalize_domain(value) in allowed_domains()


def client_domain(client: object) -> str:
    """Domínio da sessão SSW; clientes sem domínio explícito são os serviços centrais da ROD."""
    value = getattr(client, "dominio", None)
    return (normalize_domain(value) if isinstance(value, str) else "") or DEFAULT_DOMAIN


def account_name(client: object) -> str:
    """Nome usado nas allowlists de usuários: ``usuario`` em ROD, ``DOMINIO/usuario`` nos demais.

    Homônimos de outro domínio não herdam permissões concedidas a um usuário ROD.
    """
    user = str(getattr(client, "usuario", None) or "").strip()
    domain = client_domain(client)
    return user if domain == DEFAULT_DOMAIN or not user else f"{domain}/{user}"
