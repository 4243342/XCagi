"""Validated goal-tree proposal schema shared by tools and lifecycle operations."""
from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SerializerFunctionWrapHandler, model_serializer

PROTOCOL = "xcmax.hierarchy.v1"
MAX_DEPTH = 8
MAX_NODES = 128
MAX_CHILDREN = 32
MAX_REVISIONS = 64
ROOT_NODE_ID = "root"
NodeId = Annotated[str, Field(min_length=1, max_length=80, pattern=r"^[\w.-]+$")]
ActionId = Annotated[str, Field(min_length=3, max_length=240, pattern=r"^[\w.:-]+\.[\w.:-]+$")]
Strategy = Literal["direct", "serial", "parallel", "rolling", "defer"]


class HierarchyError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class _Contract(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, str_strip_whitespace=True, allow_inf_nan=False
    )


class HierarchyRequirement(_Contract):
    requirement_id: NodeId
    source: str = Field(min_length=1, max_length=4000)


class HierarchyCapability(_Contract):
    tool_id: str = Field(min_length=1, max_length=200)
    action: str = Field(min_length=1, max_length=200)
    schema_digest: str = Field(pattern=r"^[a-f0-9]{64}$")


class HierarchyNode(_Contract):
    node_id: NodeId
    goal: str = Field(min_length=1, max_length=4000)
    kind: Literal["atomic", "composite"]
    covers: list[NodeId] = Field(min_length=1, max_length=64)
    depends_on: list[NodeId] = Field(default_factory=list, max_length=MAX_NODES)
    capability: HierarchyCapability | None = None
    blocked_on: str = Field(default="", max_length=2000)
    budget_units: int | None = Field(default=None, ge=0, le=10**15)
    allowed_actions: list[ActionId] | None = Field(default=None, max_length=256)
    context_keys: list[NodeId] | None = Field(default=None, max_length=64)
    exclusive_resources: list[Annotated[str, Field(min_length=1, max_length=200)]] = Field(
        default_factory=list, max_length=32
    )


class HierarchyAlternative(_Contract):
    candidate_id: NodeId
    strategy: Strategy
    estimated_cost_units: int = Field(ge=0, le=10**15)
    risk: Literal["low", "medium", "high"]
    expected_success: float = Field(ge=0, le=1)
    expected_benefit: float = Field(ge=0, le=10**15)
    rationale: str = Field(min_length=1, max_length=2000)


class HierarchyRevision(_Contract):
    expected_version: int = Field(ge=0, le=MAX_REVISIONS)
    parent_node_id: NodeId = ROOT_NODE_ID
    reason: str = Field(min_length=1, max_length=4000)
    strategy: Strategy = "rolling"
    requirements: list[HierarchyRequirement] | None = Field(default=None, max_length=64)
    nodes: list[HierarchyNode] = Field(max_length=MAX_CHILDREN)
    estimated_direct_cost_units: int | None = Field(default=None, ge=0, le=10**15)
    estimated_decomposition_cost_units: int | None = Field(default=None, ge=0, le=10**15)
    benefit_reason: str = Field(default="", max_length=4000)
    alternatives: list[HierarchyAlternative] = Field(default_factory=list, max_length=4)
    selected_candidate_id: NodeId | None = None
    replacements: dict[NodeId, NodeId] = Field(default_factory=dict, max_length=MAX_CHILDREN)

    @model_serializer(mode="wrap")
    def _serialize(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        if not self.replacements:
            data.pop("replacements", None)
        return data
