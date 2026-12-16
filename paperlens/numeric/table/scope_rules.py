"""Associate measurement declarations with their table scope."""

import re

from . import comparability, expressions

NDCG_ID = "glossary.NDCG"
NDCG_DEFINITION = (
    "Standard normalized discounted cumulative gain (NDCG) divides discounted gain by ideal "
    "discounted gain. Higher is better for this standard ranking metric, also when reported as "
    "a percentage. This convention supplies neither a conversion nor a definition for a custom "
    "measure. https://scikit-learn.org/stable/modules/generated/sklearn.metrics.ndcg_score.html"
)
NDCG = re.compile(r"(?<![\w-])(?:NDCG|normalized discounted cumulative gain)(?![\w-])", re.I)
LOCAL_DEFINITION = re.compile(
    r"\b(?:custom|modified|redefined|nonstandard|inverse|lower is better|stands for|"
    r"denotes|means|defined as)\b|(?:↓|1\s*[-−]\s*NDCG)",
    re.I,
)
TABLE_NUMBER = re.compile(r"^\s*Table\s+[\w.-]+\s*[:.]\s*", re.I)
SCOPE_LIMIT = re.compile(
    r"\b(?:only|except|excluding|respectively|subset|selected|first|last|leftmost|"
    r"rightmost|middle|remaining|upper|lower)\b|\b(?:row|col(?:umn)?)\s*\d",
    re.I,
)
GLOBAL_DECLARATION = re.compile(
    r"^(?:(?:this|the) table (?:reports|shows|gives)|all (?:(?:method|score|result|numeric) )?"
    r"(?:columns|values|scores|results|cells) (?:report|show|give|use|measure|are))\s+",
    re.I,
)
SELECTOR_HEADER = {"source", "target", "split", "stage", "phase", "dataset", "domain"}
UNIT_DECLARATION = re.compile(
    r"(?:\(|\bin\s+|\bunits?\s+(?:of\s+)?)(ms|s|kg|g|cm|m|seconds?|milliseconds?|"
    r"kilograms?|grams?|centimeters?|meters?)\b",
    re.I,
)


def documents(table):
    return {
        name: text
        for name, text in table.metrics.sources.items()
        if name in {"table_caption", "context"} or name.startswith("table_notes[")
    }


def standard_ndcg(table):
    passages = [*documents(table).values(), *(c.text for c in table.row(0))]
    named = [text for text in passages if NDCG.search(text)]
    if not named or any(LOCAL_DEFINITION.search(t) for t in named):
        return False
    # A different expansion in the paper supersedes a library's homonymous acronym.
    for text in named:
        for expansion in re.finditer(r"([A-Za-z][A-Za-z -]+)\s*\(NDCG\)", text, re.I):
            label = expansion[1].strip().casefold()
            if label not in {"performance", "results", "scores"} and not label.endswith(
                "normalized discounted cumulative gain"
            ):
                return False
    return (
        any(
            NDCG.fullmatch(c.text.strip("% ")) or re.fullmatch(r"NDCG@\d+%?", c.text, re.I)
            for c in table.row(0)
        )
        or any(declaration(key, value) for key, value in documents(table).items() if NDCG.search(value))
        or any(re.search(r"normalized discounted cumulative gain", t, re.I) for t in named)
    )


def measure_names(text):
    terms = {comparability.metric_name(m[0]) for m in comparability.METRIC.finditer(text)}
    if re.search(r"\baccuracies\b", text, re.I):
        terms.add("accuracy")
    if NDCG.search(text):
        terms.add("ndcg")
    return terms


def declaration(source, text):
    """Read a heading or an explicit whole-table declaration; an incidental mention is insufficient."""
    title = TABLE_NUMBER.sub("", text.strip())
    first = re.split(r"[.;\n]", title, maxsplit=1)[0].strip()
    global_statement = GLOBAL_DECLARATION.match(first)
    if global_statement:
        first = first[global_statement.end() :]
    elif source != "table_caption":
        return None
    names = measure_names(first)
    if len(names) != 1:
        return None
    (name,) = names
    # Declarative titles such as "Accuracy of ..." and "Performance (NDCG%) on ...".
    term = r"accurac(?:y|ies)" if name == "accuracy" else re.escape(name)
    if name == "ndcg":
        term = r"(?:NDCG|normalized discounted cumulative gain)"
    display = rf"(?:{term})(?:@\d+)?(?:\s*%)?"
    if not re.match(
        rf"^(?:{display}(?:\s+scores?)?|(?:performance|results?)\s*\(\s*{display}\s*\))"
        r"(?:$|\s+(?:of|on|in|for|across|by|over|with)\b)",
        first,
        re.I,
    ):
        return None
    return name, first


def comparison_scope(table, operands):
    """Find one candidate measure and the positions needed to substantiate it for this check."""
    docs = documents(table)
    named = set().union(*(measure_names(t) for t in docs.values()))
    if len(named) != 1 or any(SCOPE_LIMIT.search(t) for t in docs.values()):
        return None
    text = " ".join(docs.values())
    scales = {
        "".join(m[0].split()).replace("–", "-").replace("—", "-").casefold()
        for m in expressions.SCALE.finditer(text)
    }
    phases = {m[0][:3].casefold() for m in expressions.PHASE.finditer(text)}
    unit_names = {
        "second": "s",
        "millisecond": "ms",
        "kilogram": "kg",
        "gram": "g",
        "centimeter": "cm",
        "meter": "m",
    }
    units = {
        unit_names.get(m[1].casefold().rstrip("s"), m[1].casefold())
        for m in UNIT_DECLARATION.finditer(text)
    }
    if any(len(markers) > 1 for markers in (scales, phases, units)):
        # A table-wide declaration cannot establish which of several scales, phases or
        # units applies to a field. Keep the arithmetic until field-level evidence exists.
        return None
    (metric,) = named
    if metric == "ndcg" and not standard_ndcg(table):
        return None
    headers = {o["header_ref"] for o in operands}
    if len(headers) < 2:
        return None
    # An explicit quantity in a selected field or on its metric axis outranks the caption.
    if any(o["measures"] and set(o["measures"]) != {metric} for o in operands):
        return None
    fixed_fields = re.compile(r"\b(?:id|size|count|parameters?|samples?|rank|cost)\b|^#", re.I)
    if any(fixed_fields.search(o["header"]) for o in operands):
        return None
    headings = table.row(table.cells[next(iter(headers))].row)
    rows = sorted({table.cells[o["cell"]].row for o in operands})
    alternatives = []
    for source, text in docs.items():
        offer = declaration(source, text)
        if not offer:
            continue
        _, clause = offer
        # A declaration naming only particular fields cannot be broadcast to unrelated columns.
        referenced = {
            h.ref
            for h in headings
            if h.text
            and re.search(r"(?<!\w)" + re.escape(h.text.rstrip("†‡*")) + r"(?!\w)", clause, re.I)
        }
        if referenced and not headers <= referenced:
            continue
        outside = False
        for field in headings:
            if field.text.casefold() not in SELECTOR_HEADER:
                continue
            values = {table.cells[f"r{i}c{field.col}"].text for i in range(1, table.height + 1)}
            named_values = {
                v
                for v in values
                if v.strip() and re.search(r"(?<!\w)" + re.escape(v) + r"(?!\w)", clause, re.I)
            }
            if named_values and any(
                table.cells[f"r{i}c{field.col}"].text not in named_values for i in rows
            ):
                outside = True
                break
        if outside:
            continue
        alternatives.append(source)
    if not alternatives:
        return None
    row_groups = []
    for row in rows:
        cells = {o["cell"] for o in operands if table.cells[o["cell"]].row == row}
        selectors = [
            table.row(row)[h.col - 1].ref for h in headings if h.text.casefold() in SELECTOR_HEADER
        ]
        # A data coordinate locates the row directly; named selectors ground it explicitly.
        for selector in selectors or [f"r{row}c1"]:
            row_groups.append(sorted(cells | {selector}))
    groups = [[h] for h in sorted(headers)] + row_groups + [sorted(alternatives)]
    return dict(
        metric=metric,
        headers=sorted(headers),
        rows=rows,
        documents=sorted(alternatives),
        source_groups=groups,
    )
