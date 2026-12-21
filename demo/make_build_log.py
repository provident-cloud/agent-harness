#!/usr/bin/env python3
"""Write a long, deterministic CI log for the demo: noise plus one real failure."""
import random
import sys

rng = random.Random(7)
out = []
ts = lambda i: f"2026-12-17T09:{(i // 60) % 60:02d}:{i % 60:02d}Z"
i = 0
for stage, files in (("lint", 40), ("typecheck", 60), ("unit", 240), ("build", 80)):
    out.append(f"{ts(i)} ==> stage {stage}")
    for n in range(files):
        i += 1
        mod = rng.choice(["orders", "auth", "billing", "catalog", "search", "cart"])
        out.append(f"{ts(i)}   ok  src/features/{mod}/part{n:03d}.ts ({rng.randint(3, 90)}ms)")
    out.append(f"{ts(i)} ==> stage {stage} passed")
out.append(f"{ts(i)} ==> stage e2e")
for n in range(80):
    i += 1
    out.append(f"{ts(i)}   ok  e2e/catalog.spec.ts > case {n:03d} ({rng.randint(40, 400)}ms)")
out += [
    f"{ts(i)}   FAIL e2e/orders.spec.ts > order detail shows fulfillment ETA",
    f'{ts(i)}     Error: expected "fulfillment_eta" in e2e/fixtures/orders.json:12, got undefined',
    f"{ts(i)}       at e2e/orders.spec.ts:6:43",
]
for n in range(60):
    i += 1
    out.append(f"{ts(i)}   ok  e2e/cart.spec.ts > case {n:03d} ({rng.randint(40, 400)}ms)")
out += [f"{ts(i)} ==> stage e2e FAILED (1 failed, 140 passed)", f"{ts(i)} build FAILED"]
sys.stdout.write("\n".join(out) + "\n")
