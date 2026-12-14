"""Resolve the operator-selected store package used by cross-service verification."""

import argparse
import os
import subprocess
from pathlib import Path


def contract_root() -> Path:
    configured = os.environ.get("XCAGI_MODSTORE_CONTRACT_ROOT") or os.environ.get(
        "MODSTORE_DEPLOY_ROOT"
    )
    if not configured:
        raise ValueError(
            "Set XCAGI_MODSTORE_CONTRACT_ROOT or MODSTORE_DEPLOY_ROOT to the store package"
        )
    root = Path(configured).expanduser().resolve()
    if not (root / "modstore_server").is_dir():
        raise ValueError(f"Missing modstore_server in configured package: {root}")
    return root


# Pin the reviewed market server (catalog publication, existing entitlements,
# checkout and public advisor). The modman package has its own independent pin.
STORE_RELATIVE_ROOT = Path("成都修茈科技有限公司/MODstore_deploy")
PINNED_STORE_TREES = {
    # 2026-12-10 integration: delivery statistics (#2237), billing (#2217),
    # model pool (#2218), signed commerce alignment (#998), public chat budget
    # (#1180), planner output budget (#2312), equivalent reference shapes (#2318),
    # integer reference normalization (#2325), and pinned-Black/size-gate restoration.
    # Reviewed #2319 / #2316: preserve rewritten artifacts when readiness fails.
    # Reviewed #1663: reject invalid persisted life policy before budget arithmetic.
    # Explicit administrator-only unlimited daily tokens / indefinite grant (#1663).
    # Scheduler-confirmed retired assignments preserve history and later conflicts.
    # c6c2b4b1: content-addressed release archive name; full SHA-256 and original
    # archive verification remain mandatory (contract migration #2581).
    # Admin goal-verification recovery: deployment facts plus credential-scoped
    # catalog membership; no request replay or billing semantic change.
    # #2607: exact MiniMax 2056 recovery and loop-bound catalog HTTP pools.
    # Public checkout packages, employee evidence and admin XiaoC receipts (#1661, #1663).
    # Combined cycle receipt isolation, database pool reuse and rankings scaffold (#2703–#2705).
    # #1663: persisted Butler activation across versions and owner-scoped execution.
    # #1663: parse only text policy values, preserving empty historical defaults.
    # #1662: compare the stored inbox original before confirming a redelivery.
    # Desktop duty report analysis uses the existing Butler without tools (#1661).
    # #1662: accept only object payloads reproducible on inbox readback.
    # #1662: validate original pull pages with the replay decoder.
    # #1663 / #2848: preserve bounded daily maintenance failures through ledger rebuilds.
    # #2898: refresh only live employee cron registrations without issuing duty receipts.
    # #1663: bind the management-only planning grant to the original L4 lease.
    # 2026-12-14: reconcile four already merged XiaoC/portfolio source files.
    # Reviewed current main: four XiaoC/portfolio files extend refusal handling
    # and observed decision evidence; the other 1,266 source files are unchanged.
    # Pinned Black 26.10.1 formatting of reviewed maintenance and portfolio code.
    # Candidate: exact isort 6.1.0 import formatting in two XiaoC source files.
    "modstore_server": "b01fbd049b3a0374cbf415d42a67f869dd4f8e5c",
    "modman": "3c6c4882b96a233a4c39b5bb381c761a06ed2a46",
}


def verify_pinned_repo_contract(repo_root: Path) -> None:
    """Fail before importing store code if approved original trees are absent or changed."""
    repo_root = repo_root.resolve()
    for name, expected in PINNED_STORE_TREES.items():
        relative = (STORE_RELATIVE_ROOT / name).as_posix()
        actual = subprocess.run(
            ["git", "rev-parse", "--verify", f"HEAD:{relative}"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        directory = repo_root / relative
        if (
            actual.returncode
            or actual.stdout.strip() != expected
            or not directory.is_dir()
            or directory.is_symlink()
        ):
            raise ValueError(
                f"Missing or mismatched approved MODstore contract: {relative}; "
                f"expected Git tree {expected}. Supply a reviewed local migration "
                "before enabling this gate; do not fetch the old repository."
            )
        dirty = subprocess.run(
            ["git", "diff", "--quiet", "HEAD", "--", relative],
            cwd=repo_root,
            check=False,
        )
        extra = subprocess.run(
            ["git", "ls-files", "--others", "--", relative],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=True,
        )
        if dirty.returncode or extra.stdout:
            raise ValueError(f"MODstore contract working tree is not pristine: {relative}")
        print(f"Verified MODstore contract Git tree {expected}: {relative}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify-repo", type=Path, required=True)
    verify_pinned_repo_contract(parser.parse_args().verify_repo)
