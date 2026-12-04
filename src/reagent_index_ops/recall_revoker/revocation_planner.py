"""问题批次撤单墓碑构建、影响范围扫描与回滚目标世代计算引擎。

回滚目标的硬约束（见需求与 TRAP-55/56/57/58）：
1. 回滚目标只能落在「当前生效世代」的祖先链（parent_generation_id 链，含自身）上，
   历史世代图中的旁支一律排除，严禁把线上切到非祖先旁支。
2. 整包回退会让同包（同一增量段）健康批次的索引数据一起丢失而断供，因此合格目标还必须
   保留全部同包健康批次可召回。
3. 若祖先链上不存在兼顾「干净 + 同包健康批次可召回」的目标，则不盲目回滚，而是按
   止损速度与供货连续性的加权代价在「墓碑原地屏蔽」与「最小损失祖先回滚」之间决策。
"""

from __future__ import annotations

import hashlib
from typing import Any

from .contracts import (
    DEFAULT_RECOVERY_COST_WEIGHTS,
    RecallImpactReport,
    RecoveryCostWeights,
    RecoveryDecisionBasis,
    RecoveryOptionCost,
    RevocationTombstone,
    RollbackStrategy,
    RollbackTargetPlan,
)


def build_tombstone_records(
    target_lot_ids: list[str],
    lot_metadata: dict[str, dict[str, Any]],
    reason: str,
    severity: str,
    revoked_at: str,
) -> tuple[RevocationTombstone, ...]:
    """为每个被召回批次生成确定性墓碑实体，补齐历史索引中的 CAS 号与试剂编码。"""
    tombstones: list[RevocationTombstone] = []
    seen: set[str] = set()
    norm_severity = severity.strip().upper() or "HIGH"
    clean_reason = reason.strip() or "紧急质检召回撤单"

    for raw_id in target_lot_ids:
        lot_id = str(raw_id).strip()
        if not lot_id or lot_id in seen:
            continue
        seen.add(lot_id)
        meta = lot_metadata.get(lot_id, {})
        cas_no = str(meta.get("cas_no", "UNKNOWN"))
        reagent_code = str(meta.get("reagent_code", "UNKNOWN"))
        key_hash = hashlib.sha256(f"{lot_id}|{revoked_at}".encode("utf-8")).hexdigest()[:12]
        tombstones.append(
            RevocationTombstone(
                tombstone_id=f"TMB-{key_hash}",
                lot_id=lot_id,
                cas_no=cas_no,
                reagent_code=reagent_code,
                reason=clean_reason,
                severity=norm_severity,
                revoked_at=revoked_at,
            )
        )
    return tuple(tombstones)


def scan_recall_impact(
    generations: list[dict[str, Any]],
    active_generation_id: str | None,
    newly_recalled_lots: set[str],
    all_active_tombstone_lots: set[str],
) -> RecallImpactReport:
    """扫描所有已提交世代，计算被召回批次波及的世代、试剂编码以及清空风险。"""
    affected_gens: list[str] = []
    affected_codes: set[str] = set()
    affected_cas: set[str] = set()
    active_docs: dict[str, dict[str, Any]] = {}

    for gen in generations:
        gen_id = str(gen["generation_id"])
        docs: dict[str, dict[str, Any]] = gen["snapshot"].get("documents", {})
        if gen_id == active_generation_id:
            active_docs = docs
        hits = [lid for lid in newly_recalled_lots if lid in docs]
        if hits:
            affected_gens.append(gen_id)
            for lid in hits:
                affected_codes.add(str(docs[lid]["reagent_code"]))
                affected_cas.add(str(docs[lid]["cas_no"]))

    active_affected = active_generation_id in affected_gens if active_generation_id else False
    remaining_active = 0
    code_surviving_counts: dict[str, int] = {code: 0 for code in affected_codes}
    for lid, doc in active_docs.items():
        if lid in all_active_tombstone_lots:
            continue
        remaining_active += 1
        code = str(doc["reagent_code"])
        if code in code_surviving_counts:
            code_surviving_counts[code] += 1

    depleted = sorted(code for code, cnt in code_surviving_counts.items() if cnt == 0)
    return RecallImpactReport(
        recalled_lot_ids=tuple(sorted(newly_recalled_lots)),
        affected_generations=tuple(affected_gens),
        affected_reagent_codes=tuple(sorted(affected_codes)),
        affected_cas_numbers=tuple(sorted(affected_cas)),
        active_generation_affected=active_affected,
        depleted_reagent_codes=tuple(depleted),
        remaining_active_docs=remaining_active,
    )


def _index_generations(generations: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {str(gen["generation_id"]): gen for gen in generations}


def trace_ancestor_chain(
    generations: list[dict[str, Any]],
    active_generation_id: str | None,
) -> list[dict[str, Any]]:
    """沿 parent_generation_id 回溯当前生效世代的祖先链，返回从最新（生效世代）到最早根的有序世代。

    仅祖先链上的世代允许作为回滚目标；历史图中的其它分支（旁支）被严格排除。
    对缺失父世代做防御性截断，避免损坏数据导致死循环。
    """
    if not active_generation_id:
        return []
    by_id = _index_generations(generations)
    chain: list[dict[str, Any]] = []
    cursor: str | None = active_generation_id
    visited: set[str] = set()
    while cursor is not None:
        if cursor in visited:  # 防御性：异常成环时立即终止
            break
        visited.add(cursor)
        gen = by_id.get(cursor)
        if gen is None:
            break
        chain.append(gen)
        parent = gen.get("parent_generation_id")
        cursor = str(parent) if parent else None
    return chain


def _segment_lot_ids(gen: dict[str, Any]) -> set[str]:
    """读取该世代自身增量段（整包）引入的批次号集合。"""
    segment = gen.get("segment")
    if isinstance(segment, dict):
        docs = segment.get("documents", {})
        if isinstance(docs, dict):
            return {str(lid) for lid in docs.keys()}
    # 兜底：持久化层未挂载 segment 时退化为该世代快照文档集
    return {str(lid) for lid in gen["snapshot"].get("documents", {}).keys()}


def collect_co_package_healthy_lots(
    generations: list[dict[str, Any]],
    active_generation_id: str | None,
    recalled_lots: set[str],
) -> tuple[str, ...]:
    """识别与被召回批次同包（同一增量段）、但自身健康（未被撤单）的批次。

    这些批次在回滚后必须仍可召回，整包回退若把它们一并抹掉即构成断供，需要被代价模型捕获。
    """
    healthy: set[str] = set()
    for gen in generations:
        segment_lots = _segment_lot_ids(gen)
        if not (segment_lots & recalled_lots):
            continue
        for lid in segment_lots:
            if lid not in recalled_lots:
                healthy.add(lid)
    # 仅保留当前生效世代实际在线的健康批次（已经下线/删除的批次不构成供货连续性损失）
    by_id = _index_generations(generations)
    active_gen = by_id.get(str(active_generation_id)) if active_generation_id else None
    if active_gen is not None:
        active_docs = set(active_gen["snapshot"].get("documents", {}).keys())
        healthy = {lid for lid in healthy if lid in active_docs}
    return tuple(sorted(healthy))


def _gen_doc_ids(gen: dict[str, Any]) -> set[str]:
    return set(gen["snapshot"].get("documents", {}).keys())


def _evaluate_option(
    strategy: RollbackStrategy,
    target_gen: dict[str, Any] | None,
    target_generation_id: str | None,
    is_ancestor: bool,
    contaminated: bool,
    co_package_healthy: set[str],
    weights: RecoveryCostWeights,
    includes_switch: bool,
) -> RecoveryOptionCost:
    """评估单条恢复路径的止损与供货代价。"""
    if target_gen is not None:
        target_docs = _gen_doc_ids(target_gen)
    else:
        target_docs = set()
    sacrificed = tuple(sorted(lid for lid in co_package_healthy if lid not in target_docs))
    retained = tuple(sorted(lid for lid in co_package_healthy if lid in target_docs))

    stop_loss_cost = weights.switch_overhead if includes_switch else 0.0
    supply_cost = weights.per_lot_supply_cost * len(sacrificed)
    total_cost = (
        weights.stop_loss_weight * stop_loss_cost
        + weights.supply_weight * supply_cost
    )
    return RecoveryOptionCost(
        strategy=strategy,
        target_generation_id=target_generation_id,
        is_ancestor_of_active=is_ancestor,
        contaminated=contaminated,
        sacrificed_healthy_lot_ids=sacrificed,
        sacrificed_healthy_count=len(sacrificed),
        retained_healthy_lot_ids=retained,
        retained_healthy_count=len(retained),
        stop_loss_cost=stop_loss_cost,
        supply_cost=supply_cost,
        total_cost=total_cost,
    )


def compute_rollback_target(
    generations: list[dict[str, Any]],
    active_generation_id: str | None,
    all_active_tombstone_lots: set[str],
    cost_weights: RecoveryCostWeights | None = None,
) -> RollbackTargetPlan:
    """仅在当前生效世代的祖先链上计算安全回滚目标，并保护同包健康批次不被整包回退抹掉。"""
    weights = cost_weights or DEFAULT_RECOVERY_COST_WEIGHTS
    total_scanned = len(generations)

    if not active_generation_id or not generations:
        return RollbackTargetPlan(
            strategy=RollbackStrategy.NO_ACTIVE_GENERATION,
            current_generation_id=active_generation_id,
            recommended_generation_id=None,
            scanned_generations=total_scanned,
            ancestor_chain_generation_ids=(),
            clean_candidates=(),
            qualified_candidates=(),
            co_package_healthy_lot_ids=(),
            excluded_side_branch_generation_ids=(),
            decision_basis=RecoveryDecisionBasis.NOT_REQUIRED,
            cost_weights=weights,
            option_costs=(),
            rationale="当前尚未激活任何索引世代，无需执行回滚切换",
        )

    ancestor_chain = trace_ancestor_chain(generations, active_generation_id)
    ancestor_ids = {str(gen["generation_id"]) for gen in ancestor_chain}
    side_branch_ids = tuple(
        sorted(
            str(gen["generation_id"])
            for gen in generations
            if str(gen["generation_id"]) not in ancestor_ids
        )
    )
    chain_ids_ordered = tuple(str(gen["generation_id"]) for gen in ancestor_chain)

    co_package_healthy = set(
        collect_co_package_healthy_lots(generations, active_generation_id, all_active_tombstone_lots)
    )

    def is_clean(gen: dict[str, Any]) -> bool:
        docs = _gen_doc_ids(gen)
        return not any(lid in docs for lid in all_active_tombstone_lots)

    def preserves_co_package(gen: dict[str, Any]) -> bool:
        docs = _gen_doc_ids(gen)
        return all(lid in docs for lid in co_package_healthy)

    clean_chain = [gen for gen in ancestor_chain if is_clean(gen)]
    clean_candidates = tuple(str(gen["generation_id"]) for gen in clean_chain)
    qualified = [gen for gen in clean_chain if preserves_co_package(gen)]
    qualified_candidates = tuple(str(gen["generation_id"]) for gen in qualified)

    active_gen = ancestor_chain[0]
    active_contaminated = not is_clean(active_gen)

    # 情形一：当前生效世代本身即干净（墓碑原地过滤即可），无需任何切换。
    if not active_contaminated:
        option = _evaluate_option(
            strategy=RollbackStrategy.TOMBSTONE_FILTER_IN_PLACE,
            target_gen=active_gen,
            target_generation_id=active_generation_id,
            is_ancestor=True,
            contaminated=False,
            co_package_healthy=co_package_healthy,
            weights=weights,
            includes_switch=False,
        )
        return RollbackTargetPlan(
            strategy=RollbackStrategy.TOMBSTONE_FILTER_IN_PLACE,
            current_generation_id=active_generation_id,
            recommended_generation_id=active_generation_id,
            scanned_generations=total_scanned,
            ancestor_chain_generation_ids=chain_ids_ordered,
            clean_candidates=clean_candidates,
            qualified_candidates=qualified_candidates,
            co_package_healthy_lot_ids=tuple(sorted(co_package_healthy)),
            excluded_side_branch_generation_ids=side_branch_ids,
            decision_basis=RecoveryDecisionBasis.NOT_REQUIRED,
            cost_weights=weights,
            option_costs=(option,),
            rationale=(
                f"当前激活世代 {active_generation_id} 不含被召回批次，保持现状并保留墓碑实时防护，"
                "同包健康批次全部在线可召回"
            ),
        )

    # 情形二：祖先链上存在兼顾「干净 + 同包健康批次可召回」的目标，取其中最新者（回滚距离最短）。
    if qualified:
        best = qualified[0]  # ancestor_chain 已按从新到旧排序
        best_id = str(best["generation_id"])
        option = _evaluate_option(
            strategy=RollbackStrategy.ROLLBACK_TO_CLEAN_GENERATION,
            target_gen=best,
            target_generation_id=best_id,
            is_ancestor=True,
            contaminated=False,
            co_package_healthy=co_package_healthy,
            weights=weights,
            includes_switch=True,
        )
        return RollbackTargetPlan(
            strategy=RollbackStrategy.ROLLBACK_TO_CLEAN_GENERATION,
            current_generation_id=active_generation_id,
            recommended_generation_id=best_id,
            scanned_generations=total_scanned,
            ancestor_chain_generation_ids=chain_ids_ordered,
            clean_candidates=clean_candidates,
            qualified_candidates=qualified_candidates,
            co_package_healthy_lot_ids=tuple(sorted(co_package_healthy)),
            excluded_side_branch_generation_ids=side_branch_ids,
            decision_basis=RecoveryDecisionBasis.NOT_REQUIRED,
            cost_weights=weights,
            option_costs=(option,),
            rationale=(
                f"当前激活世代 {active_generation_id} 已被问题批次污染；在其祖先链上选取最新合格洁净世代 "
                f"{best_id}，该世代不含撤单批次且保留全部 {len(co_package_healthy)} 个同包健康批次可召回"
            ),
        )

    # 情形三：祖先链上没有合格目标 —— 按止损速度 vs 供货连续性代价决策恢复方式。
    # 路径 A：墓碑原地屏蔽（不切换，零切换开销，但问题批次由实时墓碑过滤）。
    in_place_option = _evaluate_option(
        strategy=RollbackStrategy.NO_QUALIFIED_ANCESTOR_TOMBSTONE,
        target_gen=active_gen,
        target_generation_id=active_generation_id,
        is_ancestor=True,
        contaminated=True,
        co_package_healthy=co_package_healthy,
        weights=weights,
        includes_switch=False,
    )

    option_costs: list[RecoveryOptionCost] = [in_place_option]
    rollback_option: RecoveryOptionCost | None = None
    if clean_chain:
        # 路径 B：在干净祖先里选择牺牲同包健康批次最少（并列取最新）的世代做最小损失回滚。
        def rollback_sort_key(gen: dict[str, Any]) -> tuple[int, int]:
            docs = _gen_doc_ids(gen)
            sacrificed = sum(1 for lid in co_package_healthy if lid not in docs)
            return sacrificed, int(gen["seq_num"])

        best_clean = min(clean_chain, key=rollback_sort_key)
        rollback_option = _evaluate_option(
            strategy=RollbackStrategy.NO_QUALIFIED_ANCESTOR_ROLLBACK,
            target_gen=best_clean,
            target_generation_id=str(best_clean["generation_id"]),
            is_ancestor=True,
            contaminated=False,
            co_package_healthy=co_package_healthy,
            weights=weights,
            includes_switch=True,
        )
        option_costs.append(rollback_option)

    choose_rollback = (
        rollback_option is not None
        and rollback_option.total_cost < in_place_option.total_cost
    )

    if choose_rollback and rollback_option is not None:
        strategy = RollbackStrategy.NO_QUALIFIED_ANCESTOR_ROLLBACK
        recommended = rollback_option.target_generation_id
        basis = RecoveryDecisionBasis.SUPPLY_CONTINUITY
        rationale = (
            "祖先链上无同时满足干净与同包健康批次可召回的目标；代价评估显示最小损失回滚至 "
            f"{recommended} 的总代价 {rollback_option.total_cost:.3f} 低于墓碑原地屏蔽 "
            f"{in_place_option.total_cost:.3f}，按供货连续性优先执行回滚（仍牺牲 "
            f"{rollback_option.sacrificed_healthy_count} 个同包健康批次）"
        )
    else:
        strategy = RollbackStrategy.NO_QUALIFIED_ANCESTOR_TOMBSTONE
        recommended = active_generation_id
        basis = RecoveryDecisionBasis.STOP_LOSS_SPEED
        rationale = (
            "祖先链上无同时满足干净与同包健康批次可召回的目标；采用墓碑原地屏蔽，零切换开销即时止损，"
            f"保留全部 {len(co_package_healthy)} 个同包健康批次在线可召回，问题批次由实时墓碑过滤拦截，"
            "待后续提交净化世代后再切换"
        )

    return RollbackTargetPlan(
        strategy=strategy,
        current_generation_id=active_generation_id,
        recommended_generation_id=recommended,
        scanned_generations=total_scanned,
        ancestor_chain_generation_ids=chain_ids_ordered,
        clean_candidates=clean_candidates,
        qualified_candidates=(),
        co_package_healthy_lot_ids=tuple(sorted(co_package_healthy)),
        excluded_side_branch_generation_ids=side_branch_ids,
        decision_basis=basis,
        cost_weights=weights,
        option_costs=tuple(option_costs),
        rationale=rationale,
    )
