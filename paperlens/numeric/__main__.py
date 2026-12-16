"""Inspect or run one JSON task. Only --out authorizes a live run."""

import argparse
import json
from pathlib import Path

from paperlens.gateway import Gateway
from paperlens.gateway.defaults import default_config

from .agent import verify
from .client import Client
from .sources import Sources


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("task", type=Path)
    p.add_argument("--inspect", action="store_true", help="print source inventory offline")
    p.add_argument("--out", type=Path, help="new directory for one live run")
    args = p.parse_args()
    task = json.loads(args.task.read_bytes())
    if args.inspect:
        print(json.dumps(Sources(task).model_input(), ensure_ascii=False, indent=2))
        return
    if not args.out:
        p.error("A live run requires a new --out directory")
    locked = Gateway().bind(default_config("api"))
    args.out.mkdir(parents=True, exist_ok=False)

    def checkpoint():
        temp = args.out / "requests.pending"
        temp.write_text(json.dumps(client.events, ensure_ascii=False, indent=2), encoding="utf8")
        temp.replace(args.out / "requests.json")

    client = Client(task, locked, checkpoint=checkpoint)
    trace = {}
    result = verify(task, client, trace)
    (args.out / "result.json").write_text(
        json.dumps(dict(result=result, trace=trace), ensure_ascii=False, indent=2), encoding="utf8"
    )
    print(result["execution_status"], result["verdict"], result["decision_method"])


if __name__ == "__main__":
    main()
