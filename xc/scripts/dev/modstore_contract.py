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


STORE_RELATIVE_ROOT = Path("成都修茈科技有限公司/MODstore_deploy")
PINNED_STORE_TREES = {
    # #3277-#3290 reviewed & admin-approved: solution budget, employee closure,
    # 100MB upload, draft/listed separation, SSE heartbeat, timeouts, concurrent bench.
    "modstore_server": "3f1d1a1657daf7b45270bfdecc303faed513dc5a",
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
        dirty = subprocess.run(["git", "diff", "--quiet", "HEAD", "--", relative], cwd=repo_root)
        extra = subprocess.check_output(
            ["git", "ls-files", "--others", "--", relative], cwd=repo_root
        )
        if dirty.returncode or extra:
            raise ValueError(f"MODstore contract working tree is not pristine: {relative}")
        print(f"Verified MODstore contract Git tree {expected}: {relative}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify-repo", type=Path, required=True)
    verify_pinned_repo_contract(parser.parse_args().verify_repo)
