"""Table-local identity evidence. Built without a claim, plan, labels or score comparisons."""

import re
from collections import defaultdict
from dataclasses import dataclass, replace
from types import MappingProxyType

from .schema import MARKUP, Cell, clean


@dataclass(frozen=True)
class Source:
    path: str
    # Unicode offsets in the original string; non-string scalars have no text span.
    span: tuple[int, int] | None


@dataclass(frozen=True)
class Term:
    text: str
    kind: str
    source: Source
    definition: Source | None = None


@dataclass(frozen=True)
class Block:
    rows: tuple[int, int]
    header_row: int
    title: Term | None


@dataclass(frozen=True)
class Selector:
    header: Cell
    value: Cell
    source: Source


@dataclass(frozen=True)
class ObjectEntry:
    object_id: tuple[str, str, int]  # table, anchor, original member start
    anchor: Cell
    names: tuple[Term, ...]
    modifiers: tuple[Term, ...]
    block: Block
    selectors: tuple[Selector, ...]


IDENTITY_HEADER = re.compile(
    r"(?:(?:source|target|baseline|reference)\s+)?(?:methods?|models?|systems?)|"
    r"networks?|network name|classifiers?|approach(?:es)?|experiments?|training scheme|"
    r"scheme|algorithm|architecture|reward|emoji alias|name",
    re.I,
)
SELECTOR_HEADER = re.compile(
    r"split|dataset|domain|condition|setting|group|type|#P|#params?|parameters?|"
    r"external(?: data)?|training scheme|scheme|k",
    re.I,
)
ROW_ID = re.compile(r"\s*(?P<id>[^\W\d_][\w.-]*)\s*:\s*(?=\S)")
AUTHOR = re.compile(r"\(\s*(ours)\s*\)$", re.I)
MODEL_NO = re.compile(r"\(\s*(model\s+\d+)\s*\)$", re.I)
MODIFIER = re.compile(
    r"(?P<variant>(?<!\w)τ|(?<=-)ND\b|\bw/o\s+neg\b|\bensemble\b)|"
    r"(?P<option>\+[\w-]+)",
    re.I,
)
ATOM = r"[\w][\w-]*"
# Whole, unqualified declarations only. Do not discard a trailing condition.
DECLARATION = re.compile(
    rf"(?:\A\s*|(?<=[.!?;])\s+)(?:Table\s+\d+\s*:\s*)?"
    rf"(?:We\s+use\s+({ATOM})\s+to\s+denote\s+({ATOM})|"
    rf"({ATOM})\s+(?:denotes|is also known as|is an alias for|stands for)\s+({ATOM}))"
    r"(?=\s*(?:[.!?;](?:\s|$)|$))",
    re.I,
)


class _View:
    """Visible text and its original offsets. Whitespace is kept until a term is emitted."""

    def __init__(self, path, raw):
        self.path = path
        self.raw = raw
        self.offsets = []
        start = 0
        for tag in MARKUP.finditer(raw):
            self.offsets.extend(range(start, tag.start()))
            start = tag.end()
        self.offsets.extend(range(start, len(raw)))
        self.text = "".join(raw[i] for i in self.offsets)

    def term(self, kind, start, end):
        while start < end and self.text[start].isspace():
            start += 1
        while end > start and self.text[end - 1].isspace():
            end -= 1
        if start == end:
            return None
        span = (self.offsets[start], self.offsets[end - 1] + 1)
        return Term(clean(self.raw[slice(*span)]), kind, Source(self.path, span))


def _members(text):
    # A spaced slash between simple names is an explicit list in an identity column.
    # Keep compounds (w/o neg), descriptions, and parenthesized configurations intact.
    parts = list(re.finditer(r"\s+/\s+", text))
    if parts:
        bounds = list(zip([0] + [m.end() for m in parts], [m.start() for m in parts] + [len(text)]))
        if all(re.fullmatch(r"[^\W\d_][\w-]*", text[a:b].strip()) for a, b in bounds):
            return bounds
    return [(0, len(text))]


def _entries(table_id, cell, header, block, selectors):
    if not isinstance(cell.raw, str) or cell.text in ("", "[EMPTY]"):
        return
    view = _View(cell.ref, cell.raw)
    for start, end in _members(view.text):
        name = view.term("full_name", start, end)
        if not name or not any(c.isalpha() for c in name.text):
            continue
        names, modifiers = [name], []
        part = view.text[start:end]
        row_id = ROW_ID.match(part)
        if row_id and (row_id["id"].isupper() or any(c.isdigit() for c in row_id["id"])):
            names.append(
                view.term("row_identifier", start + row_id.start("id"), start + row_id.end("id"))
            )
            modifiers.append(view.term("configuration", start + row_id.end(), end))
        for pattern, kind in ((AUTHOR, "author_marker"), (MODEL_NO, "model_number")):
            mark = pattern.search(part.rstrip())
            if mark:
                base = view.term("base_name", start, start + mark.start())
                if base:
                    names.append(base)
                modifiers.append(view.term(kind, start + mark.start(1), start + mark.end(1)))
        for mark in MODIFIER.finditer(part):
            modifiers.append(view.term(mark.lastgroup, start + mark.start(), start + mark.end()))
        if header.text.casefold() == "training scheme":
            scheme = re.fullmatch(r"[^,]+\bthen\b[^,]+,\s*([\w-]+)\s*", part, re.I)
            if scheme:
                names.append(
                    view.term("scheme_component", start + scheme.start(1), start + scheme.end(1))
                )
        yield ObjectEntry(
            (table_id, cell.ref, name.source.span[0]),
            cell,
            tuple(names),
            tuple(modifiers),
            block,
            selectors,
        )


def _explicit_aliases(entries, sources):
    # Only attach a definition if it has a unique independently indexed endpoint.
    # Gather first: contradictory definitions must not depend on note order.
    owners = defaultdict(set)
    for i, entry in enumerate(entries):
        for term in entry.names:
            owners[term.text].add(i)
    proposals = defaultdict(list)
    counterparts = defaultdict(set)
    for path, raw in sources.items():
        view = _View(path, raw)
        for m in DECLARATION.finditer(view.text):
            a, b = (1, 2) if m[1] else (3, 4)
            counterparts[m[a]].add(m[b])
            counterparts[m[b]].add(m[a])
            left, right = owners.get(m[a], set()), owners.get(m[b], set())
            if len(left | right) != 1 or (left and right):
                continue
            (owner,) = left | right
            alias = view.term("alias", *m.span(b if left else a))
            definition = view.term("definition", *m.span()).source
            proposals[alias.text].append((owner, replace(alias, definition=definition)))
    additions = defaultdict(list)
    for spelling, options in proposals.items():
        if len(counterparts[spelling]) == 1 and len({i for i, _ in options}) == 1:
            for i, alias in options:
                additions[i].append(alias)
    return tuple(
        replace(e, names=e.names + tuple(additions[i])) if i in additions else e
        for i, e in enumerate(entries)
    )


class TableObjectIndex:
    """Immutable entries; access by stable ID or by anchor (possibly several members)."""

    def __init__(self, table):
        entries = []
        top = [c.text for c in table.row(0)]
        for lo, hi, title, header_row in table.metrics.blocks:
            headers = table.row(header_row)
            heading = [h.text for h in headers]
            identity = [h for h in headers if IDENTITY_HEADER.fullmatch(h.text)]
            if not identity and (
                headers[0].text in ("", "[EMPTY]")
                or headers[0].text.casefold() in ("id", "dataset", "name")
            ):
                identity = [headers[0]]
            selector_headers = [h for h in headers if SELECTOR_HEADER.fullmatch(h.text)]
            title_term = None
            if title:
                marker = header_row - 1 if header_row else lo - 1
                title_cell = table.row(marker)[-1]
                if isinstance(title_cell.raw, str):
                    view = _View(title_cell.ref, title_cell.raw)
                    title_term = view.term("block_title", 0, len(view.text))
            block = Block((lo, hi), header_row, title_term)
            for n in range(lo, hi + 1):
                row = table.row(n)
                values = [c.text for c in row]
                if values == heading or values == top:
                    continue
                if len(row) > 1 and sum(v not in ("", "[EMPTY]") for v in values) <= 1:
                    continue  # standalone title, without experimental columns
                selectors = []
                for h in selector_headers:
                    value = row[h.col - 1]
                    if value.text not in ("", "[EMPTY]"):
                        span = (0, len(value.raw)) if isinstance(value.raw, str) else None
                        selectors.append(Selector(h, value, Source(value.ref, span)))
                selectors = tuple(selectors)
                for h in identity:
                    entries.extend(_entries(table.task["table_id"], row[h.col - 1], h, block, selectors))
        self.entries = _explicit_aliases(entries, table.metrics.sources)
        self.by_id = MappingProxyType({e.object_id: e for e in self.entries})
        anchors = defaultdict(list)
        for entry in self.entries:
            anchors[entry.anchor.ref].append(entry)
        self.by_anchor = MappingProxyType({ref: tuple(group) for ref, group in anchors.items()})
