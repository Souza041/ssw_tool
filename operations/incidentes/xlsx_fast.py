"""Grava bases tabulares grandes sem manter uma segunda árvore de células na memória."""

from datetime import date, datetime

import pandas as pd
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell


def save_table(frame: pd.DataFrame, path) -> None:
    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet("Sheet1")
    sheet.append([str(column) for column in frame.columns])
    for values in frame.itertuples(index=False, name=None):
        row = []
        for value in values:
            if value is None or (not isinstance(value, (list, dict)) and pd.isna(value)):
                row.append(None)
            elif isinstance(value, str) and value.startswith("="):
                cell = WriteOnlyCell(sheet, value=value)
                cell.data_type = "s"
                row.append(cell)
            elif isinstance(value, (str, int, float, bool, date, datetime)):
                row.append(value)
            else:
                row.append(str(value))
        sheet.append(row)
    workbook.save(path)
