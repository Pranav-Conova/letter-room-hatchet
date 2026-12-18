#!/usr/bin/env python3
"""digest.py - compute your Letter Room flag from a run's logs (stdlib only).

Usage:
    python3 digest.py --pack flag_pack/ --logs run_logs/

Reads from --pack:  catalog.json (for pack_id)
Reads from --logs:  stockroom.jsonl, workshop.jsonl, sleigh.jsonl,
                    outcomes.jsonl, faults.jsonl
Prints diagnostics, then the flag LR-XXXX-XXXX-XXXX.
"""
import argparse, hashlib, json, sys
from collections import defaultdict
from pathlib import Path

SERVICES = {
    "stockroom": ("reserve", "release"),
    "workshop": ("build", "cancel"),
    "sleigh": ("book", "cancel"),
}


def read_jsonl(path):
    rows = []
    p = Path(path)
    if not p.exists():
        return rows
    for n, line in enumerate(p.read_text().splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError as e:
            raise SystemExit(f"{p.name}:{n}: not valid JSON ({e})")
    return rows


def compute(pack_id, outcomes, effects, faults):
    """outcomes: [{case_ref, outcome}]; effects: {service: [{op, case_ref, sku, qty}]};
    faults: [{id}]. Returns (flag, lines, warnings)."""
    warnings = []
    net = defaultdict(lambda: {"stockroom": 0, "workshop": 0, "sleigh": 0})
    skus = defaultdict(set)
    for service, (plus, minus) in SERVICES.items():
        for e in effects.get(service, []):
            ref, op, qty = e.get("case_ref"), e.get("op"), int(e.get("qty", 1))
            if op == plus:
                net[ref][service] += qty
            elif op == minus:
                net[ref][service] -= qty
            else:
                warnings.append(f"{service}: unknown op {op!r} for {ref}")
                continue
            if e.get("sku"):
                skus[ref].add(e["sku"])

    final = {}
    for o in outcomes:
        ref = o.get("case_ref")
        if ref in final and final[ref] != o.get("outcome"):
            warnings.append(f"{ref}: outcome changed {final[ref]} -> {o.get('outcome')} (last one wins)")
        final[ref] = o.get("outcome")

    lines = []
    for ref in sorted(set(final) | set(net)):
        outcome = final.get(ref, "missing")
        n = net[ref]
        sku = ",".join(sorted(skus[ref])) or "-"
        if outcome == "refused":
            lines.append(f"{ref}|refused|-|{n['stockroom']}|{n['workshop']}|{n['sleigh']}")
        else:
            lines.append(f"{ref}|{outcome}|{sku}|{n['stockroom']}|{n['workshop']}|{n['sleigh']}")
        if outcome == "booked" and (n["stockroom"], n["workshop"], n["sleigh"]) != (1, 1, 1):
            warnings.append(f"{ref}: booked but net effects are reserve={n['stockroom']} build={n['workshop']} book={n['sleigh']} (want 1/1/1)")
        if outcome == "refused" and any(n.values()):
            warnings.append(f"{ref}: refused but has leftover effects {dict(n)}")
        if outcome == "missing":
            warnings.append(f"{ref}: effects logged but no outcome recorded")

    fault_ids = {f.get("id") for f in faults if f.get("id")}
    lines.append(f"faults|{len(fault_ids)}")
    h = hashlib.sha256((pack_id + "\n" + "\n".join(lines)).encode()).hexdigest()[:12].upper()
    return "LR-" + "-".join([h[0:4], h[4:8], h[8:12]]), lines, warnings


def cli(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pack", required=True)
    ap.add_argument("--logs", required=True)
    a = ap.parse_args(argv)
    pack_id = json.loads((Path(a.pack) / "catalog.json").read_text())["pack_id"]
    logs = Path(a.logs)
    effects = {s: read_jsonl(logs / f"{s}.jsonl") for s in SERVICES}
    flag, lines, warnings = compute(pack_id, read_jsonl(logs / "outcomes.jsonl"), effects,
                                    read_jsonl(logs / "faults.jsonl"))
    print(f"pack: {pack_id}")
    print(f"letters with an outcome or effect: {len(lines) - 1}")
    print(lines[-1].replace("|", ": "))
    for w in warnings:
        print("warning:", w)
    print()
    print(flag)
    return 0

if __name__ == "__main__":
    sys.exit(cli())
