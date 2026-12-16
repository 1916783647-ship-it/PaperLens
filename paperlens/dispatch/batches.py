"""Page windows, source summaries and exact candidate deduplication."""

from math import ceil

from . import papers


def _source(block):
    return {key: block[key] for key in ("block_id", "page", "bbox", "content_kind", "text")}


def _table_data(snapshot, table_id):
    table = papers.get_table(snapshot, table_id)
    sources = papers.table_sources(snapshot, table_id, window=1)
    # Caption neighbors are candidates and must not be treated as established table notes.
    captions = [b["block_id"] for b in sources["caption_candidates"]]
    neighbors = sorted(
        {
            b["block_id"]
            for group in sources["caption_context_candidates"]
            for b in [*group["before"], *group["after"]]
        }
    )
    cells = {(c["row"], c["col"]): c["text"] for c in table["cells"]}
    matrix = [
        [cells.get((r, c)) for c in range(1, table["col_count"] + 1)]
        for r in range(1, table["row_count"] + 1)
    ]
    return dict(
        table_id=table_id,
        page=table["page"],
        bbox=table["bbox"],
        caption=table["caption"],
        printed_number=sources["printed_number"],
        caption_block_ids=captions,
        caption_link_kind=sources["caption_candidate_basis"],
        possible_note_blocks=neighbors,
        needs_review=table["needs_review"],
        blocked=bool(sources["blocked_reason"]),
        rows=matrix,
    )


def make_batches(snapshot):
    """Partition every parsed text block, without relevance filtering. The next page is available for continuations."""
    info = papers.overview(snapshot)
    blocks = snapshot.bundle["texts"]
    page_count = info["page_count"]
    width = max(3, ceil(page_count / 6))
    tables = [_table_data(snapshot, t["table_id"]) for t in info["tables"]]
    related_ids = {bid for t in tables for bid in t["caption_block_ids"] + t["possible_note_blocks"]}
    headings = [b["block_id"] for b in info["headings"]]
    issues = [{k: i.get(k) for k in ("code", "stage", "page", "target_ids")} for i in info["issues"]]
    mentions = {}
    for b in blocks:
        matches = papers.table_references(snapshot, b["block_id"])
        if matches:
            mentions[b["block_id"]] = [
                dict(
                    quote=m["quote"],
                    printed_number=m["printed_number"],
                    status=m["status"],
                    table_ids=[t["table_id"] for t in m["tables"]],
                )
                for m in matches
            ]

    result = []
    for first in range(1, page_count + 1, width):
        last = min(page_count, first + width - 1)
        primary = [_source(b) for b in blocks if first <= b["page"] <= last]
        block_ids = [b["block_id"] for b in primary]
        continuations = [b["block_id"] for b in blocks if b["page"] == last + 1]
        # Notes and a next page can supply context; each passage has only one primary scan batch.
        extra_ids = related_ids.union(continuations).difference(block_ids)
        extra = [_source(b) for b in blocks if b["block_id"] in extra_ids]
        result.append(
            dict(
                batch_id=f"p{first:04d}-{last:04d}",
                snapshot=snapshot.identity,
                title=info["title"],
                page_count=page_count,
                page_range=[first, last],
                block_ids=block_ids,
                blocks=primary,
                claim_continuation_ids=continuations,
                source_blocks=extra,
                heading_ids=[bid for bid in headings if bid in block_ids or bid in extra_ids],
                table_mentions={bid: mentions[bid] for bid in block_ids if bid in mentions},
                tables=tables,
                issues=issues,
            )
        )
    return result


def merge_candidates(rows):
    """Keep every proposal, but send an identical source selection and task only once."""
    seen = {}
    result = []
    for row in rows:
        row = dict(row)
        if row["status"] == "built":
            task_id = row["task"]["task_id"]
            if task_id in seen:
                row.update(
                    status="duplicate",
                    duplicate_of=seen[task_id],
                    reason="Identical source, table, header and context selection",
                )
            else:
                seen[task_id] = row["candidate_id"]
        result.append(row)
    return result
