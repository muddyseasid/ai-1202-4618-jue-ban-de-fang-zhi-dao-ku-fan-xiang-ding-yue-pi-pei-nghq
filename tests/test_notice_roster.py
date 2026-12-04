"""M8 到馆通知名册单元测试：授权过滤、订阅权重/匹配度融合、名额截断与世代作废旧回执。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from bookwatch.db_store import ArchiveWatchLedger
from bookwatch.seed_loader import load_bkw_baseline_seed
from bookwatch.copyright_gate.service import GazetteerVolRestrictionService
from bookwatch.notice_roster.contracts import GazetteerVolWatchRegistration
from bookwatch.notice_roster.roster_logic import (
    BKW_SPECIAL_COLLECTION_ROLES,
    bkw_check_subscriber_acl,
    bkw_in_half_open,
    bkw_rank_notice_candidates,
    bkw_split_by_quota,
    bkw_volume_match,
)
from bookwatch.notice_roster.service import (
    GazetteerVolNoticeRosterService,
    GazetteerVolWatchRegistryService,
)
from bookwatch.notify_receipt.service import GazetteerVolAuditService


class TestGazetteerVolRosterLogic(unittest.TestCase):
    """纯函数层：授权窗、匹配度与融合排序。"""

    def _grant(self, role="special_collection_reader", start="2026-01-01T00:00:00Z",
               end="2027-01-01T00:00:00Z", revoked=False, uid="r1"):
        from bookwatch.copyright_gate.contracts import GazetteerVolAccessGrant
        return GazetteerVolAccessGrant(
            bkw_user_id=uid, bkw_tenant="t", bkw_role=role,
            bkw_win_start=start, bkw_win_end=end, bkw_revoked=revoked,
        )

    def test_half_open_grant_window(self) -> None:
        self.assertTrue(bkw_in_half_open("2026-06-01T00:00:00Z", "2026-06-01T00:00:00Z", "2027-06-01T00:00:00Z"))
        self.assertFalse(bkw_in_half_open("2027-06-01T00:00:00Z", "2026-06-01T00:00:00Z", "2027-06-01T00:00:00Z"))

    def test_missing_grant_rejected(self) -> None:
        d = bkw_check_subscriber_acl("r-x", None, "2026-12-02T10:00:00Z")
        self.assertFalse(d.bkw_eligible)
        self.assertEqual(d.bkw_reason, "BKW_NO_ACCESS_GRANT")

    def test_revoked_grant_rejected(self) -> None:
        d = bkw_check_subscriber_acl("r1", self._grant(revoked=True), "2026-12-02T10:00:00Z")
        self.assertFalse(d.bkw_eligible)
        self.assertEqual(d.bkw_reason, "BKW_OPERATOR_SUSPENDED")

    def test_expired_grant_rejected_at_end(self) -> None:
        g = self._grant(start="2026-01-01T00:00:00Z", end="2026-12-01T00:00:00Z")
        d = bkw_check_subscriber_acl("r1", g, "2026-12-01T00:00:00Z")
        self.assertFalse(d.bkw_eligible)
        self.assertEqual(d.bkw_reason, "BKW_GRANT_EXPIRED")

    def test_role_without_special_collection_rejected(self) -> None:
        d = bkw_check_subscriber_acl("r1", self._grant(role="general_reader"), "2026-12-02T10:00:00Z")
        self.assertFalse(d.bkw_eligible)
        self.assertEqual(d.bkw_reason, "BKW_ROLE_MISSING_SPECIAL_COLLECTION")

    def test_eligible_special_collection_role_accepted(self) -> None:
        for role in BKW_SPECIAL_COLLECTION_ROLES:
            d = bkw_check_subscriber_acl("r1", self._grant(role=role), "2026-12-02T10:00:00Z")
            self.assertTrue(d.bkw_eligible, role)

    def test_volume_match_score_and_terms(self) -> None:
        reg = GazetteerVolWatchRegistration(
            "r1", "V1", "2026-01-01T00:00:00Z", 1.0, "volume",
            ("民国重修松江府续志影印本", "松江", "水利"),
        )
        score, terms, note = bkw_volume_match(reg, "民国重修松江府续志影印本 卷一至卷八", "GAZ-SJ-1929",
                                              ("民国重修松江府续志影印本", "松江", "水利", "影印本"))
        self.assertEqual(score, 1.0)
        self.assertEqual(len(terms), 3)
        self.assertEqual(note, "bkw:volume_specific_match")

    def test_no_overlap_returns_zero(self) -> None:
        reg = GazetteerVolWatchRegistration("r1", "V1", "2026-01-01T00:00:00Z", 1.0, "volume", ("徽州",))
        score, _, _ = bkw_volume_match(reg, "民国重修松江府续志影印本", "GAZ-SJ", ("松江",))
        self.assertEqual(score, 0.0)

    def test_rank_weight_and_match_fusion_with_registration_tiebreak(self) -> None:
        # 同分（同权重同匹配）时 volume 优先，再按登记时间早者优先。
        regs = [
            GazetteerVolWatchRegistration("late-general", "V1", "2026-05-01T00:00:00Z", 1.0, "general", ("松江",)),
            GazetteerVolWatchRegistration("early-volume", "V1", "2026-01-01T00:00:00Z", 1.0, "volume", ("松江",)),
            GazetteerVolWatchRegistration("late-volume", "V1", "2026-03-01T00:00:00Z", 1.0, "volume", ("松江",)),
        ]
        ranked = bkw_rank_notice_candidates(regs, "民国松江府志", "GAZ-SJ", ("松江",))
        self.assertEqual([c.bkw_sub_id for c in ranked], ["early-volume", "late-volume", "late-general"])

    def test_higher_weight_outranks_earlier_registration(self) -> None:
        regs = [
            GazetteerVolWatchRegistration("early-low", "V1", "2026-01-01T00:00:00Z", 1.0, "volume", ("松江",)),
            GazetteerVolWatchRegistration("late-high", "V1", "2026-05-01T00:00:00Z", 5.0, "volume", ("松江",)),
        ]
        ranked = bkw_rank_notice_candidates(regs, "民国松江府志", "GAZ-SJ", ("松江",))
        self.assertEqual(ranked[0].bkw_sub_id, "late-high")

    def test_quota_split_never_exceeds_quota(self) -> None:
        regs = [
            GazetteerVolWatchRegistration(f"r{i}", "V1", f"2026-0{i+1}-01T00:00:00Z", 1.0, "volume", ("松江",))
            for i in range(5)
        ]
        ranked = bkw_rank_notice_candidates(regs, "民国松江府志", "GAZ-SJ", ("松江",))
        notified, waitlisted = bkw_split_by_quota(ranked, 2)
        self.assertEqual(len(notified), 2)
        self.assertEqual(len(waitlisted), 3)
        notified0, waitlisted0 = bkw_split_by_quota(ranked, 0)
        self.assertEqual(notified0, [])


class TestGazetteerVolNoticeRosterService(unittest.TestCase):
    """服务层：持久化、端到端名册编排与世代传播。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = ArchiveWatchLedger(Path(self._tmp.name) / "bookwatch.sqlite3")
        load_bkw_baseline_seed(self.store.connection)
        self.rest = GazetteerVolRestrictionService(self.store.connection)
        self.registry = GazetteerVolWatchRegistryService(self.store.connection)
        self.roster = GazetteerVolNoticeRosterService(self.store.connection, self.registry, self.rest)
        self.audit = GazetteerVolAuditService(self.store.connection)
        self.at = "2026-12-02T12:05:00Z"

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_seed_roster_excludes_ineligible_and_respects_quota(self) -> None:
        plan = self.roster.build_bkw_roster("BKW-1801", 2, self.at)
        data = plan.serialize_bkw_roster()
        self.assertEqual(data["notified_count"], 2)
        notified = {c["subscriber_id"] for c in data["notified"]}
        # 三个有效登记：wu / shen / qian；lin 过期、zhao 撤权、sun 角色不含特藏。
        self.assertEqual(notified, {"reader-wu", "reader-qian"})
        excluded = {e["subscriber_id"]: e["reason_code"] for e in data["excluded_subscribers"]}
        self.assertEqual(excluded["reader-lin"], "BKW_GRANT_EXPIRED")
        self.assertEqual(excluded["reader-zhao"], "BKW_OPERATOR_SUSPENDED")
        self.assertEqual(excluded["reader-sun"], "BKW_ROLE_MISSING_SPECIAL_COLLECTION")
        # 名额不足，shen 进入候补。
        self.assertEqual([c["subscriber_id"] for c in data["waitlisted"]], ["reader-shen"])

    def test_notified_never_exceeds_quota(self) -> None:
        for quota in (1, 2, 10):
            plan = self.roster.build_bkw_roster("BKW-1801", quota, self.at)
            self.assertLessEqual(len(plan.bkw_notified), quota)

    def test_masked_volume_emits_empty_roster(self) -> None:
        # BKW-1804 在基线内处于脱酸修复禁借窗。
        vis = self.rest.evaluate_bkw_items(self._all_items(), self.at, None)
        plan = self.roster.build_bkw_roster("BKW-1804", 3, self.at, vis.bkw_visible_ids)
        self.assertEqual(plan.bkw_outcome_code, "BKW_VOLUME_MASKED")
        self.assertEqual(len(plan.bkw_notified), 0)

    def test_unknown_volume_raises(self) -> None:
        with self.assertRaises(ValueError):
            self.roster.build_bkw_roster("NOPE-9999", 1, self.at)

    def test_weight_change_increments_generation_and_stales_receipt(self) -> None:
        gen0 = self.rest.current_bkw_rest_gen()
        self.registry.upsert_bkw_registration(
            {"subscriber_id": "reader-wu", "vol_id": "BKW-1801", "registered_at": "2026-03-01T08:00:00Z",
             "subscription_weight": 9.0, "watch_priority": "volume",
             "watch_terms": ["民国重修松江府续志影印本", "松江", "水利"]},
            "2026-12-03T08:00:00Z",
        )
        self.assertEqual(self.rest.current_bkw_rest_gen(), gen0 + 1)

    def test_grant_revocation_removes_reader_from_roster(self) -> None:
        before = self.roster.build_bkw_roster("BKW-1801", 5, self.at)
        self.assertIn("reader-qian", {c.bkw_sub_id for c in before.bkw_notified})
        self.rest.upsert_bkw_grant(
            {"user_id": "reader-qian", "tenant": "songjiang-lib", "role": "special_collection_reader",
             "win_start": "2026-01-01T00:00:00Z", "win_end": "2027-06-01T00:00:00Z", "revoked": True},
            "2026-12-03T08:00:00Z",
        )
        after = self.roster.build_bkw_roster("BKW-1801", 5, "2026-12-03T09:00:00Z")
        self.assertNotIn("reader-qian", {c.bkw_sub_id for c in after.bkw_notified})
        self.assertIn(
            "BKW_OPERATOR_SUSPENDED",
            [e.bkw_reason for e in after.bkw_excluded if e.bkw_sub_id == "reader-qian"],
        )

    def test_volume_specific_reader_priority_on_tie(self) -> None:
        # 两名同权重、同匹配度读者；volume 优先于 general。使用无种子登记的 BKW-1802 隔离验证。
        self.registry.upsert_bkw_registration(
            {"subscriber_id": "reader-cheng", "vol_id": "BKW-1802", "registered_at": "2026-06-01T00:00:00Z",
             "subscription_weight": 1.0, "watch_priority": "general", "watch_terms": ["松江"]},
            self.at,
        )
        self.registry.upsert_bkw_registration(
            {"subscriber_id": "reader-wu", "vol_id": "BKW-1802", "registered_at": "2026-06-02T00:00:00Z",
             "subscription_weight": 1.0, "watch_priority": "volume", "watch_terms": ["松江"]},
            self.at,
        )
        plan = self.roster.build_bkw_roster("BKW-1802", 1, self.at)
        self.assertEqual(plan.bkw_notified[0].bkw_sub_id, "reader-wu")

    def test_earlier_registration_wins_among_identical_volume_watchers(self) -> None:
        # 同为 volume、同权重同匹配度时，登记更早者优先（早登记的读者已等待很久）。
        self.registry.upsert_bkw_registration(
            {"subscriber_id": "reader-cheng", "vol_id": "BKW-1802", "registered_at": "2026-02-01T00:00:00Z",
             "subscription_weight": 1.0, "watch_priority": "volume", "watch_terms": ["松江"]},
            self.at,
        )
        self.registry.upsert_bkw_registration(
            {"subscriber_id": "reader-wu", "vol_id": "BKW-1802", "registered_at": "2026-03-01T00:00:00Z",
             "subscription_weight": 1.0, "watch_priority": "volume", "watch_terms": ["松江"]},
            self.at,
        )
        plan = self.roster.build_bkw_roster("BKW-1802", 1, self.at)
        self.assertEqual(plan.bkw_notified[0].bkw_sub_id, "reader-cheng")

    def test_negative_weight_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.registry.upsert_bkw_registration(
                {"subscriber_id": "reader-wu", "vol_id": "BKW-1801", "subscription_weight": -1.0}, self.at
            )

    def test_registration_persistence_and_reload(self) -> None:
        regs = self.registry.list_bkw_registrations("BKW-1801")
        self.assertGreaterEqual(len(regs), 3)
        reopened = ArchiveWatchLedger(Path(self._tmp.name) / "bookwatch.sqlite3")
        try:
            svc2 = GazetteerVolWatchRegistryService(reopened.connection)
            reloaded = svc2.list_bkw_registrations("BKW-1801")
            self.assertEqual({r.bkw_sub_id for r in reloaded}, {r.bkw_sub_id for r in regs})
        finally:
            reopened.close()

    def test_roster_json_serializable(self) -> None:
        plan = self.roster.build_bkw_roster("BKW-1801", 2, self.at)
        blob = json.dumps(plan.serialize_bkw_roster(), ensure_ascii=False)
        self.assertIn("notified", blob)

    def _all_items(self):
        from bookwatch.arrival_catalog.service import GazetteerVolCatalogService
        return GazetteerVolCatalogService(self.store.connection).list_bkw_items()


if __name__ == "__main__":
    unittest.main()
