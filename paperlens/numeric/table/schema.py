"""Table, cell coordinates and model input fields."""

import math
import re
from dataclasses import dataclass
from typing import Any


class Invalid(ValueError):
    """Malformed input, model plan or model response."""


class Review(ValueError):
    """Well-formed task for which evidence is insufficient."""


MARKUP = re.compile(r"\[(?:/?BOLD|/?ITALIC|CONTINUE)\]|</?(?:b|i|strong|em|bold|italic)>", re.I)


def clean(value):
    return " ".join(MARKUP.sub("", "" if value is None else str(value)).split())


@dataclass(frozen=True)
class Cell:
    row: int
    col: int
    raw: Any
    text: str

    @property
    def ref(self):
        return f"r{self.row}c{self.col}"

    @property
    def original(self):
        # Zero-based offsets inside NumericTask; header uses its own source field.
        if self.row == 0:
            return ["table_column_names", self.col - 1]
        return ["table_content_values", self.row - 1, self.col - 1]


class Table:
    def __init__(self, task):
        if not isinstance(task, dict):
            raise Invalid("task must be an object")
        for key in ("task_id", "table_id", "claim", "table_caption"):
            if not isinstance(task.get(key), str) or (key != "table_caption" and not task[key].strip()):
                raise Invalid(f"invalid {key}")
        if not isinstance(task.get("source"), dict) or not isinstance(task.get("context", ""), str):
            raise Invalid("invalid source/context")
        notes = task.get("table_notes", [])
        if not isinstance(notes, list) or not all(isinstance(n, str) for n in notes):
            raise Invalid("invalid table_notes")
        header, rows = task.get("table_column_names"), task.get("table_content_values")
        if not isinstance(header, list) or not header or not isinstance(rows, list):
            raise Invalid("invalid table dimensions")
        self.task, self.cells, self.height = task, {}, len(rows)
        for i, row in enumerate([header, *rows]):
            if not isinstance(row, list) or len(row) != len(header):
                raise Invalid(f"row {i} width differs from header")
            for j, raw in enumerate(row, 1):
                if type(raw) not in (type(None), str, float, int) or (
                    type(raw) is float and not math.isfinite(raw)
                ):
                    raise Invalid(f"invalid scalar at r{i}c{j}")
                cell = Cell(i, j, raw, clean(raw))
                self.cells[cell.ref] = cell
        from .metrics import Interpretation

        self.claim = clean(task["claim"])
        self.metrics = Interpretation(self)
        from .object_index import TableObjectIndex

        self.object_index = TableObjectIndex(self)

    def model_input(self):
        # Never serialize the task, dataset row, source dict or gold annotations wholesale.
        return {
            "claim": self.claim,
            "columns": list(self.metrics.columns.values()),
            "annotations": self.metrics.annotations,
            "table_caption": self.task["table_caption"],
            "table_notes": self.task.get("table_notes", []),
            "context": self.task.get("context", ""),
            "table": [
                [{"id": c.ref, "text": c.text} for c in self.row(i)] for i in range(self.height + 1)
            ],
        }

    def row(self, i):
        return [self.cells[f"r{i}c{j}"] for j in range(1, len(self.task["table_column_names"]) + 1)]

    def structural_context(self, refs):
        """Coordinates that identify the row and column of each selected operand."""
        context = {"r0c1"}
        for ref in refs:
            cell = self.cells[ref]
            context.update((f"r{cell.row}c1", f"r0c{cell.col}"))
            for lo, hi, _, hdr in self.metrics.blocks:
                if lo <= cell.row <= hi:
                    info = self.metrics.columns[lo, cell.col]
                    context.add(info["header_ref"])
                    if "block" in info["sources"]:
                        context.add(info["sources"]["block"])
                    break
        return sorted(context, key=lambda ref: (self.cells[ref].row, self.cells[ref].col))
