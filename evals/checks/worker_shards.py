"""CI runs every self-check, and every part of the org-watch-worker check.

evals/checks.yaml starts org_watch_worker.py in parts (WORKER_CHECK_SHARD), and the workflow gives
each of its jobs a filter. A part or a check that nobody starts would tell nothing: this one does.
Exit 0 pass, 1 fail.
"""
import os
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(os.environ.get("HARNESS_EVAL_TARGET") or Path(__file__).resolve().parents[2])
checks = yaml.safe_load((ROOT / "evals/checks.yaml").read_text())["checks"]
workflow = yaml.safe_load((ROOT / ".github/workflows/checks.yml").read_text())
filters = workflow["jobs"]["self-checks"]["strategy"]["matrix"]["filter"]

parts = sorted(m[1] if (m := re.search(r"WORKER_CHECK_SHARD=(\S+)", check["run"])) else "0/1"
               for check in checks if "/org_watch_worker.py" in check["run"])
missing = [check["id"] for check in checks if not any(re.search(f, check["id"]) for f in filters)]
good = bool(parts) and parts == sorted(f"{k}/{len(parts)}" for k in range(len(parts))) and not missing
print(f"worker-shards: {'all run' if good else 'FAIL'}: parts {parts}, checks with no CI job {missing}")
sys.exit(0 if good else 1)
