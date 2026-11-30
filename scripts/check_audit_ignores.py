#!/usr/bin/env python3
"""citrate-quorum — keep `.cargo/audit.toml` honest.

An ignored advisory is an accepted risk, and an accepted risk that nobody
re-examines is just a hidden one. `cargo audit` exits 0 once an advisory is in
the ignore list, so the ignore file is exactly where a security finding goes to
be forgotten.

This fails the gate when any of the following is true:

1. **The expiry has passed.** Forces a fresh decision rather than renewal by
   default.
2. **An ignored advisory is no longer reported.** The dependency moved, or the
   advisory was withdrawn — either way the ignore is stale and must be deleted,
   because a stale ignore silently covers whatever takes that ID's place in
   someone's reasoning.
3. **The documented blocker lifted.** Each ignore names, in BLOCKERS below,
   the crate whose version holds it in place: libcrux-kem 0.0.9 rides on
   `hpke-rs < 0.8` (openmls_rust_crypto 0.6), crypto-bigint 0.5.5 on
   `elliptic-curve < 0.14`. The moment the lockfile carries only versions at
   or above the fix line, that advisory is fixable and must be re-decided. An
   ignore with no entry in BLOCKERS fails: every acceptance needs a blocker.

Run by `scripts/check.sh`. Exits non-zero with the reason.
"""
import json
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
AUDIT_TOML = ROOT / ".cargo/audit.toml"

# Per advisory: the crate (and the version it must reach) whose presence in
# Cargo.lock keeps that advisory unfixable from here. Encoded, not just
# described, so it cannot quietly become untrue.
BLOCKERS = {
    # libcrux-kem 0.0.10 arrives only with hpke-rs 0.8 (openmls 0.10 / openmls_rust_crypto 0.7)
    "RUSTSEC-2026-0330": ("hpke-rs", (0, 8, 0)),
    "RUSTSEC-2026-0331": ("hpke-rs", (0, 8, 0)),
    # crypto-bigint 0.7.6 arrives only with the elliptic-curve 0.14 curve line
    # (remedy for the secret path: CitrateNetwork/citrate-security#204)
    "RUSTSEC-2026-0387": ("elliptic-curve", (0, 14, 0)),
    # curve25519-dalek 4.1.3 leaves the lock only with ed25519-dalek 3 (citrate-chain's
    # wallet-core, and the openmls line in citrate-comms); x25519-dalek 2 (hpke-rs-rust-crypto)
    # holds it too, so a lifted ed25519-dalek means re-check, not delete
    "RUSTSEC-2026-0620": ("ed25519-dalek", (3, 0, 0)),
}


def fail(msg: str) -> None:
    print(f"  {msg}")
    sys.exit(1)


def parse_ignores(text: str) -> tuple[list[str], date | None]:
    ids = re.findall(r'"(RUSTSEC-\d{4}-\d{4})"', text)
    m = re.search(r"EXPIRES:\s*(\d{4})-(\d{2})-(\d{2})", text)
    expiry = date(int(m[1]), int(m[2]), int(m[3])) if m else None
    return ids, expiry


def version_tuple(v: str) -> tuple[int, ...]:
    return tuple(int(p) for p in re.findall(r"\d+", v)[:3])


def main() -> None:
    if not AUDIT_TOML.exists():
        print("  no .cargo/audit.toml — nothing is being ignored, which is the ideal state")
        return

    text = AUDIT_TOML.read_text()
    ignored, expiry = parse_ignores(text)
    if not ignored:
        print("  audit.toml carries no ignores")
        return
    if expiry is None:
        fail("audit.toml has ignores but no `EXPIRES: YYYY-MM-DD` — an acceptance "
             "without an end date is a permanent hole")

    if date.today() > expiry:
        fail(f"the audit-ignore acceptance EXPIRED on {expiry}. Re-decide: is each "
             f"advisory still unfixable, still accepted, and still correctly "
             f"described? Then move the date. Do not renew by reflex.")

    # `cargo audit` DROPS ignored advisories from its report entirely — with the
    # ignore file in place the count is 0 and they appear nowhere, so asking the
    # normal run whether an ignore is still needed always answers "no". Run it
    # against a copy of the lockfile from a directory that has no `.cargo/audit.toml`
    # to get the unfiltered truth. (Discovered by this script failing on its first
    # run, which is the correct behaviour for a check that cannot be wrong quietly.)
    with tempfile.TemporaryDirectory() as tmp:
        shutil.copy(ROOT / "Cargo.lock", Path(tmp) / "Cargo.lock")
        proc = subprocess.run(
            ["cargo", "audit", "--json", "-f", "Cargo.lock"],
            cwd=tmp,
            capture_output=True,
            text=True,
        )
    if not proc.stdout.strip():
        fail(f"cargo audit produced no JSON: {proc.stderr.strip()[:400]}")
    report = json.loads(proc.stdout)

    reported = {v["advisory"]["id"] for v in report["vulnerabilities"]["list"]}
    stale = [i for i in ignored if i not in reported]
    if stale:
        fail("these advisories are ignored but no longer reported — delete them from "
             f".cargo/audit.toml: {', '.join(stale)}")

    # Has a blocker lifted? Read Cargo.lock itself: cargo audit's JSON `lockfile`
    # section carries only a dependency count.
    lock = tomllib.loads((ROOT / "Cargo.lock").read_text())
    for adv in ignored:
        if adv not in BLOCKERS:
            fail(f"{adv} is ignored but has no blocker in BLOCKERS: an acceptance "
                 f"must name what keeps it unfixable from here")
        crate, fixed_at = BLOCKERS[adv]
        versions = [p["version"] for p in lock.get("package", []) if p.get("name") == crate]
        if not versions:
            fail(f"{crate} is not in Cargo.lock: the blocker {adv} rests on no longer "
                 f"describes this graph; re-check the ignore.")
        if all(version_tuple(v) >= fixed_at for v in versions):
            fail(f"{crate} is now {', '.join(versions)}: the blocker {adv} rests on has "
                 f"LIFTED. Re-check and remove the ignore.")

    print(f"  {len(ignored)} accepted, expires {expiry}, every blocker still in place")


if __name__ == "__main__":
    main()
