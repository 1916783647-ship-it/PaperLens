"""Column interpretation from original table structure and a small sourced glossary."""

import re
from decimal import Decimal

from .schema import Review

# Only the direction of the displayed measure is inherited, never its scale.
GLOSSARY = {
    "BLEU": (("BLEU",), "high", "https://aclanthology.org/P02-1040/"),
    "F1": (
        ("F1", "F-score", "Fscore"),
        "high",
        "https://scikit-learn.org/stable/modules/generated/sklearn.metrics.f1_score.html",
    ),
    "Accuracy": (
        ("accuracy", "Acc."),
        "high",
        "https://scikit-learn.org/stable/modules/generated/sklearn.metrics.accuracy_score.html",
    ),
    "ROUGE": (("ROUGE",), "high", "https://aclanthology.org/W04-1013/"),
}
NAMED = ("BLEU", "F1", "WER", "DCE", "Pearson", "ARI", "CHRF++", "entailment")
MARK = re.compile(r"([*†‡])\s+(?:denotes?|indicates?|means?|marks?)\b[^.!?]*", re.I)
BUDGET = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?[MK])\s+(parameters?|data)\b", re.I)


def mentions(text, word):
    return re.search(r"(?<![\w-])" + re.escape(word) + r"(?![\w-])", text, re.I)


def unit_of(header):
    if re.search(r"%|％|\bpercent(?:age)?\b", header, re.I):
        return "percent"
    match = re.search(r"[\[(]\s*(ms|s|kg|g|cm|m)\s*[\])]", header)
    if match:
        return match[1]
    if re.search(r"\b(count|counts|number of)\b|^#", header, re.I):
        return "count"
    if re.search(r"\((?:km|mm|mg|min|hours?|minutes?|bytes?|[kMG]B|USD|°C|Hz)\)", header, re.I):
        return "unsupported"
    return None


class Interpretation:
    def __init__(self, table):
        self.table = table
        task = table.task
        self.sources = {"table_caption": task["table_caption"], "context": task.get("context", "")}
        self.sources.update(
            {f"table_notes[{i}]": note for i, note in enumerate(task.get("table_notes", []))}
        )
        self.annotations = {
            m[1]: {"source": key, "quote": m[0]}
            for key, text in self.sources.items()
            for m in MARK.finditer(text)
        }
        self.blocks = []
        begin, title, header = 1, "", 0
        for i in range(1, table.height + 1):
            row = [c.text for c in table.row(i)]
            if len(row) < 2 or not row[-1] or not re.search(r"[A-Za-z]", row[-1]):
                continue
            if len(set(row)) == 1 or (row[0] == "[EMPTY]" and len(set(row[1:])) == 1):
                if begin <= i - 1:
                    self.blocks.append((begin, i - 1, title, header))
                title, begin, header = row[-1], i + 1, 0
                if (
                    row[0] == "[EMPTY]"
                    and i < table.height
                    and table.row(i + 1)[0].text == table.row(0)[0].text
                ):
                    begin, header = i + 2, i + 1
        if begin <= table.height:
            self.blocks.append((begin, table.height, title, header))
        self.columns = {}
        for lo, hi, title, header in self.blocks:
            for cell in table.row(header):
                self.columns[lo, cell.col] = self.describe(cell, lo, hi, title)

    def describe(self, cell, lo, hi, title):
        header, caption = cell.text, self.sources["table_caption"]
        sources = {"header": cell.ref}
        if title:
            marker = lo - 2 if cell.row else lo - 1
            sources["block"] = f"r{marker}c{cell.col}"
        # Resolve a named header before consulting document-level definitions.
        terms = {name: (name,) for name in NAMED}
        terms.update({name: entry[0] for name, entry in GLOSSARY.items()})
        named = {name for name, words in terms.items() if any(mentions(header, w) for w in words)}
        declared = {}
        for name in terms:
            for source, text in self.sources.items():
                for alias in re.finditer(
                    re.escape(name) + r"\s*\(([A-Za-z][A-Za-z0-9+-]*)\)", text, re.I
                ):
                    if mentions(header, alias[1]):
                        declared[name] = (alias[1], {"source": source, "quote": alias[0]})
        candidates = named or set(declared)
        metric, aliases, direction = header, [header], None
        if len(candidates) == 1:
            (metric,) = candidates
            aliases = list(terms[metric])
            if metric in declared:
                abbreviation, sources["alias"] = declared[metric]
                aliases.append(abbreviation)
        elif not candidates and cell.col > 1:
            # A caption describing an entire score matrix, or a domain explicitly
            # occurring as a categorical value, can identify a condition-only header.
            caption_names = {
                name for name, words in terms.items() if any(mentions(caption, w) for w in words)
            }
            siblings = self.table.row(cell.row)[1:]
            labelled = any(
                mentions(h.text, w) for h in siblings for words in terms.values() for w in words
            )
            condition_cells = [
                other.ref
                for i in range(lo, hi + 1)
                for other in self.table.row(i)
                if other.col != cell.col and other.text.casefold() == header.casefold()
            ]
            matrix = re.fullmatch(
                r"(?:Table\s+\d+\s*:\s*)?([\w-]+) scores? on [\w -]+[.]?", caption, re.I
            )
            scalar = re.compile(r"[+\-−]?\d+(?:\.\d+)?[*†‡]?|[-—–]")
            numeric = all(
                scalar.fullmatch(self.table.cells[f"r{i}c{cell.col}"].text) for i in range(lo, hi + 1)
            )
            uniform = matrix and all(
                scalar.fullmatch(self.table.cells[f"r{i}c{h.col}"].text)
                for h in siblings
                for i in range(lo, hi + 1)
            )
            if len(caption_names) == 1 and numeric and not labelled and (uniform or condition_cells):
                (candidate,) = caption_names
                if re.search(
                    r"^(?:Table\s+\d+\s*:\s*)?(?:Test\s+)?"
                    + re.escape(candidate)
                    + r"\s+(?:scores?\s+on|for)\b",
                    caption,
                    re.I,
                ):
                    metric, aliases = candidate, list(terms[candidate])
                    sources["metric"] = {
                        "source": "table_caption",
                        "quote": caption,
                        "condition_cells": condition_cells,
                    }
        family = re.search(r"\bROUGE\s*\((?:center|middle)\)", caption, re.I)
        if (
            not candidates
            and family
            and 1 < cell.col < len(self.table.row(cell.row))
            and re.fullmatch(r"R-(?:1|2|L)", header, re.I)
        ):
            metric, aliases = "ROUGE", [header, "ROUGE"]
            sources["metric"] = {"source": "table_caption", "quote": family[0]}
        if metric in GLOSSARY and (len(candidates) == 1 or "metric" in sources):
            _, direction, sources["definition"] = GLOSSARY[metric]
        unit = unit_of(header)
        if unit:
            sources["unit"] = cell.ref
        if (
            not unit
            and "alias" in sources
            and sources["alias"]["source"] == "table_caption"
            and re.search(
                re.escape(sources["alias"]["quote"]) + r"[^.;:]*?average percentages", caption, re.I
            )
        ):
            unit, sources["unit"] = "percent", "table_caption"
        if not unit and re.search(
            r"all the results except [“\"]([^”\"]+)[”\"] are shown in percentage", caption, re.I
        ):
            exception = re.search(r'except [“"]([^”"]+)', caption, re.I)[1].split()[-1]
            if cell.col > 1 and not mentions(header, exception):
                unit, sources["unit"] = "percent", "table_caption"
        high = "↑" in header
        low = "↓" in header
        # Source statements must name this metric, or describe a single measure table.
        for key, text in self.sources.items():
            for match in re.finditer(r"(higher|lower|larger|smaller) is better", text, re.I):
                clause = re.split(r"[.;\n]", text[: match.start()])[-1]
                if any(mentions(clause, x) for x in aliases) or (
                    not clause.strip(" :(") and len(self.table.row(0)) == 2
                ):
                    high |= match[1].lower() in ("higher", "larger")
                    low |= match[1].lower() in ("lower", "smaller")
                    sources["direction"] = key
        if high or low:
            direction = None if high == low else ("high" if high else "low")
            sources.setdefault("direction", cell.ref)
        elif not direction and re.search(r"best performance in the category is bold", caption, re.I):
            values, bold = [], []
            for i in range(lo, hi + 1):
                obs = self.table.cells[f"r{i}c{cell.col}"]
                if not re.fullmatch(r"[+-]?\d+(?:\.\d+)?", obs.text):
                    break
                values.append(Decimal(obs.text))
                if re.search(r"\[BOLD\]|<bold>", str(obs.raw), re.I):
                    bold.append((values[-1], obs.ref))
            else:
                if len(bold) == 1 and min(values) != max(values):
                    v, ref = bold[0]
                    direction = "high" if v == max(values) else "low" if v == min(values) else None
                    if direction:
                        sources["direction"] = ["table_caption", ref, f"r{lo}:r{hi}"]
        condition = title or header
        for alias in sorted(aliases, key=len, reverse=True):
            if alias != header and mentions(header, alias):
                condition = (title + " " + re.sub(re.escape(alias), "", header, flags=re.I)).strip()
                break
        return dict(
            raw_header=cell.raw,
            header_ref=cell.ref,
            metric=metric,
            aliases=aliases,
            condition=condition,
            rows=[lo, hi],
            direction=direction,
            unit=unit,
            scale="as displayed",
            ambiguous_metric=len(candidates) > 1,
            sources=sources,
        )

    def column(self, cell):
        for lo, hi, _, _ in self.blocks:
            if lo <= cell.row <= hi:
                return self.columns[lo, cell.col]
        raise Review("操作数引用了表内区块标题")

    def scalar_text(self, cell):
        text = cell.text
        if text and text[-1] in self.annotations:
            return text[:-1].rstrip(), self.annotations[text[-1]]
        return text, None

    def conditions(self, refs, text):
        """Return direct, same-row evidence for named budget / external data conditions."""
        evidence = []
        for m in BUDGET.finditer(text):
            field = (
                r"#P|parameters?" if m[2].lower().startswith("param") else r"External|(?:external )?data"
            )
            headers = [h for h in self.table.row(0) if re.fullmatch(field, h.text, re.I)]
            if len(headers) != 1:
                raise Review("无法定位条件列 " + m[0])
            h = headers[0]
            for ref in refs:
                c = self.table.cells[f"r{self.table.cells[ref].row}c{h.col}"]
                if c.text.casefold() != m[1].casefold():
                    raise Review(f"{c.ref} 与选行条件 {m[0]} 不符")
                evidence.extend([h.ref, c.ref])
        return list(dict.fromkeys(evidence))

    def unit_phrase(self, claim, quote, target, info):
        # Limit shared suffixes to a coordinated list of numbers with one named measure.
        from .numeric import NUMBER, TOKEN

        pattern = rf"(?<![\w.])({NUMBER}(?:\s*(?:,|\band\b)\s*{NUMBER})*)\s+([A-Za-z][A-Za-z0-9+-]*)(\s+points?)?\b"
        offset = claim.index(quote)
        for m in re.finditer(pattern, claim, re.I):
            if not any(
                t[1] == target and offset <= t.start() + m.start(1) < offset + len(quote)
                for t in TOKEN.finditer(m[1])
            ):
                continue
            name = m[2].casefold()
            if name in {a.casefold() for a in info["aliases"]} and info["metric"] in GLOSSARY:
                return m[0]
            if name in {x.casefold() for x in (*NAMED, *GLOSSARY)}:
                raise Review("目标值关联的指标与操作数列不一致")
        if re.search(r"\b(?:" + "|".join(map(re.escape, GLOSSARY)) + r")\s+points?\b", quote, re.I):
            raise Review("所选报告值与该指标点数短语没有直接关联")
        return quote
