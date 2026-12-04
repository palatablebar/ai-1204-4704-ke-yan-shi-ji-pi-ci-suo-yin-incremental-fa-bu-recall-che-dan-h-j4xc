"""链式哈希台账校验与七维世代一致性核对证明引擎。"""

from __future__ import annotations

from typing import Any

from reagent_index_ops.core.index_catalog import (
    IndexStateRecord,
    canonical_digest,
    compute_tombstone_digest,
)

from .contracts import ConsistencyCheckItem, ConsistencyProof


def verify_journal_hash_chain(entries: list[dict[str, Any]]) -> tuple[bool, str, str]:
    """逐条重算 SHA-256 哈希链，检测任何记录篡改、顺序错乱或前驱断裂。"""
    expected_prev = "GENESIS"
    for entry in entries:
        seq_no = int(entry["seq_no"])
        actual_prev = str(entry["prev_hash"])
        if actual_prev != expected_prev:
            return (
                False,
                expected_prev,
                f"第 {seq_no} 条台账前驱哈希断裂：期望 {expected_prev[:12]}，实际 {actual_prev[:12]}",
            )
        recomputed = canonical_digest(
            {
                "event_type": entry["event_type"],
                "generation_id": entry["generation_id"],
                "lock_version": int(entry["lock_version"]),
                "prev_hash": actual_prev,
                "payload": entry["payload"],
                "recorded_at": entry["recorded_at"],
            }
        )
        stored_hash = str(entry["entry_hash"])
        if recomputed != stored_hash:
            return (
                False,
                stored_hash,
                f"第 {seq_no} 条台账内容摘要被篡改：重算 {recomputed[:12]} != 记录 {stored_hash[:12]}",
            )
        expected_prev = stored_hash
    return True, expected_prev, f"链式哈希台账共 {len(entries)} 条全部校验通过"


def verify_lock_monotonicity(entries: list[dict[str, Any]], current_lock_version: int) -> tuple[bool, str]:
    """核验台账记录的乐观锁版本号单调不减且未超前于当前索引状态。"""
    prev_lock = 0
    for entry in entries:
        lv = int(entry["lock_version"])
        if lv < prev_lock:
            return False, f"第 {entry['seq_no']} 条台账锁版本倒退：{lv} < {prev_lock}"
        if lv > current_lock_version:
            return False, f"第 {entry['seq_no']} 条台账锁版本 {lv} 超前于当前状态 {current_lock_version}"
        prev_lock = lv
    return True, f"锁版本单调演进正常（0 -> {current_lock_version}）"


def verify_online_journal_reconciliation(
    entries: list[dict[str, Any]],
    state: IndexStateRecord,
) -> tuple[bool, str]:
    """对账线上激活世代/锁版本与链式台账最后一条切换类事件是否一致（TRAP-58）。

    防止数据库运行态被旁路改写后台账无法察觉：线上指针、锁版本必须能由台账最后一次
    SWITCH/ROLLBACK/COMMIT 事件解释。
    """
    if not entries:
        if state.active_generation_id is None and state.lock_version == 0:
            return True, "空台账与空初始运行态对账一致"
        return False, "台账为空但运行态已存在激活世代或非零锁版本"

    last = entries[-1]
    recorded_lock = int(last["lock_version"])
    if recorded_lock != state.lock_version:
        return (
            False,
            f"台账末条锁版本 {recorded_lock} 与线上 lock_version={state.lock_version} 不一致",
        )

    switch_events = [
        entry
        for entry in entries
        if str(entry["event_type"]) in ("SWITCH", "ROLLBACK", "COMMIT")
    ]
    if not switch_events:
        return True, f"无切换类事件，线上世代 {state.active_generation_id} 未被台账外改写"

    last_switch = switch_events[-1]
    recorded_generation = last_switch["generation_id"]
    if recorded_generation != state.active_generation_id:
        return (
            False,
            f"台账末条切换事件世代 {recorded_generation} 与线上激活世代 "
            f"{state.active_generation_id} 不一致，疑似旁路改写",
        )
    return (
        True,
        f"线上激活世代 {state.active_generation_id}、锁版本 {state.lock_version} 与台账末条事件对账一致",
    )


def verify_rollback_ancestry_reconciliation(
    state: IndexStateRecord,
    generations: list[dict[str, Any]] | None,
) -> tuple[bool, str]:
    """核验当前线上激活世代的祖先链完整可追溯，且不存在断裂/成环（TRAP-56/58）。"""
    if state.active_generation_id is None:
        return True, "无激活世代，祖先链对账跳过"
    if not generations:
        return False, f"激活世代 {state.active_generation_id} 存在但世代表为空"

    by_id = {str(gen["generation_id"]): gen for gen in generations}
    if state.active_generation_id not in by_id:
        return False, f"线上激活世代 {state.active_generation_id} 在世代表中缺失"

    cursor: str | None = state.active_generation_id
    depth = 0
    seen: set[str] = set()
    while cursor is not None:
        if cursor in seen:
            return False, f"世代祖先链在 {cursor} 处成环，链路不可信"
        seen.add(cursor)
        gen = by_id.get(cursor)
        if gen is None:
            return False, f"祖先链在 {cursor} 处断裂，父世代快照缺失"
        parent = gen.get("parent_generation_id")
        cursor = str(parent) if parent else None
        depth += 1
    return True, f"线上世代 {state.active_generation_id} 祖先链深度 {depth} 完整可追溯"


def build_consistency_proof(
    state: IndexStateRecord,
    active_generation: dict[str, Any] | None,
    active_tombstones: list[dict[str, Any]],
    cache_counts: tuple[int, int],
    journal_entries: list[dict[str, Any]],
    generations: list[dict[str, Any]] | None = None,
) -> ConsistencyProof:
    """对索引运行态执行多维交叉一致性核对并生成确定性证明摘要。"""
    checks: list[ConsistencyCheckItem] = []

    # 1. 激活世代指针与快照摘要核对
    if state.active_generation_id is None:
        checks.append(
            ConsistencyCheckItem(
                dimension="active_generation_digest",
                passed=True,
                expected="NONE",
                actual="NONE",
                detail="尚未发布激活世代（空初始态）",
            )
        )
    elif active_generation is None:
        checks.append(
            ConsistencyCheckItem(
                dimension="active_generation_digest",
                passed=False,
                expected=state.active_generation_id,
                actual="MISSING",
                detail=f"激活世代指针 {state.active_generation_id} 在世代快照表中缺失",
            )
        )
    else:
        recomputed_manifest = canonical_digest(active_generation["snapshot"])
        stored_manifest = str(active_generation["manifest_digest"])
        manifest_ok = recomputed_manifest == stored_manifest
        checks.append(
            ConsistencyCheckItem(
                dimension="active_generation_digest",
                passed=manifest_ok,
                expected=stored_manifest[:16],
                actual=recomputed_manifest[:16],
                detail=(
                    f"世代 {state.active_generation_id} 快照摘要核验通过"
                    if manifest_ok
                    else f"世代 {state.active_generation_id} 快照摘要不一致"
                ),
            )
        )

    # 2. 撤单墓碑摘要核对
    tombstone_lots = [str(item["lot_id"]) for item in active_tombstones]
    recomputed_tomb = compute_tombstone_digest(tombstone_lots)
    tomb_ok = recomputed_tomb == state.tombstone_digest
    checks.append(
        ConsistencyCheckItem(
            dimension="tombstone_digest",
            passed=tomb_ok,
            expected=state.tombstone_digest[:16],
            actual=recomputed_tomb[:16],
            detail=(
                f"激活墓碑 {len(tombstone_lots)} 条摘要与运行态一致"
                if tomb_ok
                else "墓碑表摘要与 index_state.tombstone_digest 不一致"
            ),
        )
    )

    # 3. 查询缓存洁净度核对
    total_cache, valid_cache = cache_counts
    stale_cache = total_cache - valid_cache
    cache_ok = stale_cache == 0
    checks.append(
        ConsistencyCheckItem(
            dimension="cache_hygiene",
            passed=cache_ok,
            expected="stale=0",
            actual=f"stale={stale_cache}, valid={valid_cache}",
            detail=(
                f"查询缓存无陈旧条目（当前有效缓存 {valid_cache} 条）"
                if cache_ok
                else f"发现 {stale_cache} 条未清理的陈旧查询缓存"
            ),
        )
    )

    # 4. 链式哈希台账核对
    chain_ok, tail_hash, chain_detail = verify_journal_hash_chain(journal_entries)
    checks.append(
        ConsistencyCheckItem(
            dimension="journal_hash_chain",
            passed=chain_ok,
            expected="VALID_CHAIN",
            actual="VALID_CHAIN" if chain_ok else "BROKEN_CHAIN",
            detail=chain_detail,
        )
    )

    # 5. 乐观锁版本单调性核对
    lock_ok, lock_detail = verify_lock_monotonicity(journal_entries, state.lock_version)
    checks.append(
        ConsistencyCheckItem(
            dimension="lock_version_monotonicity",
            passed=lock_ok,
            expected=f"<= {state.lock_version}",
            actual=f"state={state.lock_version}",
            detail=lock_detail,
        )
    )

    # 6. 线上运行态与链式台账对账（TRAP-58）
    reconcile_ok, reconcile_detail = verify_online_journal_reconciliation(journal_entries, state)
    checks.append(
        ConsistencyCheckItem(
            dimension="online_journal_reconciliation",
            passed=reconcile_ok,
            expected=f"gen={state.active_generation_id},lock={state.lock_version}",
            actual=f"gen={state.active_generation_id},lock={state.lock_version}",
            detail=reconcile_detail,
        )
    )

    # 7. 线上激活世代祖先链可追溯对账（TRAP-56/58）
    ancestry_ok, ancestry_detail = verify_rollback_ancestry_reconciliation(state, generations)
    checks.append(
        ConsistencyCheckItem(
            dimension="rollback_ancestry_chain",
            passed=ancestry_ok,
            expected="TRACEABLE_CHAIN",
            actual="TRACEABLE_CHAIN" if ancestry_ok else "BROKEN_CHAIN",
            detail=ancestry_detail,
        )
    )

    overall_ok = all(item.passed for item in checks)
    proof_digest = canonical_digest(
        {
            "consistent": overall_ok,
            "active_generation_id": state.active_generation_id,
            "lock_version": state.lock_version,
            "epoch_revision": state.epoch_revision,
            "tail_hash": tail_hash,
            "checks": [c.to_dict() for c in checks],
        }
    )[:24]

    return ConsistencyProof(
        consistent=overall_ok,
        active_generation_id=state.active_generation_id,
        lock_version=state.lock_version,
        epoch_revision=state.epoch_revision,
        journal_length=len(journal_entries),
        tail_hash=tail_hash,
        proof_digest=proof_digest,
        checks=tuple(checks),
    )
