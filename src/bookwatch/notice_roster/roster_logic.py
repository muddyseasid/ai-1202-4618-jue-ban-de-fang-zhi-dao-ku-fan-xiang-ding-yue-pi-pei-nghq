"""到馆通知名册的纯函数逻辑：授权核验、卷次匹配度计算与订阅权重融合排序。

设计要点（对应业务规则）：
- 授权过期、被撤权、角色权限不含特藏的读者一律剔除，不参与排序；
- 专等该卷次（watch_priority=volume）的读者在同分下优先，避免错过只能等下一册；
- 融合订阅权重与反向召回匹配度，末位再按登记先后（早登记优先）兜底，全序稳定可复算；
- 最终通知人数严格不超过名额，落选者进入候补并保留可观测轨迹。
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional, Sequence, Tuple

from bookwatch.copyright_gate.contracts import GazetteerVolAccessGrant
from bookwatch.copyright_gate.embargo_rules import BKW_SPECIAL_COLLECTION_ROLES
from bookwatch.notice_roster.contracts import (
    GazetteerVolNoticeCandidate,
    GazetteerVolSubscriberEligibility,
    GazetteerVolWatchRegistration,
)

# 专等该卷次的登记优先级标记。
BKW_VOLUME_PRIORITY = "volume"
BKW_GENERAL_PRIORITY = "general"

_BKW_TERM_RE = re.compile(r"[0-9a-zA-Z一-鿿]+")


def bkw_in_half_open(bkw_at: str, bkw_start: str, bkw_end: str) -> bool:
    """授权有效窗严格按左闭右开 [start, end) 判定（与 TRAP-19 保持一致）。"""
    return bkw_start <= bkw_at < bkw_end


def bkw_check_subscriber_acl(
    bkw_sub_id: str,
    bkw_grant: Optional[GazetteerVolAccessGrant],
    bkw_at: str,
) -> GazetteerVolSubscriberEligibility:
    """核验单名读者是否具备接收特藏到馆通知的资格。"""
    if bkw_grant is None:
        return GazetteerVolSubscriberEligibility(bkw_sub_id, False, "BKW_NO_ACCESS_GRANT")
    if bkw_grant.bkw_revoked:
        return GazetteerVolSubscriberEligibility(
            bkw_sub_id, False, "BKW_OPERATOR_SUSPENDED", bkw_grant.bkw_role, bkw_grant.bkw_tenant
        )
    if not bkw_in_half_open(bkw_at, bkw_grant.bkw_win_start, bkw_grant.bkw_win_end):
        return GazetteerVolSubscriberEligibility(
            bkw_sub_id, False, "BKW_GRANT_EXPIRED", bkw_grant.bkw_role, bkw_grant.bkw_tenant
        )
    if bkw_grant.bkw_role not in BKW_SPECIAL_COLLECTION_ROLES:
        return GazetteerVolSubscriberEligibility(
            bkw_sub_id, False, "BKW_ROLE_MISSING_SPECIAL_COLLECTION", bkw_grant.bkw_role, bkw_grant.bkw_tenant
        )
    return GazetteerVolSubscriberEligibility(
        bkw_sub_id, True, "BKW_ELIGIBLE", bkw_grant.bkw_role, bkw_grant.bkw_tenant
    )


def _bkw_term_set(text_blob: str) -> set[str]:
    tokens = _BKW_TERM_RE.findall(text_blob.lower())
    out: set[str] = set(tokens)
    for tok in tokens:
        if any("一" <= ch <= "鿿" for ch in tok) and len(tok) >= 2:
            for i in range(len(tok) - 1):
                out.add(tok[i:i + 2])
    return out


def bkw_volume_match(
    bkw_reg: GazetteerVolWatchRegistration,
    bkw_title: str,
    bkw_code: str,
    bkw_tags: Sequence[str],
) -> Tuple[float, Tuple[str, ...], str]:
    """计算读者登记条件与到馆卷次的匹配度（0~1），并返回命中词条与说明。"""
    doc_terms = _bkw_term_set(f"{bkw_title} {bkw_code} {' '.join(bkw_tags)}")
    if not doc_terms:
        return 0.0, (), "bkw:empty_document_terms"
    if not bkw_reg.bkw_terms:
        # 未给出细化词条时视为弱匹配的泛订阅，仍可入名单但匹配度最低。
        return 0.25, (), "bkw:generic_watch_no_terms"
    matched = sorted({t.lower() for t in bkw_reg.bkw_terms if t.lower() in doc_terms})
    if not matched:
        return 0.0, (), "bkw:no_term_overlap"
    score = len(matched) / float(len(set(bkw_reg.bkw_terms)))
    note = "bkw:volume_specific_match" if bkw_reg.bkw_priority == BKW_VOLUME_PRIORITY else "bkw:general_watch_match"
    return min(1.0, score), tuple(matched), note


def bkw_rank_notice_candidates(
    bkw_regs: Sequence[GazetteerVolWatchRegistration],
    bkw_title: str,
    bkw_code: str,
    bkw_tags: Sequence[str],
    bkw_weight_scale: float = 1.0,
    bkw_match_scale: float = 1.0,
) -> List[GazetteerVolNoticeCandidate]:
    """对已通过授权核验的登记执行匹配度计算与订阅权重融合，产出稳定全序候选。"""
    candidates: List[GazetteerVolNoticeCandidate] = []
    for reg in bkw_regs:
        match_score, matched_terms, note = bkw_volume_match(reg, bkw_title, bkw_code, bkw_tags)
        if match_score <= 0.0:
            # 匹配度为零（登记条件与该卷次无任何词条重合）不进入通知排序。
            continue
        weight_score = max(0.0, reg.bkw_sub_weight) * bkw_weight_scale
        final_score = weight_score + match_score * bkw_match_scale
        candidates.append(
            GazetteerVolNoticeCandidate(
                bkw_sub_id=reg.bkw_sub_id,
                vol_id=reg.vol_id,
                bkw_registered_at=reg.bkw_registered_at,
                bkw_sub_weight=reg.bkw_sub_weight,
                bkw_priority=reg.bkw_priority,
                bkw_match_score=match_score,
                bkw_weight_score=weight_score,
                bkw_final_score=final_score,
                bkw_match_terms=matched_terms,
                bkw_match_note=note,
            )
        )
    # 全序排序：融合分降序 → 专等该卷次优先 → 登记先后（早登记优先）→ 读者编号兜底。
    candidates.sort(
        key=lambda c: (
            -c.bkw_final_score,
            0 if c.bkw_priority == BKW_VOLUME_PRIORITY else 1,
            c.bkw_registered_at,
            c.bkw_sub_id,
        )
    )
    return candidates


def bkw_split_by_quota(
    bkw_candidates: Sequence[GazetteerVolNoticeCandidate],
    bkw_quota: int,
) -> Tuple[List[GazetteerVolNoticeCandidate], List[GazetteerVolNoticeCandidate]]:
    """按名额切分通知名单与候补名单，通知人数严格不超过名额。"""
    quota = max(0, int(bkw_quota))
    notified = list(bkw_candidates[:quota])
    waitlisted = list(bkw_candidates[quota:])
    return notified, waitlisted
