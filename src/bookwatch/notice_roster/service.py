"""到馆通知名册服务：持久化读者缺书登记、核验授权并按名额排出通知清单。

世代传播约定：
- 登记写入 / 订阅权重调整与授权（grant）变更都推进 restriction 世代，
  因此旧回执在核验时会因 restriction 位漂移而立即作废（TRAP-35 / TRAP-53）。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Dict, List, Optional, Sequence

from bookwatch.arrival_catalog.contracts import GazetteerVolCatalogItem
from bookwatch.copyright_gate.contracts import GazetteerVolAccessGrant
from bookwatch.copyright_gate.service import GazetteerVolRestrictionService
from bookwatch.notice_roster.contracts import (
    GazetteerVolNoticeCandidate,
    GazetteerVolNoticeRoster,
    GazetteerVolSubscriberEligibility,
    GazetteerVolWatchRegistration,
)
from bookwatch.notice_roster.roster_logic import (
    BKW_GENERAL_PRIORITY,
    BKW_VOLUME_PRIORITY,
    bkw_check_subscriber_acl,
    bkw_rank_notice_candidates,
    bkw_split_by_quota,
)


class GazetteerVolWatchRegistryService:
    """管理读者针对具体卷次的缺书登记（含登记时间与订阅权重）。"""

    def __init__(self, bkw_conn: sqlite3.Connection) -> None:
        self._bkw_conn = bkw_conn

    def upsert_bkw_registration(self, bkw_payload: Dict[str, Any], bkw_at: str) -> Dict[str, Any]:
        bkw_sub_id = str(bkw_payload.get("subscriber_id", bkw_payload.get("user_id", ""))).strip()
        bkw_vol_id = str(bkw_payload.get("vol_id", bkw_payload.get("item_id", ""))).strip()
        if not bkw_sub_id or not bkw_vol_id:
            raise ValueError("BKW_INVALID_WATCH_REGISTRATION")
        bkw_registered_at = str(bkw_payload.get("registered_at", bkw_at)).strip()
        bkw_weight = float(bkw_payload.get("subscription_weight", bkw_payload.get("weight", 1.0)))
        if bkw_weight < 0.0:
            raise ValueError("BKW_NEGATIVE_SUBSCRIPTION_WEIGHT")
        bkw_priority = str(bkw_payload.get("watch_priority", bkw_payload.get("priority", BKW_GENERAL_PRIORITY))).strip()
        if bkw_priority not in (BKW_VOLUME_PRIORITY, BKW_GENERAL_PRIORITY):
            bkw_priority = BKW_GENERAL_PRIORITY
        raw_terms = bkw_payload.get("watch_terms", bkw_payload.get("terms", []))
        bkw_terms = tuple(str(t).strip() for t in raw_terms if str(t).strip()) if isinstance(raw_terms, list) else ()
        with self._bkw_conn:
            self._bkw_conn.execute(
                "INSERT INTO bkw_watch_registry "
                "(bkw_sub_id, vol_id, bkw_registered_at, bkw_sub_weight, bkw_priority, bkw_terms_json, bkw_updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(bkw_sub_id, vol_id) DO UPDATE SET "
                "bkw_registered_at=excluded.bkw_registered_at, bkw_sub_weight=excluded.bkw_sub_weight, "
                "bkw_priority=excluded.bkw_priority, bkw_terms_json=excluded.bkw_terms_json, bkw_updated_at=excluded.bkw_updated_at",
                (
                    bkw_sub_id,
                    bkw_vol_id,
                    bkw_registered_at,
                    bkw_weight,
                    bkw_priority,
                    json.dumps(list(bkw_terms), ensure_ascii=False),
                    bkw_at,
                ),
            )
            # 订阅权重 / 登记变化属于 restriction 域，推进世代以作废旧回执。
            self._bkw_conn.execute(
                "UPDATE bkw_edition_ledger SET bkw_generation = bkw_generation + 1, bkw_updated_at = ? WHERE bkw_domain_slot = ?",
                (bkw_at, "restriction"),
            )
        row = self._bkw_conn.execute(
            "SELECT bkw_generation FROM bkw_edition_ledger WHERE bkw_domain_slot = ?",
            ("restriction",),
        ).fetchone()
        return {
            "subscriber_id": bkw_sub_id,
            "vol_id": bkw_vol_id,
            "registered_at": bkw_registered_at,
            "subscription_weight": bkw_weight,
            "watch_priority": bkw_priority,
            "restriction_generation": int(row[0]) if row else 1,
        }

    def list_bkw_registrations(self, bkw_vol_id: Optional[str] = None) -> List[GazetteerVolWatchRegistration]:
        if bkw_vol_id:
            rows = self._bkw_conn.execute(
                "SELECT bkw_sub_id, vol_id, bkw_registered_at, bkw_sub_weight, bkw_priority, bkw_terms_json "
                "FROM bkw_watch_registry WHERE vol_id = ? ORDER BY bkw_registered_at ASC, bkw_sub_id ASC",
                (bkw_vol_id,),
            ).fetchall()
        else:
            rows = self._bkw_conn.execute(
                "SELECT bkw_sub_id, vol_id, bkw_registered_at, bkw_sub_weight, bkw_priority, bkw_terms_json "
                "FROM bkw_watch_registry ORDER BY vol_id ASC, bkw_registered_at ASC, bkw_sub_id ASC"
            ).fetchall()
        return [
            GazetteerVolWatchRegistration(
                bkw_sub_id=r[0],
                vol_id=r[1],
                bkw_registered_at=r[2],
                bkw_sub_weight=float(r[3]),
                bkw_priority=r[4],
                bkw_terms=tuple(json.loads(r[5])),
            )
            for r in rows
        ]


class GazetteerVolNoticeRosterService:
    """结合反向召回结果、授权与订阅权重，为单册到馆文献编排到馆通知清单。"""

    def __init__(
        self,
        bkw_conn: sqlite3.Connection,
        bkw_registry: Optional[GazetteerVolWatchRegistryService] = None,
        bkw_restriction: Optional[GazetteerVolRestrictionService] = None,
    ) -> None:
        self._bkw_conn = bkw_conn
        self.bkw_registry = bkw_registry or GazetteerVolWatchRegistryService(bkw_conn)
        self.bkw_restriction = bkw_restriction or GazetteerVolRestrictionService(bkw_conn)

    def _load_bkw_item(self, bkw_vol_id: str) -> Optional[GazetteerVolCatalogItem]:
        row = self._bkw_conn.execute(
            "SELECT vol_id, gazetteer_title, province_era, gazetteer_code, gazetteer_tags_json, preservation_grade, "
            "bkw_base_score, gazetteer_exp_pos, gazetteer_is_new, bkw_win_start, bkw_win_end, gazetteer_meta_json "
            "FROM bkw_active_gazetteers WHERE vol_id = ?",
            (bkw_vol_id,),
        ).fetchone()
        if row is None:
            return None
        return GazetteerVolCatalogItem(
            vol_id=row[0],
            gazetteer_title=row[1],
            province_era=row[2],
            gazetteer_code=row[3],
            bkw_tags=tuple(json.loads(row[4])),
            preservation_grade=float(row[5]),
            bkw_base_score=float(row[6]),
            gazetteer_exp_pos=int(row[7]),
            gazetteer_is_new=bool(row[8]),
            bkw_win_start=row[9],
            bkw_win_end=row[10],
            bkw_meta=json.loads(row[11]),
        )

    def build_bkw_roster(
        self,
        bkw_vol_id: str,
        bkw_quota: int,
        bkw_at: str,
        bkw_visible_ids: Optional[Sequence[str]] = None,
        bkw_match_scale: float = 1.0,
        bkw_weight_scale: float = 1.0,
    ) -> GazetteerVolNoticeRoster:
        item = self._load_bkw_item(bkw_vol_id)
        if item is None:
            raise ValueError(f"BKW_UNKNOWN_VOLUME:{bkw_vol_id}")
        quota = max(0, int(bkw_quota))
        trace: List[str] = ["bkw:load_watch_registrations", "bkw:acl_filter", "bkw:weight_match_fusion", "bkw:quota_split"]

        # 到馆文献自身被禁售 / 超出有效窗时不发通知。
        if bkw_visible_ids is not None and bkw_vol_id not in set(bkw_visible_ids):
            trace.append("bkw:volume_not_visible")
            return GazetteerVolNoticeRoster(
                vol_id=bkw_vol_id,
                gazetteer_title=item.gazetteer_title,
                bkw_quota=quota,
                bkw_rest_gen=self.bkw_restriction.current_bkw_rest_gen(),
                bkw_outcome_code="BKW_VOLUME_MASKED",
                bkw_trace=tuple(trace),
            )

        regs = self.bkw_registry.list_bkw_registrations(bkw_vol_id)
        if not regs:
            trace.append("bkw:no_registrations")
            return GazetteerVolNoticeRoster(
                vol_id=bkw_vol_id,
                gazetteer_title=item.gazetteer_title,
                bkw_quota=quota,
                bkw_rest_gen=self.bkw_restriction.current_bkw_rest_gen(),
                bkw_outcome_code="BKW_NO_WATCH_REGISTRATION",
                bkw_trace=tuple(trace),
            )

        eligible_regs: List[GazetteerVolWatchRegistration] = []
        excluded: List[GazetteerVolSubscriberEligibility] = []
        for reg in regs:
            grant = self.bkw_restriction.get_bkw_grant(reg.bkw_sub_id)
            decision = bkw_check_subscriber_acl(reg.bkw_sub_id, grant, bkw_at)
            if decision.bkw_eligible:
                eligible_regs.append(reg)
            else:
                excluded.append(decision)

        candidates = bkw_rank_notice_candidates(
            eligible_regs,
            item.gazetteer_title,
            item.gazetteer_code,
            item.bkw_tags,
            bkw_weight_scale=bkw_weight_scale,
            bkw_match_scale=bkw_match_scale,
        )
        notified, waitlisted = bkw_split_by_quota(candidates, quota)
        outcome = "BKW_ROSTER_OK" if notified else "BKW_NO_ELIGIBLE_NOTICE"
        if waitlisted:
            trace.append("bkw:quota_exhausted_waitlisted")
        return GazetteerVolNoticeRoster(
            vol_id=bkw_vol_id,
            gazetteer_title=item.gazetteer_title,
            bkw_quota=quota,
            bkw_rest_gen=self.bkw_restriction.current_bkw_rest_gen(),
            bkw_outcome_code=outcome,
            bkw_notified=tuple(notified),
            bkw_waitlisted=tuple(waitlisted),
            bkw_excluded=tuple(excluded),
            bkw_trace=tuple(trace),
        )
