from concurrent.futures import ThreadPoolExecutor
from threading import RLock
from uuid import uuid4

from paperlens.dispatch.papers import locate
from paperlens.review import agent as reviewer

from . import branches
from .costs import estimate
from .store import Store, now
from .transport import bind


class Service:
    """One process owns workers. Every completed task and model reply has a durable key."""

    def __init__(self, ws, configs, binder=bind, prices=None):
        self.ws, self.configs, self.binder = ws, configs, binder
        self.prices = prices or {}
        self.store = Store(ws.root)
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="paperlens")
        self.lock = RLock()
        self.active = set()
        for key, row in self.store.rows("papers", "preparations").items():
            if row["state"] in ("uploaded", "parsing"):
                row.update(state="failed", error="service_interrupted", finished=now())
                self.store.put("papers", "preparations", key, row)

    def meta(self, aid):
        obj = self.store.get("papers", "analyses", aid)
        if not obj:
            raise KeyError("分析不存在")
        return obj

    def snap(self, aid):
        return branches.snapshot(self.ws, self.meta(aid)["snapshot"])

    def start(self, run, revision, numeric, image, advanced):
        if not numeric and not image:
            raise ValueError("请选择至少一个分支")
        entry = branches.pin(self.ws, run, revision)
        with self.lock:
            configs = {k: v.to_dict() for k, v in self.configs.items()}
            for key, m in self.store.rows("papers", "analyses").items():
                if (
                    m["snapshot"],
                    m["numeric"],
                    m["image"],
                    m["advanced"],
                    m["configs"],
                    m.get("prices", {}),
                ) == (entry, numeric, image, advanced, configs, self.prices):
                    return self.status(key)
            aid = uuid4().hex
            for branch, enabled in (("numeric", numeric), ("image", image)):
                self.store.put(
                    aid, "branch", branch, dict(state="pending" if enabled else "skipped", updated=now())
                )
            self.store.put(
                "papers",
                "analyses",
                aid,
                dict(
                    analysis_id=aid,
                    snapshot=entry,
                    created=now(),
                    numeric=numeric,
                    image=image,
                    advanced=advanced,
                    configs=configs,
                    prices=self.prices,
                ),
            )
            self.resume(aid)
        return self.status(aid)

    def run_work(self, aid, kind, key, fn):
        token = (aid, kind, key)
        with self.lock:
            if token in self.active:
                return
            self.active.add(token)
            try:
                self.store.put(aid, kind, key, dict(state="pending", updated=now()))
                self.pool.submit(self.worker, token, fn)
            except BaseException:
                self.active.discard(token)
                raise

    def worker(self, token, fn):
        aid, kind, key = token
        try:
            self.store.put(aid, kind, key, dict(state="running", updated=now()))
            fn()
        except Exception as exc:
            partial = kind == "branch" and (
                self.store.rows(aid, key) or (key == "numeric" and self.store.rows(aid, "scan"))
            )
            msg = str(exc)
            from paperlens.gateway.models import sensitive_data

            self.store.put(
                aid,
                kind,
                key,
                dict(
                    state="partially_completed" if partial else "failed",
                    updated=now(),
                    error=type(exc).__name__ if sensitive_data(msg) else msg,
                ),
            )
        else:
            self.store.put(aid, kind, key, dict(state="completed", updated=now()))
        finally:
            with self.lock:
                self.active.discard(token)

    def resume(self, aid):
        self.meta(aid)
        for name, func in (("image", branches.images), ("numeric", branches.numeric)):
            row = self.store.get(aid, "branch", name)
            if row["state"] not in ("completed", "skipped"):
                self.run_work(aid, "branch", name, lambda f=func: f(self, aid, self.snap(aid)))

    def reviews(self, aid):
        self.meta(aid)
        return dict(states=self.states(aid, "review"), results=self.store.rows(aid, "review_result"))

    def request_reviews(self, aid, ids):
        if len(set(ids)) != len(ids):
            raise ValueError("重复审核编号")
        self.meta(aid)
        eligible = {
            f["finding_id"]: f
            for f in self.store.rows(aid, "numeric").values()
            if not f["mapping_error"] and reviewer.eligible(f["original"])
        }
        if not set(ids) <= eligible.keys():
            raise ValueError("只能选择当前分析已执行的数值待核项")
        for key in ids:
            record = self.store.get(aid, "review_result", key)
            if record and record["execution_status"] == "completed":
                continue

            def one(k=key):
                result = branches.review(self, aid, self.snap(aid), eligible[k])
                self.store.put(aid, "review_result", k, result)
                if result["execution_status"] != "completed":
                    raise ValueError(result["reason"])

            self.run_work(aid, "review", key, one)

    def states(self, aid, kind):
        rows = self.store.rows(aid, kind)
        with self.lock:
            for key, row in rows.items():
                if row["state"] in ("running", "pending") and (aid, kind, key) not in self.active:
                    if (
                        kind == "review"
                        and (self.store.get(aid, "review_result", key) or {}).get("execution_status")
                        == "completed"
                    ):
                        row.update(state="completed")
                        continue
                    row.update(state="failed", error="服务中断，可手动继续；未确认送达的请求保留原记录")
        return rows

    def status(self, aid):
        meta = self.meta(aid)
        states = self.states(aid, "branch")
        enabled = [x["state"] for x in states.values() if x["state"] != "skipped"]
        if all(x == "completed" for x in enabled):
            overall = "completed"
        elif all(x == "failed" for x in enabled):
            overall = "failed"
        elif any(x in ("completed", "failed", "partially_completed") for x in enabled):
            overall = "partially_completed"
        else:
            overall = "analyzing"
        reviews = self.states(aid, "review")
        rs = [v["state"] for v in reviews.values()]
        scans = self.store.rows(aid, "scan")
        return dict(
            analysis_id=aid,
            snapshot=meta["snapshot"],
            created=meta["created"],
            state=overall,
            branches=states,
            review_state=next(
                (k for k in ("running", "pending", "failed", "completed") if k in rs), "not_requested"
            ),
            reviews=reviews,
            progress=dict(
                scanned_batches=len(scans),
                pages=[s["pages"] for s in scans.values()],
                detected_tasks=len(self.store.rows(aid, "numeric")),
                candidates=sum(len(s["rows"]) for s in scans.values()),
                reviewed=sum(x == "completed" for x in rs),
            ),
        )

    def report(self, aid):
        status = self.status(aid)
        items = list(self.store.rows(aid, "numeric").values())
        reviews = self.store.rows(aid, "review_result")
        for f in items:
            r = reviews.get(f["finding_id"])
            f["review"] = r
            f["final_status"] = (r or {}).get("reviewed_verdict") or f["status"]
            for card in (r or {}).get("evidence", []):
                eid = card.get("evidence_id")
                if eid and eid not in f["evidence_refs"]:
                    f["evidence_refs"].append(eid)
        raw = self.store.get(aid, "image", "result")
        exported = None
        if raw:
            try:
                image, exported = branches.image_rows(self, aid, self.snap(aid), raw)
            except (ValueError, OSError) as exc:
                status["image_refresh_error"] = str(exc)
                saved = self.store.get(aid, "image", "saved_export", {})
                image, exported = saved.get("rows", []), saved.get("exported")
            items.extend(image)
        calls = self.store.rows(aid, "calls")
        run = status["snapshot"]["run_id"]
        from paperlens.images.model_budget import _read_records

        try:
            vision = [
                dict(
                    r,
                    agent="vision",
                    provider=r.get("provider", "dashscope-compatible"),
                    estimated_cost=None,
                )
                for r in _read_records(self.ws.run_dir(run) / "model-requests")
                if r.get("bundle_revision") == status["snapshot"]["revision"]
            ]
        except ValueError as exc:
            vision = []
            status["vision_ledger_error"] = str(exc)
        prices = self.meta(aid).get("prices", {})
        for r in calls.values():
            reply = r.get("reply", {})
            if r["backend"] == "api":
                r["estimated_cost"] = estimate(
                    prices, reply.get("provider"), reply.get("actual_model"), reply.get("usage")
                )
        for r in vision:
            r["estimated_cost"] = estimate(
                prices, r.get("provider"), r.get("actual_model"), r.get("usage")
            )
        return dict(
            **status,
            findings=items,
            scans=self.store.rows(aid, "scan"),
            image_export=exported,
            image_run=raw,
            request_records=calls,
            vision_requests=vision,
            model_request_count=sum(1 + len(c.get("previous_attempts", [])) for c in calls.values())
            + len(vision),
        )

    def evidence(self, aid, key):
        snap = self.snap(aid)
        return locate(snap, key)
