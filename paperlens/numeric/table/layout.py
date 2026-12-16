"""Recognize secondary headers and select rows for column extrema."""

import re
from itertools import groupby

from . import numeric
from .object_index import IDENTITY_HEADER


def normalize_scalar(text):
    """Allow a separated unary minus only if the complete result is a scalar."""
    match = re.match(r"^([-−])\s+(?=\d)", text)
    if match:
        joined = match[1] + text[match.end() :]
        if numeric.SCALAR.fullmatch(joined.replace("％", "%")):
            return joined
    return text


def secondary_header(headers, row):
    # Require a repeated identity heading *and* parallel subcolumns under
    # distinct parent labels. A nonnumeric display or italics alone prove nothing.
    if not IDENTITY_HEADER.fullmatch(headers[0].text) or row[0].text != headers[0].text:
        return False
    parents = [re.sub(r"\.\d+$", "", h.text) for h in headers[1:]]
    groups = []
    for _, children in groupby(zip(parents, row[1:]), key=lambda pair: pair[0]):
        labels = [c.text for _, c in children]
        if (
            len(labels) < 2
            or len(set(labels)) != len(labels)
            or not all(re.fullmatch(r"[A-Za-z][\w-]*", label) for label in labels)
        ):
            return False
        groups.append(labels)
    return len(groups) >= 2 and all(labels == groups[0] for labels in groups[1:])


def extreme_scope(table, col):
    reasons = {}
    for first, _, _, header_row in table.metrics.blocks:
        if header_row:
            reasons[header_row] = "表格区块已有表头行"
        headers = table.row(header_row)
        if secondary_header(headers, table.row(first)):
            reasons[first] = "身份列表头重复，多个指标组下具有相同的有序子表头"
    candidates, skipped = [], []
    primary = [c.text for c in table.row(0)]
    for i in range(1, table.height + 1):
        cell = table.cells[f"r{i}c{col}"]
        reason = reasons.get(i)
        if reason is None and IDENTITY_HEADER.fullmatch(primary[0]):
            if [c.text for c in table.row(i)] == primary:
                reason = "完整行与原始表头一致"
        if reason:
            skipped.append(dict(cell=cell.ref, raw=cell.raw, display=cell.text, reason=reason))
        else:
            candidates.append(cell.ref)
    return candidates, skipped
