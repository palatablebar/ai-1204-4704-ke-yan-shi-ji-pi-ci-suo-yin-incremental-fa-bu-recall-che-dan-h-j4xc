"""M5 线上世代原子切换与回滚恢复服务门面。"""

from __future__ import annotations

from reagent_index_ops.core.index_catalog import IndexCatalog
from reagent_index_ops.recall_revoker.contracts import RollbackStrategy, RollbackTargetPlan
from reagent_index_ops.segment_committer.contracts import CommitReceipt

from .contracts import (
    ActiveEpochDescriptor,
    EpochSwitchReceipt,
    EpochVerificationReport,
)
from .switch_controller import (
    RollbackAncestryError,
    build_epoch_descriptor,
    derive_cache_fingerprint,
    is_generation_ancestor,
    verify_generation_integrity,
)

# 需要真实执行世代切换的回滚策略
_ROLLBACK_SWITCH_STRATEGIES = frozenset(
    {
        RollbackStrategy.ROLLBACK_TO_CLEAN_GENERATION,
        RollbackStrategy.NO_QUALIFIED_ANCESTOR_ROLLBACK,
    }
)
# 仅原地刷新墓碑与缓存、不切流的策略
_IN_PLACE_STRATEGIES = frozenset(
    {
        RollbackStrategy.TOMBSTONE_FILTER_IN_PLACE,
        RollbackStrategy.NO_QUALIFIED_ANCESTOR_TOMBSTONE,
        RollbackStrategy.NO_ACTIVE_GENERATION,
    }
)


class EpochSwitcherService:
    """负责线上索引世代原子切换、召回回滚恢复及陈旧查询缓存作废（TRAP-54/56）。"""

    def __init__(self, catalog: IndexCatalog) -> None:
        self.catalog = catalog

    def describe_active_epoch(self) -> ActiveEpochDescriptor:
        """读取当前激活世代、版本号、墓碑指纹及派生的查询缓存指纹。"""
        state = self.catalog.get_state()
        active_gen = self.catalog.get_active_generation()
        tombstones = self.catalog.list_active_tombstones()
        return build_epoch_descriptor(state, active_gen, len(tombstones))

    def verify_target(self, target_generation_id: str) -> EpochVerificationReport:
        """切流前验证目标世代快照摘要与墓碑交叉情况。"""
        gen = self.catalog.get_generation(target_generation_id)
        tombstone_lots = {str(r["lot_id"]) for r in self.catalog.list_active_tombstones()}
        return verify_generation_integrity(gen, target_generation_id, tombstone_lots)

    def _assert_rollback_ancestry(self, target_generation_id: str) -> None:
        """回滚模式硬约束：目标世代必须位于当前生效世代的祖先链上，拒绝旁支（TRAP-56）。"""
        state = self.catalog.get_state()
        generations = self.catalog.list_generations()
        if not is_generation_ancestor(
            generations=generations,
            active_generation_id=state.active_generation_id,
            target_generation_id=target_generation_id,
        ):
            raise RollbackAncestryError(target_generation_id, state.active_generation_id)

    def switch_to_generation(
        self,
        target_generation_id: str,
        reason: str = "常规索引世代切换",
        mode: str = "SWITCH",
        expected_lock_version: int | None = None,
        enforce_ancestor_guard: bool | None = None,
    ) -> EpochSwitchReceipt:
        """执行目标世代完整性校验后原子切流，并主动清理所有失效查询缓存（TRAP-54）。

        ``mode=ROLLBACK`` 时默认启用祖先链硬约束，确保回滚目标只能落在当前生效世代的祖先链上，
        严禁切到历史世代图中的旁支；常规前向切换（SWITCH/PROMOTE）不施加该约束。
        """
        report = self.verify_target(target_generation_id)
        if not report.exists:
            raise KeyError(report.message)
        if not report.digest_valid:
            raise ValueError(report.message)

        norm_mode = mode.strip().upper()
        apply_guard = (
            enforce_ancestor_guard
            if enforce_ancestor_guard is not None
            else norm_mode == "ROLLBACK"
        )
        if apply_guard:
            self._assert_rollback_ancestry(target_generation_id)

        before_state = self.catalog.get_state()
        prev_fp = derive_cache_fingerprint(
            before_state.active_generation_id,
            before_state.tombstone_digest,
            before_state.policy_digest,
        )

        previous_gen, new_lock, new_epoch, purged = self.catalog.switch_active_generation(
            target_generation_id=target_generation_id,
            expected_lock_version=expected_lock_version,
        )
        after_state = self.catalog.get_state()
        new_fp = derive_cache_fingerprint(
            after_state.active_generation_id,
            after_state.tombstone_digest,
            after_state.policy_digest,
        )

        return EpochSwitchReceipt(
            switched=True,
            mode=norm_mode,
            previous_generation_id=previous_gen,
            active_generation_id=target_generation_id,
            lock_version=new_lock,
            epoch_revision=new_epoch,
            previous_cache_fingerprint=prev_fp,
            new_cache_fingerprint=new_fp,
            invalidated_cache_entries=purged,
            reason=reason,
        )

    def promote_commit_receipt(
        self,
        receipt: CommitReceipt,
        reason: str = "发布提交世代上线",
    ) -> EpochSwitchReceipt:
        """将未自动激活的提交回执显式提升为线上激活世代。"""
        if not receipt.committed or not receipt.generation_id:
            raise ValueError("提交回执未成功落盘，无法执行上线切流")
        return self.switch_to_generation(
            target_generation_id=receipt.generation_id,
            reason=reason,
            mode="PROMOTE",
        )

    def execute_rollback_plan(
        self,
        plan: RollbackTargetPlan,
        reason: str = "紧急召回触发自动回滚",
    ) -> EpochSwitchReceipt:
        """按照 M4 撤单规划器计算出的回滚目标执行原子回滚或原地刷新缓存（TRAP-54/56/57）。

        仅当策略显式要求切换且目标不同于当前生效世代时才切流；墓碑原地类策略只清理缓存并
        递增墓碑防护，不触碰激活世代指针，从而保证同包健康批次持续可召回。
        """
        before_state = self.catalog.get_state()
        prev_fp = derive_cache_fingerprint(
            before_state.active_generation_id,
            before_state.tombstone_digest,
            before_state.policy_digest,
        )
        if (
            plan.strategy in _ROLLBACK_SWITCH_STRATEGIES
            and plan.recommended_generation_id
            and plan.recommended_generation_id != before_state.active_generation_id
        ):
            return self.switch_to_generation(
                target_generation_id=plan.recommended_generation_id,
                reason=reason,
                mode="ROLLBACK",
            )

        purged = self.catalog.purge_stale_cache()
        after_state = self.catalog.get_state()
        new_fp = derive_cache_fingerprint(
            after_state.active_generation_id,
            after_state.tombstone_digest,
            after_state.policy_digest,
        )
        effective_mode = "TOMBSTONE_IN_PLACE"
        return EpochSwitchReceipt(
            switched=False,
            mode=effective_mode,
            previous_generation_id=before_state.active_generation_id,
            active_generation_id=after_state.active_generation_id,
            lock_version=after_state.lock_version,
            epoch_revision=after_state.epoch_revision,
            previous_cache_fingerprint=prev_fp,
            new_cache_fingerprint=new_fp,
            invalidated_cache_entries=purged,
            reason=f"{reason}（{plan.rationale}）",
        )

    def invalidate_stale_caches(self) -> int:
        """显式触发一次失效查询缓存清理。"""
        return self.catalog.purge_stale_cache()
