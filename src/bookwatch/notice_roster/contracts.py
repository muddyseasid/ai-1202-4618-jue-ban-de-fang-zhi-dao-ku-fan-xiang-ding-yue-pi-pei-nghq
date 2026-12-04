"""到馆通知名册的数据契约：订阅登记、授权核验、排序候选与最终通知清单。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Tuple


@dataclass(frozen=True)
class GazetteerVolWatchRegistration:
    """读者针对某一册（卷）绝版地方志的缺书登记。"""

    bkw_sub_id: str
    vol_id: str
    bkw_registered_at: str
    bkw_sub_weight: float
    bkw_priority: str
    bkw_terms: Tuple[str, ...] = field(default_factory=tuple)

    def serialize_bkw_registration(self) -> Dict[str, Any]:
        return {
            "subscriber_id": self.bkw_sub_id,
            "vol_id": self.vol_id,
            "registered_at": self.bkw_registered_at,
            "subscription_weight": round(self.bkw_sub_weight, 6),
            "watch_priority": self.bkw_priority,
            "watch_terms": list(self.bkw_terms),
        }


@dataclass(frozen=True)
class GazetteerVolSubscriberEligibility:
    """单名读者授权核验结论（授权过期 / 撤权 / 角色缺特藏均不入名单）。"""

    bkw_sub_id: str
    bkw_eligible: bool
    bkw_reason: str
    bkw_role: str = ""
    bkw_tenant: str = ""

    def serialize_bkw_eligibility(self) -> Dict[str, Any]:
        return {
            "subscriber_id": self.bkw_sub_id,
            "eligible": self.bkw_eligible,
            "reason_code": self.bkw_reason,
            "role": self.bkw_role,
            "tenant": self.bkw_tenant,
        }


@dataclass(frozen=True)
class GazetteerVolNoticeCandidate:
    """通过授权过滤、参与排序的通知候选。"""

    bkw_sub_id: str
    vol_id: str
    bkw_registered_at: str
    bkw_sub_weight: float
    bkw_priority: str
    bkw_match_score: float
    bkw_weight_score: float
    bkw_final_score: float
    bkw_match_terms: Tuple[str, ...] = field(default_factory=tuple)
    bkw_match_note: str = ""

    def serialize_bkw_candidate(self) -> Dict[str, Any]:
        return {
            "subscriber_id": self.bkw_sub_id,
            "vol_id": self.vol_id,
            "registered_at": self.bkw_registered_at,
            "subscription_weight": round(self.bkw_sub_weight, 6),
            "watch_priority": self.bkw_priority,
            "match_score": round(self.bkw_match_score, 6),
            "weight_score": round(self.bkw_weight_score, 6),
            "final_score": round(self.bkw_final_score, 6),
            "matched_terms": list(self.bkw_match_terms),
            "match_note": self.bkw_match_note,
        }


@dataclass(frozen=True)
class GazetteerVolNoticeRoster:
    """同一册到馆文献最终排出的到馆通知清单（不超过名额）。"""

    vol_id: str
    gazetteer_title: str
    bkw_quota: int
    bkw_rest_gen: int
    bkw_outcome_code: str
    bkw_notified: Tuple[GazetteerVolNoticeCandidate, ...] = field(default_factory=tuple)
    bkw_waitlisted: Tuple[GazetteerVolNoticeCandidate, ...] = field(default_factory=tuple)
    bkw_excluded: Tuple[GazetteerVolSubscriberEligibility, ...] = field(default_factory=tuple)
    bkw_trace: Tuple[str, ...] = field(default_factory=tuple)

    def serialize_bkw_roster(self) -> Dict[str, Any]:
        return {
            "vol_id": self.vol_id,
            "title": self.gazetteer_title,
            "quota": self.bkw_quota,
            "notified_count": len(self.bkw_notified),
            "waitlisted_count": len(self.bkw_waitlisted),
            "restriction_generation": self.bkw_rest_gen,
            "outcome_code": self.bkw_outcome_code,
            "notified": [c.serialize_bkw_candidate() for c in self.bkw_notified],
            "waitlisted": [c.serialize_bkw_candidate() for c in self.bkw_waitlisted],
            "excluded_subscribers": [e.serialize_bkw_eligibility() for e in self.bkw_excluded],
            "roster_trace": list(self.bkw_trace),
        }
