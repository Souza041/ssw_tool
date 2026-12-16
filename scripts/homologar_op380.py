"""Backend e executor OP380 de homologação, restritos ao loopback."""

import argparse
import os
from pathlib import Path
import secrets
import threading

from modules.local_agent.config import OP380_AUTHORIZE
from operations.op380 import TASK


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "temp" / "op380-homologacao"
DATABASE = DATA / "agent.sqlite3"
CONFIG = DATA / "config.json"
HOST, PORT = "127.0.0.1", 8038
ORIGIN = f"http://{HOST}:{PORT}"
TASKS = ("system.ping", "ssw.session.close", TASK, OP380_AUTHORIZE)


def configure():
    DATA.mkdir(parents=True, exist_ok=True)
    if DATA.resolve() != DATA or DATABASE.is_symlink() or CONFIG.is_symlink():
        raise RuntimeError("Use a pasta de dados exclusiva da homologação OP380.")
    os.environ.update({
        "NEXUS_LOCAL_AGENT_ENABLED": "true",
        "NEXUS_LOCAL_AGENT_PAIRING_ENABLED": "true",
        "NEXUS_AGENT_IDENTITY_ENABLED": "false",
        "NEXUS_LOCAL_AGENT_DB": str(DATABASE),
        "NEXUS_LOCAL_AGENT_BOOTSTRAP_ENABLED": "false",
        "NEXUS_LOCAL_AGENT_TOKENS_JSON": "{}",
        "NEXUS_LOCAL_AGENT_AGENT_TASKS_JSON": "{}",
        "NEXUS_LOCAL_AGENT_ALLOWED_TASKS": ",".join(TASKS),
        "NEXUS_LOCAL_AGENT_PAIRED_TASKS": ",".join(TASKS),
        "NEXUS_SSW_DELEGATION_ENABLED": "true",
        "NEXUS_SSW_DELEGATED_TASKS": f"ssw.session.close,{TASK}",
        "NEXUS_SSW_REMOTE_AUTH_ENABLED": "true",
        "NEXUS_SSW_REMOTE_AUTH_AGENT_ID": "",
        "NEXUS_SSW_REMOTE_AUTH_BINDINGS_JSON": "{}",
        "NEXUS_LOCAL_AGENT_MAX_RESULT_BYTES": "262144",
        "NEXUS_ADMIN_USERS": "",
    })


def provision(username):
    from modules.local_agent.repository import LocalAgentRepository
    from modules.local_agent.windows_credentials import protect_token, save_config

    if CONFIG.exists():
        raise RuntimeError("O agente local já foi configurado. Use o comando agent.")
    repo = LocalAgentRepository(DATABASE)
    token = secrets.token_urlsafe(48)
    ref = repo.request_enrollment(usuario=username, machine_name="op380-homologacao",
                                  token=token, source=HOST)
    repo.decide_enrollment(ref, approve=True, actor="homologacao-op380")
    issued = repo.collect_enrollment(ref, token=token, tasks=TASKS)
    if issued["state"] != "ISSUED" or TASK not in issued["tasks"]:
        raise RuntimeError("Não foi possível conceder a permissão OP380 na homologação.")
    save_config(CONFIG, {"server_url": ORIGIN, "agent_id": issued["agent_id"], "identity": issued["identity"],
                         "tasks": issued["tasks"], "token_dpapi": protect_token(token)})
    print(f"Agente individual configurado exclusivamente em {DATA}.")


def app():
    from fastapi import FastAPI
    from fastapi.staticfiles import StaticFiles
    from starlette.middleware.sessions import SessionMiddleware
    from starlette.middleware.trustedhost import TrustedHostMiddleware

    from modules.local_agent.routes import router as agent_routes
    from web.op380 import router as budget_routes
    from web.routes import router as web_routes

    instance = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    instance.add_middleware(SessionMiddleware, secret_key=secrets.token_urlsafe(64), session_cookie="op380_homologacao")
    instance.add_middleware(TrustedHostMiddleware, allowed_hosts=[HOST])
    instance.mount("/static", StaticFiles(directory=ROOT / "web" / "static"), name="static")
    allowed_web = {"/", "/login", "/logout", "/api/ssw-session-status"}
    allowed_agent = {
        "claim", "heartbeat", "logs", "complete", "me", "logout", "remote-auth/claim", "remote-auth/complete",
    }
    instance.router.routes.extend(route for route in web_routes.routes if route.path in allowed_web)
    prefix = "/api/local-agent/v1/"
    instance.router.routes.extend(route for route in agent_routes.routes
                                  if route.path.startswith(prefix) and route.path[len(prefix):] in allowed_agent)
    instance.include_router(budget_routes)
    return instance


def run_agent():
    import requests

    from modules.local_agent.config import INDIVIDUAL_AGENT_VERSION, load_executor_settings
    from modules.local_agent.executor import AgentClient, HandlerRegistry, LocalAgentExecutor, register_builtin_handlers
    from modules.local_agent.remote_auth import WindowsRemoteAuthExecutor
    from modules.local_agent.ssw_tasks import register_ssw_handlers
    from modules.local_agent.windows_credentials import load_config, unprotect_token
    from scripts.capturar_op380 import proxy_config
    from ssw import browser_transport

    config = load_config(CONFIG)
    if config["server_url"] != ORIGIN:
        raise RuntimeError("A configuração do agente não aponta para a homologação local.")
    proxy = proxy_config()
    browser_transport._individual_proxy_provider = lambda: proxy
    os.environ.update({
        "NEXUS_LOCAL_AGENT_SERVER_URL": ORIGIN,
        "NEXUS_LOCAL_AGENT_ID": config["agent_id"],
        "NEXUS_LOCAL_AGENT_TOKEN": unprotect_token(config["token_dpapi"]),
        "NEXUS_LOCAL_AGENT_IDENTITY": config["identity"],
        "NEXUS_LOCAL_AGENT_ALLOW_INSECURE_HTTP": "true",
        "NEXUS_LOCAL_AGENT_POLL_SECONDS": "2",
        "SSW_BASE_URL": "https://tms.ssw.inf.br",
        "SSW_AUTH_MODE": "browser",
    })
    local_settings = load_executor_settings()
    registry = HandlerRegistry()
    register_builtin_handlers(registry)
    register_ssw_handlers(registry, supported_tasks={TASK, "ssw.session.close"})
    with requests.Session() as session:
        session.trust_env = False
        client = AgentClient(local_settings, session=session, agent_version=INDIVIDUAL_AGENT_VERSION)
        auth = WindowsRemoteAuthExecutor(client)
        executor = LocalAgentExecutor(client, registry)
        delay = threading.Event()
        print(f"Agente OP380 em {ORIGIN}. O login SSW começa somente por solicitação na interface local.")
        try:
            while True:
                if not auth.run_once() and not executor.run_once():
                    delay.wait(local_settings.poll_seconds)
        finally:
            browser_transport.discard_all_browser_transports()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("provisionar", "autorizar-previa", "backend", "agent"))
    parser.add_argument("--usuario", help="Usuário SSW ROD que receberá a permissão neste ambiente")
    args = parser.parse_args()
    os.chdir(ROOT)
    configure()
    try:
        if args.mode == "provisionar":
            if not args.usuario:
                parser.error("--usuario é obrigatório no provisionamento.")
            provision(args.usuario)
        elif args.mode == "autorizar-previa":
            from modules.local_agent.repository import LocalAgentRepository
            from modules.local_agent.windows_credentials import load_config

            config = load_config(CONFIG)
            if config["server_url"] != ORIGIN:
                raise RuntimeError("O agente não pertence à homologação local.")
            LocalAgentRepository(DATABASE).change_permission(
                agent_id=config["agent_id"], identity_key=config["identity"],
                actor="homologacao-op380", task=OP380_AUTHORIZE, grant=True, ceiling=frozenset(TASKS),
            )
            print("Confirmação de prévia habilitada para o perfil local.")
        elif args.mode == "backend":
            import uvicorn

            uvicorn.run(app(), host=HOST, port=PORT, lifespan="off")
        else:
            run_agent()
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        raise SystemExit(f"Falha na homologação OP380 ({type(exc).__name__}). Confira a configuração local.") from None


if __name__ == "__main__":
    main()
