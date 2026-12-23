"""Diagnóstico somente leitura da OP380: compara a resposta do SSW entre filiais.

Abre um Chromium próprio, espera o login humano e repete exatamente a consulta do agente
para cada unidade. Nenhuma gravação é possível: o cliente recusa qualquer outro formulário.
Os corpos ficam protegidos por DPAPI; o relatório não traz cookies, credenciais nem valores.
"""

import argparse
import base64
from datetime import datetime
import json
import re
import secrets
from pathlib import Path

from operations.op380 import BudgetUnitMismatch, UNITS, consult, shape
from ssw.domains import normalize_domain

DIAGNOSTICS = Path(__file__).resolve().parents[1] / "diagnostics" / "op380"
FIELDS = ("ano_busca", "unid_busca", "unidadeunid_busca", "ano_replica", "seq_orcamento", "ano", "cod_fil_pgto")
SHOWN = {"ano_busca", "unid_busca", "ano_replica", "ano", "cod_fil_pgto"}


class ReadOnlyClient:
    def __init__(self, client, save):
        self.client, self.save, self.steps = client, save, []

    def post(self, path, data, retries):
        act = data.get("act")
        kind = {("/bin/menu01", "TRO"): "menu", ("/bin/ssw1155", None): "abertura",
                ("/bin/ssw1155", "ENV"): "grade"}.get((path, act))
        if kind is None:
            raise RuntimeError("Requisição fora do diagnóstico somente leitura.")
        response = self.client.post(path, data, retries=1)
        self.save(kind, response.content)
        self.steps.append({"etapa": kind, "enviado": {
            key: value if key in SHOWN | {"act", "f2", "f3", "sequencia"} else shape(value)
            for key, value in data.items() if key != "dummy"}, "http": response.status_code,
            **describe(response.content.decode("iso-8859-1"))})
        return response


def describe(html):
    """Estrutura da resposta, com números e nomes reduzidos ao formato."""
    found = {}
    for tag in re.findall(r"<input\b[^>]*>", html, re.I):
        name = re.search(r"\bname=[\"']?(\w+)", tag, re.I)
        if name and name[1] in FIELDS:
            value = re.search(r"\bvalue=\"([^\"]*)\"|\bvalue=([^\s>]*)", tag, re.I)
            text = (value[1] or value[2] or "") if value else ""
            found.setdefault(name[1], []).append(text if name[1] in SHOWN else shape(text))
    blocks = re.findall(r"<xml\s+id=[\"']xmlsr[\"']\s*>(.*?)</xml\s*>", html, re.I | re.S)
    rows = re.findall(r"<r>(.*?)</r>", blocks[0], re.S) if blocks else []
    cells = [re.findall(r"<(f\d+)\s*/?>(?:(.*?)</\1>)?", row, re.S) for row in rows]
    months = {f"f{i}" for i in range(2, 14)}
    result = {
        "bytes": len(html), "campos": found, "grades_xml": len(blocks), "eventos": len(rows),
        "colunas": sorted({len(row) for row in cells}),
        "formatos_meses": sorted({shape(v) for row in cells for k, v in row if k in months})[:20],
        "formatos_evento_seq": sorted({shape(v) for row in cells for k, v in row if k in {"f0", "f14"}})[:20],
        "unidade_exibida": re.findall(r"Unidade:\s*</div>\s*<div\b[^>]*>\s*([^<]{0,20}?)\s*</div>", html, re.I),
        "dominio_exibido": re.findall(r"Dom&iacute;nio:\s*<b>\s*(\w+)\s*</span>&nbsp;(\w+)", html),
        "inclusao_registrada": bool(re.search(r"Inclus&atilde;o:</div>\s*<div\b[^>]*>\s*[^<\s]", html)),
    }
    if len(html) < 1500:
        plain = re.sub(r"(?:&nbsp;|\s)+", " ", re.sub(r"<[^>]*>", " ", html)).strip()
        result["mensagem"] = re.sub(r"\d", "9", plain)[:300]
    return result


def diagnose(client, units, year, save):
    report = []
    for unit in units:
        reader = ReadOnlyClient(client, lambda kind, body, unit=unit: save(unit, kind, body))
        entry = {"unidade": unit, "exercicio": year}
        try:
            grid = consult(reader, unit, year)
            entry.update(resultado="ACEITA", eventos=len(grid["rows"]), filial=grid["branch"])
        except (BudgetUnitMismatch, ValueError) as exc:
            entry.update(resultado="REJEITADA", motivo=getattr(exc, "reason", type(exc).__name__),
                         detalhe=getattr(exc, "detail", ""), mensagem=str(exc))
        entry["etapas"] = reader.steps
        report.append(entry)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dominio", required=True)
    parser.add_argument("--usuario", required=True)
    parser.add_argument("--unidade-sessao", required=True)
    parser.add_argument("--unidades", nargs="+", choices=UNITS, required=True)
    parser.add_argument("--ano", type=int, required=True)
    parser.add_argument("--espera", type=int, default=900, help="Segundos para concluir o login.")
    args = parser.parse_args()

    from modules.local_agent.windows_credentials import protect_token
    from scripts.capturar_op380 import ORIGIN, proxy_config
    from ssw import browser_transport
    from ssw.client import SSWClient

    proxy = proxy_config()
    browser_transport._individual_proxy_provider = lambda: proxy
    folder = DIAGNOSTICS / f"{datetime.now():%Y%m%d-%H%M%S}-diagnostico"
    folder.mkdir(parents=True)

    def save(unit, kind, body):
        with (folder / "corpos-privados.dpapi.jsonl").open("a", encoding="ascii") as stream:
            stream.write(json.dumps({"unidade": unit, "etapa": kind,
                                     "dpapi": protect_token(base64.b64encode(body).decode("ascii"))}) + "\n")

    domain, binding = normalize_domain(args.dominio), secrets.token_urlsafe(48)
    print("Faça o login na janela do SSW. As consultas começam sozinhas.", flush=True)
    try:
        transport = browser_transport.authenticated_browser_transport(
            domain=domain, user=args.usuario, unit=args.unidade_sessao, base_url=ORIGIN,
            timeout_seconds=args.espera, session_binding=binding)
        client = SSWClient(dominio=domain, usuario=args.usuario, unidade=transport.observed_unit,
                           auth_mode="browser", session_binding=binding)
        client.base_url, client.session = ORIGIN, transport
        report = {"dominio": domain, "unidade_sessao": transport.observed_unit,
                  "consultas": diagnose(client, args.unidades, args.ano, save)}
    finally:
        browser_transport.discard_all_browser_transports()
    (folder / "relatorio.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    for item in report["consultas"]:
        print(item["unidade"], item["resultado"], item.get("motivo", ""), item.get("detalhe", ""), flush=True)
    print(f"Relatório: {folder / 'relatorio.json'}")


if __name__ == "__main__":
    main()
