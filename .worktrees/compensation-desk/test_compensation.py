# -*- coding: utf-8 -*-
"""补时台端到端测试：可用时段计算 + 补时台账，纯标准库 unittest。

覆盖任务要点：
  1. “有页净化”与“订单已能履行”的区别（成组/容量、占用、清洁记录）；
  2. 两个维护任务短暂重叠、一件撤销导致净化提前时的并集口径；
  3. 多释放一张合格页对本单影响时长的改变；
  4. 早出补时（provisional）→ 抵扣 → 最终结算（topup/trim，已用不追回）；
  5. 未购补时权益档次：不发额度、后续预约不被抵扣；
  6. 租户视图不暴露别家使用记录；
  7. 班中询价与结束后对账两张单都办得通。
"""

import unittest

from bufferpool import PageState
from compensation import (
    AvailabilityCalculator, AvailabilityReport, CompensationDesk,
    CreditStatus, EntryKind, MaintenanceState, OrderSpec,
    TierEntitlement, build_four_page_shift,
)


# --------------------------------------------------------------------------
# 共用时间线夹具（对应任务设定：四张页、连续两页的单、两个短暂重叠维护）
# --------------------------------------------------------------------------
def build_overlap_timeline(early_sanitize_p2: bool = False,
                           long_outage: bool = False):
    pool, m, tl, jia, lid, (p0, p1) = build_four_page_shift()
    yi = pool.new_tenant("乙")
    order = OrderSpec("O1", "乙", count=2, contiguous=True,
                      start_minute=5, end_minute=20)

    tl.advance(7)                                       # t=7：甲仍占用 P0、P1
    t1 = tl.open_maintenance([p0, p1], note="回收相邻两页")
    tl.handback(jia, lid)
    tl.advance(3)                                       # t=10
    t2 = tl.open_maintenance([2], note="净化脏页 P2")   # 与 T1 短暂重叠
    tl.advance(2)                                       # t=12
    if early_sanitize_p2:
        tl.complete_maintenance(t2)
    else:
        tl.cancel_maintenance(t2)
    tl.advance(3)                                       # t=15
    tl.sanitize_page(p0, tid=t1)
    if long_outage:
        tl.advance(10)                                  # t=25
        tl.sanitize_page(p1, tid=t1)
        tl.complete_maintenance(t1, pids=[])
        order.end_minute = 30
    else:
        tl.advance(5)                                   # t=20
        tl.sanitize_page(p1, tid=t1)
        tl.complete_maintenance(t1, pids=[])
    return pool, m, tl, yi, order, t1, t2


class AvailabilityCalculatorTests(unittest.TestCase):
    def test_sanitized_page_alone_does_not_fulfill_contiguous_order(self):
        """有页净化 ≠ 订单已能履行：P3 干净但只有一张，连续两页单仍不能成交。"""
        pool, m, tl, yi, order, _, _ = build_overlap_timeline()
        calc = AvailabilityCalculator(tl)

        # 窗口起始：P0、P1 被甲占用，P2 脏，P3 干净——单页合格、成组不合格
        frame5 = tl.frame(5)
        self.assertEqual(frame5[3].state, PageState.CLEAN)
        report = calc.calculate(order)
        self.assertEqual(report.impact_minutes, 15)     # 全程 [5,20) 都凑不齐相邻两张
        self.assertEqual(report.serviceable_minutes, 0)
        self.assertTrue(all(mb.matched_pids is None for mb in report.minute_basis))
        # 清洁记录确实存在，但净化发生在不可服务区间，订单层面依旧不足
        self.assertTrue(report.cleaning_seen)

    def test_second_clean_page_makes_order_fulfillable(self):
        """维护区多释放一张合格页（P2 提前净化）：凑齐相邻 P2、P3，影响缩短。"""
        _, _, tl_base, _, order_base, _, _ = build_overlap_timeline()
        base = AvailabilityCalculator(tl_base).calculate(order_base)

        _, _, tl_early, _, order_early, _, t2_id = build_overlap_timeline(
            early_sanitize_p2=True)
        self.assertEqual(tl_early.tasks[t2_id].state, MaintenanceState.DONE)
        early = AvailabilityCalculator(tl_early).calculate(order_early)

        self.assertEqual(base.impact_minutes, 15)
        self.assertEqual(early.impact_minutes, 7)       # t=12 起 P2、P3 相邻可交货
        self.assertEqual(early.total_minutes, 15)
        self.assertEqual(early.serviceable_minutes, 8)
        first_good = next(mb for mb in early.minute_basis if mb.serviceable)
        self.assertEqual(first_good.minute, 12)
        self.assertEqual(first_good.matched_pids, [2, 3])

    def test_overlap_counted_as_union_not_summed(self):
        """两个维护任务短暂重叠：同一分钟只算一次影响（并集口径）。"""
        _, _, tl, _, order, t1_id, t2_id = build_overlap_timeline()
        report = AvailabilityCalculator(tl).calculate(order)

        # T1 覆盖 [7,20)、T2 覆盖 [10,12)；任务二在重叠区间被撤销
        self.assertEqual(tl.tasks[t2_id].state, MaintenanceState.CANCELED)
        # 任务口径（页×分钟直接相加）：重叠分钟被多张页分别计入，必然大于订单口径
        page_minutes = 0
        for minute in range(order.start_minute, order.end_minute):
            frame = tl.frame(minute)
            page_minutes += sum(1 for fr in frame.values() if fr.maintenance)
        self.assertGreater(page_minutes, report.impact_minutes)
        # 订单口径：每分钟最多记一次，与逐分钟 serviceable 计数严格一致
        self.assertEqual(report.impact_minutes,
                         sum(1 for mb in report.minute_basis if not mb.serviceable))
        impacted_minutes = {mb.minute for mb in report.minute_basis
                            if not mb.serviceable}
        self.assertEqual(len(impacted_minutes), report.impact_minutes)

    def test_occupancy_vs_dirty_vs_maintenance_distinguished(self):
        """逐分钟依据要分得清：别家占用 / 页不干净 / 维护中 / 隔离。"""
        _, _, tl, _, order, _, _ = build_overlap_timeline()
        report = AvailabilityCalculator(tl).calculate(order)
        codes = {c for mb in report.minute_basis for c in mb.reasons.values()}
        self.assertIn("OCCUPIED_OTHER", codes)          # t=5、6 甲占用
        self.assertIn("UNDER_MAINTENANCE", codes)
        self.assertIn("NOT_CLEAN", codes)

        mb5 = next(mb for mb in report.minute_basis if mb.minute == 5)
        self.assertEqual(mb5.reasons[0], "OCCUPIED_OTHER")
        self.assertEqual(mb5.reasons[1], "OCCUPIED_OTHER")
        self.assertEqual(mb5.reasons[2], "NOT_CLEAN")

    def test_mid_shift_inquiry_freezes_evidence_only_up_to_now(self):
        """班中询价：只按当时已发生分钟出依据，不预支未来，也不改动任何台账。"""
        _, _, tl, _, order, _, _ = build_overlap_timeline()
        desk = CompensationDesk()
        desk.define_tier("prem", "预购容量补时档", TierEntitlement.PREMIUM, (1, 99))
        desk.register_customer("乙", "prem")
        mid = AvailabilityCalculator(tl).calculate(order, up_to_minute=12)

        self.assertEqual(mid.total_minutes, 7)          # [5,12)
        self.assertEqual(mid.impact_minutes, 7)
        self.assertEqual(len(mid.minute_basis), 7)
        before = len(desk.entries)
        # 纯计算不产生台账
        AvailabilityCalculator(tl).calculate(order, up_to_minute=12)
        self.assertEqual(len(desk.entries), before)

    def test_non_contiguous_order_uses_count_not_runs(self):
        """零散单按合格页总数判定，不要求相邻。"""
        _, _, tl, _, _, _, _ = build_overlap_timeline()
        order = OrderSpec("O9", "乙", count=1, contiguous=False,
                          start_minute=5, end_minute=8)
        report = AvailabilityCalculator(tl).calculate(order)
        self.assertEqual(report.serviceable_minutes, 3)  # P3 一直干净可租
        self.assertTrue(all(mb.matched_pids == [3] for mb in report.minute_basis))

    def test_quarantined_page_blocked_until_recovered(self):
        """隔离页单独成类：恢复（重新净化）前不能交货，恢复后留下 recovered 清洁记录。"""
        from bufferpool import ReqState

        pool, m, tl, jia, lid, (p0, p1) = build_four_page_shift()
        yi = pool.new_tenant("乙")
        # 甲在 P0 落一条写，回收净化后再故障注入旧代写，使 P0 被隔离
        req = jia.write_page(p0, {0: b"OLDBYTE!"}, tag="old")
        jia.flush([req])
        m.drain_page(p0)
        jia.return_lease(lid)
        m.recycle([p0])
        late = pool.device.inject_late(req)
        pool.device_complete_next()
        self.assertEqual(late.state, ReqState.LATE_STALE)
        tl._record()
        self.assertEqual(tl.frame(0)[p0].state, PageState.QUARANTINED)

        order = OrderSpec("OQ", "乙", count=2, contiguous=True,
                          start_minute=0, end_minute=4)
        blocked = AvailabilityCalculator(tl).calculate(order, up_to_minute=2)
        self.assertIn("QUARANTINED",
                      {c for mb in blocked.minute_basis for c in mb.reasons.values()})
        self.assertEqual(blocked.serviceable_minutes, 0)

        tl.advance(2)
        tl.recover_page(p0)                            # 恢复 = 重新净化
        tl.sanitize_page(p1)                          # 同批维护净化相邻的 P1
        # 全程报告：t=0、1 隔离不可交货；t=2、3 P0、P1 相邻干净，连续单可履行
        recovered = AvailabilityCalculator(tl).calculate(order)
        self.assertEqual(recovered.serviceable_minutes, 2)
        self.assertEqual(recovered.impact_minutes, 2)
        good = next(mb for mb in recovered.minute_basis if mb.serviceable)
        self.assertEqual(good.matched_pids, [p0, p1])
        kinds = [c.kind for c in tl.cleaning]
        self.assertIn("recovered", kinds)
        self.assertTrue(any(c.pid == p0 for c in tl.cleaning if c.kind == "recovered"))


class TenantRedactionTests(unittest.TestCase):
    def test_tenant_view_never_exposes_other_tenants(self):
        """租户视图：只讲本单影响依据，别家归属/租约一律脱敏。"""
        _, _, tl, _, order, _, _ = build_overlap_timeline()
        report = AvailabilityCalculator(tl).calculate(order)
        redacted = report.redacted_for_tenant()

        raw_codes = {c for mb in report.minute_basis for c in mb.reasons.values()}
        view_codes = {c for mb in redacted.minute_basis for c in mb.reasons.values()}
        self.assertIn("OCCUPIED_OTHER", raw_codes)
        self.assertNotIn("OCCUPIED_OTHER", view_codes)
        self.assertIn("OCCUPIED", view_codes)
        # 逐页归属依据不带入租户视图
        self.assertTrue(all(seg.basis == [] for seg in redacted.segments))
        # 分钟级原因里也没有任何别家租户名字符串
        blob = repr(redacted)
        self.assertNotIn("甲", blob)
        self.assertEqual(redacted.impact_minutes, report.impact_minutes)


class CompensationDeskTests(unittest.TestCase):
    def _desk_with_tiers(self) -> CompensationDesk:
        desk = CompensationDesk()
        desk.define_tier("prem", "预购容量补时档", TierEntitlement.PREMIUM, (1, 99))
        desk.define_tier("std", "标准补时档", TierEntitlement.STANDARD, (1, 99))
        desk.define_tier("base", "无补时权益档", TierEntitlement.NONE, (1, 99))
        return desk

    def test_clear_single_interruption_is_normal_confirmed_grant(self):
        """单一而明确的中断：办成正常补时，直接 confirmed。"""
        desk = self._desk_with_tiers()
        desk.register_customer("乙", "prem")
        _, _, tl, _, order, _, _ = build_overlap_timeline()
        report = AvailabilityCalculator(tl).calculate(order)

        credit = desk.grant_for_interruption("乙", "O1", report, shift=1, final=True)
        self.assertEqual(credit.status, CreditStatus.CONFIRMED)
        self.assertEqual(credit.granted_minutes, 15)
        self.assertEqual(desk.balance("乙"), 15)
        entry = desk.entries[-1]
        self.assertEqual(entry.kind, EntryKind.GRANT_CONFIRMED)
        self.assertIsNone(entry.frozen_report)        # 正常补时无需冻结快照

    def test_no_entitlement_tier_gets_nothing_and_no_deduction(self):
        """相同中断换成未购补时权益档次：不发额度，后续预约不被抵扣。"""
        desk = self._desk_with_tiers()
        desk.register_customer("丙", "base")
        _, _, tl, _, order, _, _ = build_overlap_timeline()
        report = AvailabilityCalculator(tl).calculate(order)

        self.assertIsNone(desk.grant_for_interruption("丙", "O1", report, shift=1))
        self.assertEqual(desk.balance("丙"), 0)
        rsv = desk.register_reservation("R3", "丙", shift=2, billed_minutes=10)
        # 没有任何额度可抵扣
        with self.assertRaises(PermissionError):
            desk.redeem("丙", "C-丙-X", "R3", 5)
        self.assertEqual(rsv.deducted_minutes, 0)
        self.assertEqual(desk.entries, [])            # 未发额度就没有任何台账分录

    def test_redeem_against_another_eligible_reservation_and_query(self):
        """额度可花在另一张符合条件的预约上，客户可查本单兑现记录。"""
        desk = self._desk_with_tiers()
        desk.register_customer("乙", "prem")
        _, _, tl, _, order, _, _ = build_overlap_timeline()
        report = AvailabilityCalculator(tl).calculate(order)
        credit = desk.grant_for_interruption("乙", "O1", report, shift=1)

        rsv = desk.register_reservation("R2", "乙", shift=2, billed_minutes=8)
        entry = desk.redeem("乙", credit.credit_id, "R2", 8)
        self.assertEqual(entry.minutes, -8)
        self.assertEqual(desk.balance("乙"), 7)
        view = desk.order_redemption_view("乙", "R2")
        self.assertEqual(view.billed_minutes, 8)
        self.assertEqual(view.deducted_minutes, 8)
        # 不能超余额抵扣
        with self.assertRaises(PermissionError):
            desk.redeem("乙", credit.credit_id, "R2", 8)

    def test_cross_tenant_access_is_blocked(self):
        """租户之间互不可查、互不可抵。"""
        desk = self._desk_with_tiers()
        desk.register_customer("乙", "prem")
        desk.register_customer("丙", "prem")
        _, _, tl, _, order, _, _ = build_overlap_timeline()
        credit = desk.grant_for_interruption(
            "乙", "O1", AvailabilityCalculator(tl).calculate(order), shift=1)
        rsv_bing = desk.register_reservation("RB", "丙", shift=2, billed_minutes=5)
        with self.assertRaises(PermissionError):
            desk.redeem("丙", credit.credit_id, "RB", 1)
        with self.assertRaises(PermissionError):
            desk.credit_view("丙", credit.credit_id)
        with self.assertRaises(PermissionError):
            desk.order_redemption_view("乙", "RB")   # RB 属于丙，乙查不到

    def test_provisional_grant_freezes_evidence_and_settles_topup(self):
        """早出抵扣后维护更正显示影响更长：已用不追回，只补登差额。"""
        desk = self._desk_with_tiers()
        desk.register_customer("乙", "prem")
        _, _, tl, _, order, _, _ = build_overlap_timeline()
        calc = AvailabilityCalculator(tl)
        mid = calc.calculate(order, up_to_minute=12)

        credit = desk.grant_for_interruption("乙", "O1", mid, shift=1, final=False)
        self.assertEqual(credit.status, CreditStatus.PROVISIONAL)
        self.assertEqual(credit.granted_minutes, 7)
        grant = desk.entries[-1]
        self.assertIs(grant.frozen_report, mid)       # 当时不足依据被冻结

        desk.register_reservation("R2", "乙", shift=2, billed_minutes=5)
        desk.redeem("乙", credit.credit_id, "R2", 5)  # 早出额度先被用掉 5 分钟
        self.assertEqual(desk.balance("乙"), 2)

        final = calc.calculate(order)                  # 维护结束重放：影响 15 分钟
        settled, entries = desk.settle("乙", "O1", final, credit)
        self.assertEqual(settled.status, CreditStatus.SETTLED)
        self.assertEqual(settled.granted_minutes, 15)
        self.assertEqual(entries[0].kind, EntryKind.SETTLE_TOPUP)
        self.assertEqual(entries[0].minutes, 8)
        self.assertEqual(desk.balance("乙"), 10)      # 15 - 5，已用 5 分钟未被追回
        # 原始入账与抵扣分录原样保留，可复核
        kinds = [e.kind for e in desk.entries]
        self.assertEqual(kinds.count(EntryKind.REDEMPTION), 1)

    def test_settle_trim_only_touches_unused_balance(self):
        """实际影响更短：只冲未用余额，已兑现的抵扣不追回、不出现负余额。"""
        desk = self._desk_with_tiers()
        desk.register_customer("乙", "prem")
        _, _, tl, _, order, _, _ = build_overlap_timeline()
        calc = AvailabilityCalculator(tl)
        mid = calc.calculate(order, up_to_minute=12)   # 早出 7 分钟
        credit = desk.grant_for_interruption("乙", "O1", mid, shift=1, final=False)
        desk.register_reservation("R2", "乙", shift=2, billed_minutes=3)
        desk.redeem("乙", credit.credit_id, "R2", 3)   # 只用掉 3，未用余额 4

        # 维护更正显示真实影响只有 4 分钟（手工构造同窗口的最终报告）
        tiny = AvailabilityReport(
            order=order, total_minutes=15, serviceable_minutes=11, impact_minutes=4,
            segments=[], minute_basis=[], cleaning_seen=[])
        settled, entries = desk.settle("乙", "O1", tiny, credit)
        self.assertEqual(entries[0].kind, EntryKind.SETTLE_TRIM)
        self.assertEqual(entries[0].minutes, -3)       # 7-4=3，且不超过未用余额 4
        self.assertEqual(settled.granted_minutes, 4)
        self.assertEqual(desk.balance("乙"), 1)        # 4 - 已用 3
        rsv = desk.order_redemption_view("乙", "R2")
        self.assertEqual(rsv.deducted_minutes, 3)      # 已兑现抵扣保持不变

    def test_settle_confirm_when_early_evidence_matches_final(self):
        """早出依据恰好等于最终工况：坐实额度，不补不冲。"""
        desk = self._desk_with_tiers()
        desk.register_customer("乙", "prem")
        _, _, tl, _, order, _, _ = build_overlap_timeline(early_sanitize_p2=True)
        calc = AvailabilityCalculator(tl)
        mid = calc.calculate(order, up_to_minute=12)   # 早出 7
        credit = desk.grant_for_interruption("乙", "O1", mid, shift=1, final=False)
        final = calc.calculate(order)                  # 提前净化后最终影响也是 7
        self.assertEqual(final.impact_minutes, 7)
        settled, entries = desk.settle("乙", "O1", final, credit)
        self.assertEqual(entries[0].kind, EntryKind.SETTLE_CONFIRM)
        self.assertEqual(entries[0].minutes, 0)
        self.assertEqual(settled.granted_minutes, 7)
        self.assertEqual(desk.balance("乙"), 7)

    def test_settle_trim_with_remaining_balance(self):
        """额度未用完时遇到更短最终工况：冲减未用余额，已用部分不动。"""
        desk = self._desk_with_tiers()
        desk.register_customer("乙", "prem")
        _, _, tl, _, order, _, _ = build_overlap_timeline()
        calc = AvailabilityCalculator(tl)
        mid = calc.calculate(order, up_to_minute=12)   # 早出 7
        credit = desk.grant_for_interruption("乙", "O1", mid, shift=1, final=False)
        desk.register_reservation("R2", "乙", shift=2, billed_minutes=3)
        desk.redeem("乙", credit.credit_id, "R2", 3)   # 只用掉 3，余 4

        # 手工构造影响仅 4 分钟的最终报告（同窗口、全可服务占多数）
        tiny = AvailabilityReport(
            order=order, total_minutes=15, serviceable_minutes=11, impact_minutes=4,
            segments=[], minute_basis=[], cleaning_seen=[])
        settled, entries = desk.settle("乙", "O1", tiny, credit)
        self.assertEqual(entries[0].kind, EntryKind.SETTLE_TRIM)
        self.assertEqual(entries[0].minutes, -3)       # 7-4=3，且不超过未用余额 4
        self.assertEqual(settled.granted_minutes, 4)
        self.assertEqual(desk.balance("乙"), 1)        # 4 - 已用 3
        rsv = desk.order_redemption_view("乙", "R2")
        self.assertEqual(rsv.deducted_minutes, 3)      # 已兑现抵扣保持不变

    def test_longer_outage_after_redemption_tops_up_without_clawback(self):
        """维护拉长到超过早出额度：已用抵扣不追回，按最终影响补登。"""
        desk = self._desk_with_tiers()
        desk.register_customer("乙", "prem")
        _, _, tl, _, order, _, _ = build_overlap_timeline(long_outage=True)
        calc = AvailabilityCalculator(tl)
        mid = calc.calculate(order, up_to_minute=12)   # 早出 7
        credit = desk.grant_for_interruption("乙", "O1", mid, shift=1, final=False)
        desk.register_reservation("R2", "乙", shift=2, billed_minutes=5)
        desk.redeem("乙", credit.credit_id, "R2", 5)

        final = calc.calculate(order)                  # 窗口扩到 [5,30)，影响 20
        self.assertEqual(final.impact_minutes, 20)
        settled, entries = desk.settle("乙", "O1", final, credit)
        self.assertEqual(entries[0].kind, EntryKind.SETTLE_TOPUP)
        self.assertEqual(entries[0].minutes, 13)
        self.assertEqual(settled.granted_minutes, 20)
        self.assertEqual(desk.balance("乙"), 15)       # 20 - 已用 5

    def test_customer_ledger_is_scoped_and_redacted(self):
        """客户对账只见本户分录，冻结依据自动脱敏。"""
        desk = self._desk_with_tiers()
        desk.register_customer("乙", "prem")
        desk.register_customer("丙", "prem")
        _, _, tl, _, order, _, _ = build_overlap_timeline()
        report = AvailabilityCalculator(tl).calculate(order)
        c_b = desk.grant_for_interruption("乙", "O1", report, shift=1, final=False)
        desk.grant_for_interruption("丙", "O1", report, shift=1, final=False)

        bing_ledger = desk.ledger_of("乙")
        self.assertTrue(all(e.customer == "乙" for e in bing_ledger))
        self.assertEqual(len(desk.ledger_of("丙")), 1)
        with_freeze = next(e for e in bing_ledger if e.frozen_report is not None)
        blob = repr(with_freeze.frozen_report)
        self.assertNotIn("甲", blob)
        self.assertNotIn("OCCUPIED_OTHER", blob)


class EndToEndShiftTests(unittest.TestCase):
    def test_two_orders_one_mid_shift_one_after_shift_both_work(self):
        """班中先询价的单与结束后对账的单，两条路径都办得通且数字自洽。"""
        pool, m, tl, yi, order, t1, t2 = build_overlap_timeline()
        calc = AvailabilityCalculator(tl)
        desk = CompensationDesk()
        desk.define_tier("prem", "预购容量补时档", TierEntitlement.PREMIUM, (1, 99))
        desk.define_tier("base", "无补时权益档", TierEntitlement.NONE, (1, 99))
        desk.register_customer("乙", "prem")

        # 第一张单：班中询价 → 早出 provisional → 先抵扣
        mid = calc.calculate(order, up_to_minute=12)
        self.assertEqual(mid.impact_minutes, 7)
        credit = desk.grant_for_interruption("乙", "O1", mid, shift=1, final=False)
        rsv2 = desk.register_reservation("R2", "乙", shift=2, billed_minutes=5)
        desk.redeem("乙", credit.credit_id, "R2", 5)

        # 第二张单：维护结束后按完整重放工况对账结算
        final = calc.calculate(order)
        self.assertEqual(final.impact_minutes, 15)
        settled, entries = desk.settle("乙", "O1", final, credit)
        self.assertEqual(settled.status, CreditStatus.SETTLED)
        self.assertEqual(desk.balance("乙"), 10)

        # 台账完整可复核：入账 → 抵扣 → 结算补登，顺序留痕
        kinds = [e.kind for e in desk.entries]
        self.assertEqual(kinds, [
            EntryKind.GRANT_PROVISIONAL,
            EntryKind.REDEMPTION,
            EntryKind.SETTLE_TOPUP,
        ])
        # 两单各自的兑现/登记记录都查得到
        self.assertEqual(desk.order_redemption_view("乙", "R2").deducted_minutes, 5)
        self.assertEqual(desk.credit_view("乙", credit.credit_id).granted_minutes, 15)

    def test_extra_clean_page_changes_impact_but_grant_stays_consistent(self):
        """同一流程换成“多释一张合格页”的工况：补时分钟随影响缩短而改变。"""
        desk = CompensationDesk()
        desk.define_tier("prem", "预购容量补时档", TierEntitlement.PREMIUM, (1, 99))
        desk.register_customer("乙", "prem")

        _, _, tl, _, order, _, _ = build_overlap_timeline(early_sanitize_p2=True)
        report = AvailabilityCalculator(tl).calculate(order)
        credit = desk.grant_for_interruption("乙", "O1", report, shift=1, final=True)
        self.assertEqual(report.impact_minutes, 7)
        self.assertEqual(credit.granted_minutes, 7)
        self.assertEqual(desk.balance("乙"), 7)


if __name__ == "__main__":
    unittest.main(verbosity=2)
