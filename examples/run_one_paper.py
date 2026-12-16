"""Launch and observe one confirmed local paper using the running server's model settings."""

import argparse
import json
import time
from pathlib import Path
from urllib.parse import quote
from urllib.request import Request, urlopen


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--run", required=True)
    p.add_argument("--revision", type=int, required=True)
    p.add_argument("--port", type=int, default=8000)
    p.add_argument(
        "--allow-text-models",
        action="store_true",
        required=True,
        help="Authorize dispatch and detection on this one confirmed PDF revision",
    )
    p.add_argument("--output", type=Path, required=True)
    a = p.parse_args()
    if a.output.exists():
        p.error("Use a new output filename")
    base = f"http://127.0.0.1:{a.port}"

    def get(path):
        with urlopen(base + path, timeout=120) as response:
            return json.load(response)

    token = get("/api/config")["token"]
    body = json.dumps(dict(base_revision=a.revision, numeric=True, image=True, advanced=True)).encode()
    req = Request(
        base + "/api/runs/" + quote(a.run, safe="") + "/analysis",
        data=body,
        headers={"Content-Type": "application/json", "X-Workspace-Token": token},
    )
    with urlopen(req, timeout=120) as response:
        aid = json.load(response)["analysis_id"]
    path = "/api/analyses/" + aid
    print("analysis_id", aid, flush=True)
    while True:
        status = get(path)
        if all(b["state"] not in ("pending", "running") for b in status["branches"].values()):
            break
        time.sleep(2)
    with a.output.open("x", encoding="utf8") as f:
        json.dump(get(path + "/report"), f, ensure_ascii=False, indent=2)
    print(status["state"], a.output)
    # Optional numerical or image review is selected by the user in the workbench.


if __name__ == "__main__":
    main()
