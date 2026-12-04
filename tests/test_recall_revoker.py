"""M4 紧急撤单规划器单元测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from reagent_index_ops.batch_ingestor import BatchIngestorService
from reagent_index_ops.core.index_catalog import IndexCatalog
from reagent_index_ops.inverted_delta import InvertedDeltaService
from reagent_index_ops.recall_revoker import (
    RecallRevokerService,
    RecoveryDecisionBasis,
    RollbackStrategy,
)
from reagent_index_ops.segment_committer import SegmentCommitterService


def _lot(lot_id: str, reagent_code: str, cas_no: str, name: str) -> dict[str, object]:
    return {
        "lot_id": lot_id,
        "reagent_code": reagent_code,
        "cas_no": cas_no,
        "reagent_name": name,
        "grade": "HPLC",
        "purity_pct": 99.95,
        "storage_temp_c": 20.0,
        "hazard_level": 3,
        "pack_volume_ml": 2500.0,
        "polarity_index": 5.5,
        "supplier": "默克试剂",
        "supplier_tier": 3,
        "application_tags": ["液相色谱", "流动相"],
        "valid_from": "2026-01-01T00:00:00Z",
        "valid_until": "2027-01-01T00:00:00Z",
    }


class TestRecallRevoker(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="reagent_m4_")
        self.catalog = IndexCatalog(Path(self._tmp.name) / "m4.sqlite3")
        self.ingestor = BatchIngestorService()
        self.delta_builder = InvertedDeltaService()
        self.committer = SegmentCommitterService(self.catalog)
        self.revoker = RecallRevokerService(self.catalog)

        # GEN-0001: baseline with LOT-ACN-A and LOT-DMSO-A
        d1 = self.delta_builder.build_segment(
            self.ingestor.ingest_records(
                [
                    _lot("LOT-ACN-A", "RG-ACN-HPLC", "75-05-8", "乙腈 批次A"),
                    _lot("LOT-DMSO-A", "RG-DMSO-BIO", "67-68-5", "二甲基亚砜 批次A"),
                ]
            ).accepted
        )
        self.committer.commit_delta(d1, expected_lock_version=0)

        # GEN-0002: delta adds LOT-ACN-B (later recalled)
        d2 = self.delta_builder.build_segment(
            self.ingestor.ingest_records(
                [_lot("LOT-ACN-B", "RG-ACN-HPLC", "75-05-8", "乙腈 问题批次B")]
            ).accepted
        )
        self.committer.commit_delta(d2, expected_lock_version=1)

    def tearDown(self) -> None:
        self.catalog.close()
        self._tmp.cleanup()

    def test_revoke_delta_lot_recommends_rollback_to_clean_gen_0001(self) -> None:
        res = self.revoker.revoke_lots(
            lot_ids=["LOT-ACN-B"],
            reason="水分超标紧急撤单",
            severity="CRITICAL",
        )
        self.assertEqual(len(res.tombstones), 1)
        self.assertEqual(res.tombstones[0].cas_no, "75-05-8")
        self.assertEqual(res.impact.affected_generations, ("GEN-0002",))
        self.assertEqual(res.impact.depleted_reagent_codes, ())
        self.assertEqual(res.rollback_plan.strategy, RollbackStrategy.ROLLBACK_TO_CLEAN_GENERATION)
        self.assertEqual(res.rollback_plan.recommended_generation_id, "GEN-0001")

    def test_revoke_baseline_lot_uses_tombstone_in_place_when_no_clean_ancestor(self) -> None:
        res = self.revoker.revoke_lots(
            lot_ids=["LOT-DMSO-A"],
            reason="全历史污染批次召回",
            severity="CRITICAL",
        )
        self.assertEqual(res.impact.affected_generations, ("GEN-0001", "GEN-0002"))
        self.assertEqual(res.impact.depleted_reagent_codes, ("RG-DMSO-BIO",))
        # 祖先链（GEN-0002 -> GEN-0001）上没有干净目标，启用代价决策并选择零切换的墓碑原地屏蔽
        self.assertEqual(
            res.rollback_plan.strategy,
            RollbackStrategy.NO_QUALIFIED_ANCESTOR_TOMBSTONE,
        )
        self.assertEqual(res.rollback_plan.clean_candidates, ())
        self.assertEqual(res.rollback_plan.qualified_candidates, ())
        self.assertEqual(res.rollback_plan.decision_basis, RecoveryDecisionBasis.STOP_LOSS_SPEED)
        self.assertEqual(res.rollback_plan.recommended_generation_id, "GEN-0002")
        self.assertEqual(res.rollback_plan.ancestor_chain_generation_ids, ("GEN-0002", "GEN-0001"))

    def test_revoke_by_cas_no_captures_all_matching_lots(self) -> None:
        res = self.revoker.revoke_lots(cas_no="75-05-8", reason="乙腈全系召回")
        self.assertEqual(set(res.impact.recalled_lot_ids), {"LOT-ACN-A", "LOT-ACN-B"})
        self.assertEqual(res.impact.depleted_reagent_codes, ("RG-ACN-HPLC",))
        self.assertEqual(res.impact.remaining_active_docs, 1)

    def test_preview_rollback_plan_does_not_persist_tombstone(self) -> None:
        plan = self.revoker.preview_rollback_plan(extra_lot_ids=["LOT-ACN-B"])
        self.assertEqual(plan.recommended_generation_id, "GEN-0001")
        self.assertEqual(len(self.revoker.list_tombstones()), 0)

    def test_filter_clean_manifests_excludes_contaminated_generations(self) -> None:
        self.revoker.revoke_lots(lot_ids=["LOT-ACN-B"], reason="污染批次隔离")
        manifests = self.committer.list_manifests()
        clean = self.revoker.filter_clean_manifests(manifests)
        self.assertEqual([m.generation_id for m in clean], ["GEN-0001"])

    def test_revoke_without_targets_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            self.revoker.revoke_lots(lot_ids=[], reason="空撤单")

    def _commit_generation(self, lot_specs: list[tuple[str, str, str, str]], lock: int) -> None:
        records = [_lot(lid, code, cas, name) for lid, code, cas, name in lot_specs]
        segment = self.delta_builder.build_segment(self.ingestor.ingest_records(records).accepted)
        self.committer.commit_delta(segment, expected_lock_version=lock)

    def test_side_branch_clean_generation_is_excluded_from_rollback_targets(self) -> None:
        """TRAP-55/56：历史世代图中的洁净旁支不得作为当前生效世代的回滚目标。"""
        # 当前激活链：GEN-0001 -> GEN-0002（active）。从 GEN-0001 拉一条旁支 GEN-0003（不激活）。
        branch_segment = self.delta_builder.build_segment(
            self.ingestor.ingest_records(
                [_lot("LOT-BRANCH-X", "RG-BRANCH-X", "64-17-5", "旁支乙醇批次")]
            ).accepted
        )
        self.committer.commit_delta(
            branch_segment,
            expected_lock_version=2,
            base_generation_id="GEN-0001",
            auto_activate=False,
        )
        # 激活世代仍停留在 GEN-0002
        self.assertEqual(self.catalog.get_state().active_generation_id, "GEN-0002")

        res = self.revoker.revoke_lots(lot_ids=["LOT-ACN-B"], reason="旁支排除验证")
        plan = res.rollback_plan
        # 旁支 GEN-0003 干净但不在 GEN-0002 的祖先链上，必须被排除
        self.assertIn("GEN-0003", plan.excluded_side_branch_generation_ids)
        self.assertEqual(plan.ancestor_chain_generation_ids, ("GEN-0002", "GEN-0001"))
        self.assertNotIn("GEN-0003", plan.clean_candidates)
        self.assertEqual(plan.recommended_generation_id, "GEN-0001")

    def test_co_package_healthy_lots_block_whole_package_rollback(self) -> None:
        """TRAP-57：干净祖先若会抹掉同包健康批次，则不是合格目标，转为墓碑原地屏蔽。"""
        # GEN-0003 增量段同时包含问题批次 LOT-BAD-1 与健康批次 LOT-HEALTHY-1（同包）
        self._commit_generation(
            [
                ("LOT-BAD-1", "RG-BAD-AR", "67-64-1", "丙酮 问题包"),
                ("LOT-HEALTHY-1", "RG-GOOD-AR", "67-66-3", "三氯甲烷 同包健康批次"),
            ],
            lock=2,
        )
        self.assertEqual(self.catalog.get_state().active_generation_id, "GEN-0003")

        res = self.revoker.revoke_lots(lot_ids=["LOT-BAD-1"], reason="同包断供防护")
        plan = res.rollback_plan
        self.assertEqual(plan.co_package_healthy_lot_ids, ("LOT-HEALTHY-1",))
        # GEN-0002/GEN-0001 干净但都不含 LOT-HEALTHY-1，回滚即断供，故无合格祖先
        self.assertEqual(plan.qualified_candidates, ())
        self.assertEqual(
            plan.strategy,
            RollbackStrategy.NO_QUALIFIED_ANCESTOR_TOMBSTONE,
        )
        self.assertEqual(plan.recommended_generation_id, "GEN-0003")
        in_place_cost = plan.option_costs[0]
        self.assertEqual(in_place_cost.sacrificed_healthy_count, 0)
        self.assertEqual(in_place_cost.retained_healthy_count, 1)

    def test_cost_decision_picks_rollback_when_supply_loss_is_zero(self) -> None:
        """TRAP-58：当干净祖先不牺牲任何同包健康批次时，存在合格目标并直接回滚（无需代价兜底）。"""
        # GEN-0003 仅含独立问题批次，无同包健康批次，GEN-0002 是合格干净祖先
        self._commit_generation(
            [("LOT-SOLO-BAD", "RG-SOLO-AR", "64-17-5", "乙醇 独立问题批次")],
            lock=2,
        )
        res = self.revoker.revoke_lots(lot_ids=["LOT-SOLO-BAD"], reason="独立批次召回")
        plan = res.rollback_plan
        self.assertEqual(plan.strategy, RollbackStrategy.ROLLBACK_TO_CLEAN_GENERATION)
        self.assertEqual(plan.recommended_generation_id, "GEN-0002")
        self.assertIn("GEN-0002", plan.qualified_candidates)
        self.assertEqual(plan.decision_basis, RecoveryDecisionBasis.NOT_REQUIRED)

    def test_cost_model_quantifies_supply_continuity_tradeoff(self) -> None:
        """TRAP-58：代价模型显式量化两条恢复路径的止损/供货代价，作为无合格祖先时的决策依据。"""
        # GEN-0003 整包：问题批次 + 2 个同包健康批次；干净祖先 GEN-0002 回滚会牺牲这 2 个健康批次
        self._commit_generation(
            [
                ("LOT-BAD-2", "RG-BAD2-AR", "67-64-1", "丙酮 问题包2"),
                ("LOT-OK-2", "RG-OK2-AR", "67-66-3", "氯仿 健康2"),
                ("LOT-OK-3", "RG-OK3-AR", "64-17-5", "乙醇 健康3"),
            ],
            lock=2,
        )
        from reagent_index_ops.recall_revoker import RecoveryCostWeights

        weighted = RecallRevokerService(
            self.catalog,
            cost_weights=RecoveryCostWeights(
                stop_loss_weight=3.0,
                supply_weight=5.0,
                switch_overhead=4.0,
                per_lot_supply_cost=2.0,
            ),
        )
        plan = weighted.preview_rollback_plan(extra_lot_ids=["LOT-BAD-2"])
        self.assertEqual(
            plan.strategy,
            RollbackStrategy.NO_QUALIFIED_ANCESTOR_TOMBSTONE,
        )
        self.assertEqual(plan.decision_basis, RecoveryDecisionBasis.STOP_LOSS_SPEED)

        in_place = next(
            c for c in plan.option_costs
            if c.strategy == RollbackStrategy.NO_QUALIFIED_ANCESTOR_TOMBSTONE
        )
        rollback = next(
            c for c in plan.option_costs
            if c.strategy == RollbackStrategy.NO_QUALIFIED_ANCESTOR_ROLLBACK
        )
        # 原地屏蔽：零切换开销、零健康批次牺牲
        self.assertEqual(in_place.stop_loss_cost, 0.0)
        self.assertEqual(in_place.sacrificed_healthy_count, 0)
        self.assertEqual(in_place.supply_cost, 0.0)
        # 最小损失回滚：承担切换开销 4.0*3.0，并因牺牲 2 个健康批次产生 2*2.0*5.0 供货代价
        self.assertEqual(rollback.sacrificed_healthy_count, 2)
        self.assertEqual(rollback.stop_loss_cost, 4.0)
        self.assertEqual(rollback.supply_cost, 4.0)
        self.assertEqual(rollback.total_cost, 3.0 * 4.0 + 5.0 * 4.0)
        self.assertGreater(rollback.total_cost, in_place.total_cost)


if __name__ == "__main__":
    unittest.main()
