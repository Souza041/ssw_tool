"""Gera o XLSX mínimo da homologação real multipáginas da OP380.

A planilha contém uma única aba ``<UNIDADE> Orç <ANO>`` no formato importado pelo Budget
Center, com o acréscimo informado em um mês de cada evento escolhido. Os demais eventos
da grade do SSW ficam fora da planilha e permanecem intactos. Nenhum acesso à rede.

Exemplo (eventos na 1ª e na 2ª página da grade CWB/2030):

    python -B -m scripts.gerar_planilha_teste_op380 --unidade CWB --ano 2030 \
        --evento 5089 --evento 5701 --mes FEV --valor 0.01 --saida op380-multipagina-cwb-2030.xlsx
"""

import argparse
from decimal import Decimal
from pathlib import Path

from openpyxl import Workbook

from operations.op380 import MONTHS, UNITS, import_workbook


def build(unit, year, events, month, value):
    book = Workbook()
    sheet = book.active
    sheet.title = f"{unit} Orç {year}"
    sheet.append([None] * 9 + [unit])
    sheet.append(["EVENTO", "DESCRIÇÃO DO EVENTO", *(f"{m}/{year % 100:02d} PREV." for m in MONTHS)])
    for event in events:
        sheet.append([int(event), f"Homologação multipáginas {event}",
                      *(float(value) if m == month else 0 for m in MONTHS)])
    return book


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--unidade", required=True, choices=UNITS)
    parser.add_argument("--ano", required=True, type=int)
    parser.add_argument("--evento", required=True, action="append", help="Código do evento; repita por página.")
    parser.add_argument("--mes", required=True, choices=MONTHS)
    parser.add_argument("--valor", default="0.01")
    parser.add_argument("--saida", required=True, type=Path)
    args = parser.parse_args()
    value = Decimal(args.valor)
    if not Decimal("0.01") <= value <= Decimal("1.00") or value != value.quantize(Decimal("0.01")):
        parser.error("Use um acréscimo de teste entre 0,01 e 1,00.")
    if len(args.evento) < 2 or len(set(args.evento)) != len(args.evento) or not all(e.isdigit() for e in args.evento):
        parser.error("Informe ao menos dois eventos numéricos distintos, em páginas diferentes da grade.")
    if args.saida.exists():
        parser.error("O arquivo de saída já existe.")
    build(args.unidade, args.ano, args.evento, args.mes, value).save(args.saida)
    _, units = import_workbook(args.saida.read_bytes(), args.ano)
    if list(units) != [args.unidade] or units[args.unidade]["errors"]:
        args.saida.unlink()
        parser.exit(1, "A planilha gerada não passou na importação OP380.\n")
    print(f"{args.saida}: {args.unidade}/{args.ano}, {len(args.evento)} eventos, {args.mes} +{value}.")


if __name__ == "__main__":
    main()
