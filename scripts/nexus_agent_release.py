"""Offline VPS administration for the agent release catalog."""
from __future__ import annotations

import argparse
import hashlib
from pathlib import Path

from modules.local_agent.releases import ReleaseStore


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path)
    commands = parser.add_subparsers(dest="action", required=True)
    publish = commands.add_parser("publish")
    publish.add_argument("installer", type=Path)
    publish.add_argument("--version", required=True)
    publish.add_argument("--minimum-version", required=True)
    publish.add_argument("--policy", choices=["optional", "recommended", "required"], required=True)
    publish.add_argument("--changelog", type=Path, required=True)
    publish.add_argument("--sha256", required=True)
    activate = commands.add_parser("activate")
    activate.add_argument("version")
    args = parser.parse_args()
    store = ReleaseStore(args.root)
    if args.action == "publish":
        if args.installer.name not in {"NexusAgentSetup.exe", f"NexusAgentSetup-{args.version}.exe"}:
            parser.error("Nome do instalador incompatível com a versão.")
        with args.installer.open("rb") as installer:
            digest = hashlib.file_digest(installer, "sha256").hexdigest()
            if digest.lower() != args.sha256.lower():
                parser.error("SHA-256 informado não corresponde ao instalador.")
            installer.seek(0)
            manifest = store.publish(installer, version=args.version, policy=args.policy,
                                     minimum_version=args.minimum_version,
                                     changelog=args.changelog.read_text(encoding="utf-8"), actor="vps-admin")
        print(f"Publicado {manifest['version']} SHA-256 {manifest['sha256']}")
    else:
        store.activate(args.version, actor="vps-admin")
        print(f"Ativado {args.version}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
