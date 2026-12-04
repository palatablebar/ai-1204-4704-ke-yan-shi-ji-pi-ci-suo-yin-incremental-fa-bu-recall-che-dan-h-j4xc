"""M4 问题批次紧急撤单与回滚目标计算数据契约。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class RollbackStrategy(str, Enum):
    """召回撤单后的恢复策略分类。"""

    ROLLBACK_TO_CLEAN_GENERATION = "ROLLBACK_TO_CLEAN_GENERATION"
    TOMBSTONE_FILTER_IN_PLACE = "TOMBSTONE_FILTER_IN_PLACE"
    NO_ACTIVE_GENERATION = "NO_ACTIVE_GENERATION"
    # 祖先链上不存在兼顾「干净 + 同包健康批次可召回」的目标，按代价决策
    NO_QUALIFIED_ANCESTOR_TOMBSTONE = "NO_QUALIFIED_ANCESTOR_TOMBSTONE"
    NO_QUALIFIED_ANCESTOR_ROLLBACK = "NO_QUALIFIED_ANCESTOR_ROLLBACK"


class RecoveryDecisionBasis(str, Enum):
    """无合格祖先目标时恢复方式的决策依据。"""

    # 止损速度优先：墓碑原地屏蔽无需切流，切换开销最低
    STOP_LOSS_SPEED = "STOP_LOSS_SPEED"
    # 供货连续性优先：回滚到损失最小的祖先，尽量保留可召回批次
    SUPPLY_CONTINUITY = "SUPPLY_CONTINUITY"
    # 已存在合格祖先目标，无需启用代价决策
    NOT_REQUIRED = "NOT_REQUIRED"


@dataclass(frozen=True)
class RecoveryCostWeights:
    """止损速度与供货连续性两类代价的权重策略。"""

    stop_loss_weight: float
    supply_weight: float
    # 一次世代原子切换的固定止损代价（切换、缓存作废与重算开销）
    switch_overhead: float
    # 每个被牺牲（断供）健康批次的供货连续性代价
    per_lot_supply_cost: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "stop_loss_weight": self.stop_loss_weight,
            "supply_weight": self.supply_weight,
            "switch_overhead": self.switch_overhead,
            "per_lot_supply_cost": self.per_lot_supply_cost,
        }


DEFAULT_RECOVERY_COST_WEIGHTS = RecoveryCostWeights(
    stop_loss_weight=1.0,
    supply_weight=1.0,
    switch_overhead=2.0,
    per_lot_supply_cost=1.0,
)


@dataclass(frozen=True)
class RecoveryOptionCost:
    """单条候选恢复路径的代价评估。"""

    strategy: RollbackStrategy
    target_generation_id: str | None
    is_ancestor_of_active: bool
    contaminated: bool
    # 该路径下被牺牲（变为不可召回）的健康批次
    sacrificed_healthy_lot_ids: tuple[str, ...]
    sacrificed_healthy_count: int
    # 保留可召回的健康同包批次
    retained_healthy_lot_ids: tuple[str, ...]
    retained_healthy_count: int
    stop_loss_cost: float
    supply_cost: float
    total_cost: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy": self.strategy.value,
            "target_generation_id": self.target_generation_id,
            "is_ancestor_of_active": self.is_ancestor_of_active,
            "contaminated": self.contaminated,
            "sacrificed_healthy_lot_ids": list(self.sacrificed_healthy_lot_ids),
            "sacrificed_healthy_count": self.sacrificed_healthy_count,
            "retained_healthy_lot_ids": list(self.retained_healthy_lot_ids),
            "retained_healthy_count": self.retained_healthy_count,
            "stop_loss_cost": round(self.stop_loss_cost, 6),
            "supply_cost": round(self.supply_cost, 6),
            "total_cost": round(self.total_cost, 6),
        }


@dataclass(frozen=True)
class RevocationTombstone:
    """问题试剂批次撤单墓碑记录。"""

    tombstone_id: str
    lot_id: str
    cas_no: str
    reagent_code: str
    reason: str
    severity: str
    revoked_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "tombstone_id": self.tombstone_id,
            "lot_id": self.lot_id,
            "cas_no": self.cas_no,
            "reagent_code": self.reagent_code,
            "reason": self.reason,
            "severity": self.severity,
            "revoked_at": self.revoked_at,
        }


@dataclass(frozen=True)
class RecallImpactReport:
    """问题批次召回影响面扫描报告。"""

    recalled_lot_ids: tuple[str, ...]
    affected_generations: tuple[str, ...]
    affected_reagent_codes: tuple[str, ...]
    affected_cas_numbers: tuple[str, ...]
    active_generation_affected: bool
    depleted_reagent_codes: tuple[str, ...]
    remaining_active_docs: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "recalled_lot_ids": list(self.recalled_lot_ids),
            "affected_generations": list(self.affected_generations),
            "affected_reagent_codes": list(self.affected_reagent_codes),
            "affected_cas_numbers": list(self.affected_cas_numbers),
            "active_generation_affected": self.active_generation_affected,
            "depleted_reagent_codes": list(self.depleted_reagent_codes),
            "remaining_active_docs": self.remaining_active_docs,
        }


@dataclass(frozen=True)
class RollbackTargetPlan:
    """基于当前生效世代祖先链干净度与同包健康批次可召回性计算的安全回滚目标方案。"""

    strategy: RollbackStrategy
    current_generation_id: str | None
    recommended_generation_id: str | None
    scanned_generations: int
    # 仅统计当前生效世代祖先链（含自身）上的世代
    ancestor_chain_generation_ids: tuple[str, ...]
    # 祖先链上不含任何撤单批次的候选（可能仍牺牲同包健康批次）
    clean_candidates: tuple[str, ...]
    # 同时满足「干净 + 同包健康批次全部可召回」的合格候选
    qualified_candidates: tuple[str, ...]
    # 与被召回批次同包（同一增量段）的健康批次，回滚时必须保持可召回
    co_package_healthy_lot_ids: tuple[str, ...]
    # 被排除的旁支世代（不在当前生效世代祖先链上，严禁作为回滚目标）
    excluded_side_branch_generation_ids: tuple[str, ...]
    decision_basis: RecoveryDecisionBasis
    cost_weights: RecoveryCostWeights
    option_costs: tuple[RecoveryOptionCost, ...]
    rationale: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy": self.strategy.value,
            "current_generation_id": self.current_generation_id,
            "recommended_generation_id": self.recommended_generation_id,
            "scanned_generations": self.scanned_generations,
            "ancestor_chain_generation_ids": list(self.ancestor_chain_generation_ids),
            "clean_candidates": list(self.clean_candidates),
            "qualified_candidates": list(self.qualified_candidates),
            "co_package_healthy_lot_ids": list(self.co_package_healthy_lot_ids),
            "excluded_side_branch_generation_ids": list(self.excluded_side_branch_generation_ids),
            "decision_basis": self.decision_basis.value,
            "cost_weights": self.cost_weights.to_dict(),
            "option_costs": [item.to_dict() for item in self.option_costs],
            "rationale": self.rationale,
        }


@dataclass(frozen=True)
class RevocationExecutionResult:
    """紧急撤单执行完整返回单。"""

    tombstones: tuple[RevocationTombstone, ...]
    new_tombstone_digest: str
    purged_cache_entries: int
    impact: RecallImpactReport
    rollback_plan: RollbackTargetPlan

    def to_dict(self) -> dict[str, Any]:
        return {
            "tombstones": [t.to_dict() for t in self.tombstones],
            "new_tombstone_digest": self.new_tombstone_digest,
            "purged_cache_entries": self.purged_cache_entries,
            "impact": self.impact.to_dict(),
            "rollback_plan": self.rollback_plan.to_dict(),
        }
