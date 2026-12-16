# mypy: disable-error-code="arg-type, attr-defined, no-any-return, valid-type"
# isort: skip_file
"""Fail-closed deployment receipts for self-maintenance runs.

A successful workflow dispatch command is only acceptance. A deployment is
verified only when the exact workflow run succeeds and the release manifest
and health endpoint expose the merge SHA and the same artifact digest.
"""

from __future__ import annotations

from modstore_server.self_maintenance_receipt_contract import (
    BuildIdentity,
    DeploymentReceiptError,
    DispatchReceipt,
    WorkflowCompletion,
    correlated_verified_deploys,
    resolve_pending_merge_request,
    run_staged_deployment_chain,
    verify_deployed_identity,
    EventSink as EventSink,
    AncestorCheck as AncestorCheck,
    DeploymentReceiptGateway as DeploymentReceiptGateway,
)
from modstore_server.self_maintenance_receipt_recording import (
    record_completed_deployment_receipt as record_completed_deployment_receipt,
)


from modstore_server.self_maintenance_gh_gateway import (
    GhActionsDeploymentGateway as GhActionsDeploymentGateway,
)

__all__ = [
    "BuildIdentity",
    "DeploymentReceiptError",
    "DispatchReceipt",
    "GhActionsDeploymentGateway",
    "WorkflowCompletion",
    "correlated_verified_deploys",
    "record_completed_deployment_receipt",
    "resolve_pending_merge_request",
    "run_staged_deployment_chain",
    "verify_deployed_identity",
]
