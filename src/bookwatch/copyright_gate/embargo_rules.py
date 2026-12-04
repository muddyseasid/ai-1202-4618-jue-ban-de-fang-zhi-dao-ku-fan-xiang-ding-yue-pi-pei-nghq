from typing import Dict, List, Optional, Sequence, Tuple

from bookwatch.arrival_catalog.contracts import GazetteerVolCatalogItem
from bookwatch.copyright_gate.contracts import (
    GazetteerVolAccessGrant,
    GazetteerVolGateDecision,
    GazetteerVolRestrictionRule,
)

# 具备特藏阅览权限的角色白名单；角色不含特藏者即使授权有效也一律拦截。
BKW_SPECIAL_COLLECTION_ROLES: frozenset[str] = frozenset(
    {"special_collection_reader", "special_collector", "curator", "librarian"}
)


def bkw_in_half_open(bkw_at: str, bkw_start: str, bkw_end: str) -> bool:
    return bkw_start <= bkw_at < bkw_end


def bkw_verify_user_acl(
    book_arrival: GazetteerVolCatalogItem,
    bkw_grant: Optional[GazetteerVolAccessGrant],
    bkw_at: str,
) -> Optional[str]:
    """核验读者授权：无授权、撤权、授权过期（左闭右开窗）或角色缺特藏均返回拦截原因。"""
    if bkw_grant is None:
        # 未携带授权身份时沿用既有公开可见语义（匿名采编检索不受读者授权约束）。
        return None
    if bkw_grant.bkw_revoked:
        return "BKW_OPERATOR_SUSPENDED"
    if not bkw_in_half_open(bkw_at, bkw_grant.bkw_win_start, bkw_grant.bkw_win_end):
        return "BKW_GRANT_EXPIRED"
    if bkw_grant.bkw_role not in BKW_SPECIAL_COLLECTION_ROLES:
        return "BKW_ROLE_MISSING_SPECIAL_COLLECTION"
    return None


def bkw_evaluate_visibility(
    book_arrivals: Sequence[GazetteerVolCatalogItem],
    bkw_rules: Sequence[GazetteerVolRestrictionRule],
    bkw_at: str,
    bkw_grant: Optional[GazetteerVolAccessGrant] = None,
) -> Tuple[List[str], List[GazetteerVolGateDecision], bool, str]:
    bkw_by_id: Dict[str, List[GazetteerVolRestrictionRule]] = {}
    for bkw_rule in bkw_rules:
        bkw_by_id.setdefault(bkw_rule.vol_id, []).append(bkw_rule)

    bkw_vis: List[str] = []
    bkw_blk: List[GazetteerVolGateDecision] = []

    for book_arrival in sorted(book_arrivals, key=lambda x: x.vol_id):
        bkw_irules = sorted(bkw_by_id.get(book_arrival.vol_id, []), key=lambda r: (r.bkw_win_start, r.bkw_block_reason))
        bkw_hit_reason: Optional[str] = None
        for bkw_rule in bkw_irules:
            if bkw_rule.bkw_is_blocked and bkw_in_half_open(bkw_at, bkw_rule.bkw_win_start, bkw_rule.bkw_win_end):
                bkw_hit_reason = bkw_rule.bkw_block_reason
                break
        if bkw_hit_reason is not None:
            bkw_blk.append(GazetteerVolGateDecision(book_arrival.vol_id, False, bkw_hit_reason))
            continue

        if not bkw_in_half_open(bkw_at, book_arrival.bkw_win_start, book_arrival.bkw_win_end):
            bkw_blk.append(GazetteerVolGateDecision(book_arrival.vol_id, False, "BKW_OUTSIDE_EFFECTIVE_WINDOW"))
            continue

        bkw_acl_err = bkw_verify_user_acl(book_arrival, bkw_grant, bkw_at)
        if bkw_acl_err is not None:
            bkw_blk.append(GazetteerVolGateDecision(book_arrival.vol_id, False, bkw_acl_err))
            continue

        bkw_vis.append(book_arrival.vol_id)

    if not book_arrivals:
        return [], bkw_blk, False, "BKW_CORPUS_EMPTY"
    if not bkw_vis:
        bkw_top = bkw_blk[0].bkw_block_reason if bkw_blk else "BKW_ALL_MASKED"
        return [], bkw_blk, True, bkw_top
    return bkw_vis, bkw_blk, False, ""
