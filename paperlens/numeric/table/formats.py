"""Source-backed, explicitly selected readings of a single original table cell."""

import re
from decimal import localcontext

from . import expressions
from .schema import MARKUP, Review

NUM = expressions.NUMBER
AMOUNT = re.compile(rf"(?P<mantissa>{NUM})\s*(?P<multiplier>[KMB])")
POWERS = {"K": 3, "M": 6, "B": 9}
PART = re.compile(rf"(?P<number>{NUM})(?P<unit>\s*[%％])?")
ERROR = re.compile(
    rf"\s*(?P<center>{NUM})\s*(?P<center_unit>[%％]?)\s*"
    rf"(?P<paren>\()?\s*±\s*(?P<error>{NUM})\s*(?P<error_unit>[%％]?)\s*(?(paren)\))\s*"
)
ALIASES = {
    "exact match": "EM",
    "em": "EM",
    "f1-score": "F1",
    "f1 score": "F1",
    "f1": "F1",
    "accuracy": "Accuracy",
    "acc": "Accuracy",
    "precision": "Precision",
    "recall": "Recall",
    "bleu": "BLEU",
    "wer": "WER",
    "cer": "CER",
    "rouge-1": "ROUGE-1",
    "rouge-2": "ROUGE-2",
    "rouge-l": "ROUGE-L",
    "auc": "AUC",
}
LABEL = "(?:" + "|".join(re.escape(x) for x in sorted(ALIASES, key=len, reverse=True)) + ")"
ORDER = rf"(?P<order>{LABEL}(?:\s*/\s*{LABEL})+)"
DIRECT = re.compile(rf"(?:{ORDER})(?:\s*[\[(]?[%％][\])]?)?", re.I)
IN_HEADER = re.compile(rf"^[^()/]+\(\s*{ORDER}\s*\)\s*(?:[%％])?$", re.I)
PARAMETER = re.compile(
    r"(?:#\s*)?(?:(?:model|trainable|total)\s+)?param(?:eter)?s?(?:\s+count)?|"
    r"(?:number|count)\s+of\s+(?:model\s+|trainable\s+)?parameters",
    re.I,
)


def parameter_sources(table, cell):
    info = table.metrics.column(cell)
    header = table.cells[info["header_ref"]].text
    if PARAMETER.fullmatch(header):
        return [info["header_ref"]]
    if header.casefold() == "#p":
        explicit = []
        budget = []
        for path, text in table.metrics.sources.items():
            for declaration in re.finditer(
                r"#P[”\"']?\s*(?:is\b|denotes\b|means\b|:|=)\s*([^.;\n]+)", text, re.I
            ):
                if not re.match(
                    r"(?:the\s+)?(?:(?:total\s+)?(?:number|count)\s+of\s+)?(?:model\s+)?parameters?\b",
                    declaration[1],
                    re.I,
                ):
                    return []
                explicit.append(path)
            if re.search(r"(?:number of parameters|parameter count)\s*\(\s*#P\s*\)", text, re.I):
                explicit.append(path)
            if path == "table_caption" and re.search(
                r"\b(?:parameter budget|parameter counts?)\b", text, re.I
            ):
                budget.append(path)
        if explicit or budget:
            return [info["header_ref"], *sorted(set(explicit or budget))]
    return []


def component_order(table, cell):
    """Read a named order from the selected header or an expressly scoped source sentence."""
    info = table.metrics.column(cell)
    h = table.cells[info["header_ref"]]
    definitions = []
    header = DIRECT.fullmatch(h.text) or IN_HEADER.fullmatch(h.text)
    documents = [text for ref, text in table.metrics.sources.items() if ref != "context"]
    competing = {
        tuple(ALIASES[w.strip().casefold()] for w in m["order"].split("/"))
        for text in documents
        for m in re.finditer(ORDER, text, re.I)
    }
    restricted = any(re.search(r"\b(?:only|except|respectively)\b", text, re.I) for text in documents)
    if header:
        definitions.append((header["order"], h.ref))
    for ref, text in table.metrics.sources.items():
        if ref == "context":  # only the table and its own notes declare composite cell syntax
            continue
        for sentence in re.split(r"[.;\n]", text):
            s = re.sub(r"^Table\s+\d+\s*:\s*", "", sentence.strip(), flags=re.I)
            # A caption may lead with its score format and then identify the dataset.
            # Exclude partial-scope phrases and competing per-column conventions.
            global_decl = re.fullmatch(rf"(?:{ORDER})(?:\s+on\s+[\w -]+(?:\s+dataset)?)?", s, re.I)
            if global_decl is None:
                global_decl = re.fullmatch(
                    rf"(?:all\s+)?(?:scores?|results?|cells?|values?)\s+(?:(?:are\s+)?(?:reported|shown|given)\s+as|"
                    rf"use|show|report|contain)\s+{ORDER}(?:\s+in\s+(?:this|that)\s+order)?",
                    s,
                    re.I,
                )
            local = re.fullmatch(
                rf"(?:the\s+)?{re.escape(h.text)}(?:\s+column)?\s*(?:reports?|contains?|shows?|uses?|:|=)\s*"
                rf"{ORDER}(?:\s+in\s+(?:this|that)\s+order)?",
                s,
                re.I,
            )
            if local:
                definitions.append((local["order"], ref))
            elif global_decl:
                # An explicit standalone metric/quantity in this column cannot inherit a global pair.
                if not header and (
                    restricted
                    or len(competing) > 1
                    or "/" in h.text
                    or expressions.METRIC_NAME.search(h.text)
                    or PARAMETER.fullmatch(h.text)
                    or h.text.startswith("#")
                    or expressions.RATE_UNIT.search(h.text)
                ):
                    continue
                if not header and any(
                    re.search(
                        r"(?<![\w])" + re.escape(other.text) + r"(?![\w])",
                        global_decl[0][global_decl.end("order") :],
                        re.I,
                    )
                    for other in table.row(h.row)
                    if other.col != h.col and other.text.strip()
                ):
                    continue
                definitions.append((global_decl["order"], ref))
    # Unfamiliar names need an explicit component declaration; a slash in a unit is insufficient.
    atom = r"[A-Za-z][A-Za-z0-9_-]{0,30}"
    sequence = rf"(?P<order>{atom}(?:\s*/\s*{atom})+)"
    sources = [
        (h.ref, h.text),
        *((key, s) for key, s in table.metrics.sources.items() if key != "context"),
    ]
    for path, text in sources:
        for sentence in re.split(r"[.;\n]", text):
            prefix = (
                r"(?:score\s+)?components?"
                if path == h.ref
                else rf"(?:{re.escape(h.text)}(?:\s+column)?|all\s+score)\s+components?"
            )
            m = re.fullmatch(rf"{prefix}\s*(?::|=|\bare\b)\s*{sequence}", sentence.strip(), re.I)
            if m:
                definitions.append((m["order"], path))
    orders = {
        tuple(ALIASES.get(word.strip().casefold(), word.strip().casefold()) for word in order.split("/"))
        for order, _ in definitions
    }
    if len(orders) != 1:
        raise Review(f"{cell.ref}: component order is absent, ambiguous or not scoped to this column")
    (labels,) = orders
    if len(set(labels)) != len(labels):
        raise Review(f"{cell.ref}: a component name is repeated")
    return labels, [{"source": ref, "quote": order} for order, ref in definitions]


def fragment(text, match, key):
    start, end = match.span(key)
    return dict(text=text[start:end], raw_span=[start, end])


def error_convention(table, cell):
    """Only explicit table-wide or selected-header declarations identify an uncertainty type."""
    header_ref = table.metrics.column(cell)["header_ref"]
    names = {
        "sd": "standard_deviation",
        "std": "standard_deviation",
        "standard deviation": "standard_deviation",
        "se": "standard_error",
        "sem": "standard_error",
        "standard error": "standard_error",
    }
    term = "|".join(names)
    declarations = {}
    for m in re.finditer(rf"\bmean\s*±\s*(?P<t>{term})\b", table.cells[header_ref].text, re.I):
        declarations[header_ref] = names[m["t"].lower()]
    for path, text in table.metrics.sources.items():
        if path == "context":
            continue
        for part in re.split(r"[.;\n]", text):
            m = re.fullmatch(
                rf"(?:all\s+)?(?:values|scores|results)\s+are\s+(?:reported\s+as\s+)?"
                rf"mean\s*±\s*(?P<t>{term})",
                part.strip(),
                re.I,
            )
            if m:
                declarations[path] = names[m["t"].lower()]
    kinds = set(declarations.values())
    return (next(iter(kinds)) if len(kinds) == 1 else "unknown"), list(declarations)


def scaled(text, match):
    token = match["mantissa"]
    n, _ = expressions.parse_number(token)
    if n < 0:
        raise Review("A parameter count must be nonnegative")
    suffix = match["multiplier"]
    with localcontext() as ctx:
        ctx.prec = 256
        value = n.scaleb(POWERS[suffix])
    if value != value.to_integral_value():
        raise Review("A normalized parameter count must be integral")
    return dict(
        mantissa=token,
        multiplier=suffix,
        factor=str(10 ** POWERS[suffix]),
        dimension="parameter_count",
        normalized=str(value),
        displayed_decimal_places=max(0, -n.as_tuple().exponent),
        raw_span=list(match.span()),
        text=text[match.start() : match.end()],
    )


def read_format(table, cell, requested):
    """Return (scalar display for calculation, provenance), or None for an ordinary scalar."""
    raw = str(cell.raw)
    # Erase supported markup at fixed width: all offsets below address the raw Unicode cell.
    text = MARKUP.sub(lambda m: " " * len(m[0]), raw)
    amount = AMOUNT.fullmatch(text.strip())
    if amount:
        if requested is not None:
            raise Review(f"{cell.ref}: parameter count has no component selector")
        refs = parameter_sources(table, cell)
        if not refs:
            raise Review(f"{cell.ref}: uppercase suffix has no unambiguous parameter-count source")
        value = scaled(text.strip(), amount)
        delta = len(text) - len(text.lstrip())
        value["raw_span"] = [i + delta for i in value["raw_span"]]
        return value["normalized"], dict(format="scaled_count", **value, source_refs=refs)
    if requested is None:
        return None
    if not isinstance(requested, str) or not requested.strip():
        raise Review("component must be a nonempty name")
    error = ERROR.fullmatch(text)
    if error:
        choice = requested.casefold()
        if choice not in ("center", "error"):
            raise Review(f"{cell.ref}: select center or error; the ± notation does not name a statistic")
        if expressions.parse_number(error["error"])[0] < 0:
            raise Review(f"{cell.ref}: a negative error magnitude is invalid")
        # A symbol after the uncertainty is shared by the pair; both parts are on the same scale.
        unit = "%" if error["center_unit"] or error["error_unit"] else ""
        kind, refs = error_convention(table, cell)
        return error[choice] + unit, dict(
            format="uncertainty",
            selected=choice,
            center=fragment(text, error, "center"),
            error=fragment(text, error, "error"),
            error_kind=kind,
            notation="±",
            unit_suffix=unit,
            source_refs=[cell.ref, *refs],
        )
    if "/" not in text:
        raise Review(f"{cell.ref}: named component unavailable in this cell")
    labels, sources = component_order(table, cell)
    matches = []
    for segment in re.finditer(r"[^/]+", text):
        token = segment[0].strip()
        m = PART.fullmatch(token)
        if m is None:
            raise Review(f"{cell.ref}: malformed or missing composite component")
        start = segment.start() + len(segment[0]) - len(segment[0].lstrip())
        matches.append((token, [start, start + len(token)], bool(m["unit"])))
    if len(matches) != len(labels) or text.count("/") + 1 != len(labels):
        raise Review(f"{cell.ref}: displayed value count and documented component order differ")
    if len({suffix for _, _, suffix in matches}) > 1:
        raise Review(f"{cell.ref}: mixed or implicit component unit suffixes")
    selected = ALIASES.get(requested.strip().casefold(), requested.strip().casefold())
    if selected not in labels:
        raise Review(f"{cell.ref}: requested component {requested!r} is not in {labels}")
    i = labels.index(selected)
    value, span, _ = matches[i]
    return value, dict(
        format="metric_tuple",
        selected=selected,
        index=i,
        names=list(labels),
        raw_span=span,
        text=raw[span[0] : span[1]],
        declarations=sources,
        source_refs=sorted({s["source"] for s in sources}),
    )
