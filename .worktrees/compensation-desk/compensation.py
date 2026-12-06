# -*- coding: utf-8 -*-
"""
服务时段补时台（模拟缓冲池的容量补偿域，纯标准库，无外部依赖）。

本模块不改动 bufferpool.py 的既有规则，只在它的真实页状态之上做两件事：

1. 可用时段计算（AvailabilityCalculator）
   数据全部来自缓冲池的实际状态与事件：
     - 页状态/归属（PageState、Page.owner）——实际页状态与占用；
     - ShiftTimeline 记录的维护任务、净化（SANITIZED）与隔离恢复——清洁记录。
   按预约容量（count）与是否成组（contiguous）逐分钟判定这张单能否被服务，
   复刻受理者的 run 分配规则，而不是只数“有几张干净页”。

2. 补时台账（CompensationDesk）
   自管客户购买的服务档、可抵扣时段（额度）与已兑现余额：
     - 单一而明确的中断 → 正常补时（confirmed）；
     - 重叠/仍在发展的中断 → 先按“当时能确认的不足依据”发 provisional 额度，
       并冻结逐分钟依据快照；维护结束后用最终工况结算，差额补登（绝不抹账）；
     - 额度可花在另一张符合条件的预约上，客户只能查本单/本人的兑现记录。

重叠口径（关键决策）
====================
两个维护任务短暂重叠时，同一分钟里本单不能被服务只算一次影响：
影响分钟 = 各任务限制区间对“订单窗口”的**并集**，而不是各任务时长相加。
判定始终落在订单级（这张单能不能成组交货），不落在单页/单任务级。

租户可见性（隐私口径）
======================
值班员视图保留完整依据（含占用页归属）；租户视图只讲本单的服务影响依据，
别家租户名、别家租约等使用记录一律脱敏，绝不随补时依据外发。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

from bufferpool import BufferPool, Maintainer, PageState


# --------------------------------------------------------------------------
# 维护任务与班次时间线：把“实际页状态、占用、清洁记录”按分钟沉淀为可重放历史
# --------------------------------------------------------------------------
class MaintenanceState(Enum):
    OPEN = "open"          # 维护中：任务覆盖的页不可用于交货
    CANCELED = "canceled"  # 撤销：未净化，页按其既有状态继续参与判定
    DONE = "done"          # 完成：以净化收尾，页进入 CLEAN


@dataclass
class MaintenanceTask:
    tid: str
    pids: list[int]
    opened_at: int
    state: MaintenanceState = MaintenanceState.OPEN
    closed_at: Optional[int] = None
    sanitized_pids: list[int] = field(default_factory=list)
    note: str = ""

    def covers(self, minute: int) -> bool:
        if minute < self.opened_at:
            return False
        if self.closed_at is None:
            return True
        return minute < self.closed_at

    def restricts(self, pid: int, minute: int) -> bool:
        """该任务在这一分钟是否让这张页不能交货（进行中才限制；已撤销不限制）。"""
        return pid in self.pids and self.state == MaintenanceState.OPEN and self.covers(minute)


@dataclass
class PageFrame:
    """某一分钟开始时一张页的实际状态快照。"""
    state: PageState
    owner: Optional[str]
    gen: int
    maintenance: list[str] = field(default_factory=list)  # 进行中、覆盖本页的任务号


@dataclass
class CleaningRecord:
    minute: int
    pid: int
    gen: int
    kind: str               # sanitized / recovered
    tid: Optional[str] = None


class ShiftTimeline:
    """分钟级时间线：每个动作后固化一帧，并单独留清洁（净化/恢复）记录。"""

    def __init__(self, pool: BufferPool, maintainer: Maintainer,
                 shift_length: int):
        self.pool = pool
        self.maintainer = maintainer
        self.shift_length = shift_length
        self.now = 0
        self.tasks: dict[str, MaintenanceTask] = {}
        self.frames: dict[int, dict[int, PageFrame]] = {}
        self.cleaning: list[CleaningRecord] = []
        self._tid_seq = 0
        self._record()

    # ---- 内部记账 --------------------------------------------------------
    def _record(self) -> None:
        frame: dict[int, PageFrame] = {}
        for pid, page in self.pool.pages.items():
            frame[pid] = PageFrame(
                state=page.state,
                owner=page.owner,
                gen=page.gen,
                maintenance=[t.tid for t in self.tasks.values()
                             if t.restricts(pid, self.now)],
            )
        self.frames[self.now] = frame

    def frame(self, minute: int) -> dict[int, PageFrame]:
        """取该分钟开始时的状态：返回不晚于该分钟的最近一帧（点查）。"""
        known = sorted(self.frames)
        latest = known[0]
        for t in known:
            if t <= minute:
                latest = t
            else:
                break
        return self.frames[latest]

    def advance(self, minutes: int = 1) -> None:
        for _ in range(minutes):
            self.now += 1

    # ---- 维护任务 --------------------------------------------------------
    def open_maintenance(self, pids: list[int], note: str = "") -> str:
        self._tid_seq += 1
        tid = f"T{self._tid_seq}"
        self.tasks[tid] = MaintenanceTask(tid, list(pids), self.now, note=note)
        self._record()
        return tid

    def _close(self, tid: str, state: MaintenanceState) -> MaintenanceTask:
        task = self.tasks[tid]
        task.state = state
        task.closed_at = self.now
        self._record()
        return task

    def cancel_maintenance(self, tid: str) -> MaintenanceTask:
        """撤销维护：不产生净化，页限制即刻解除（净化因此可能提前让位给别的任务）。"""
        return self._close(tid, MaintenanceState.CANCELED)

    def complete_maintenance(self, tid: str, pids: Optional[list[int]] = None) -> MaintenanceTask:
        """以净化收尾：对仍未干净的页逐张 sanitize，并留清洁记录。"""
        task = self.tasks[tid]
        targets = list(task.pids if pids is None else pids)
        for pid in targets:
            page = self.pool.pages[pid]
            if page.state in (PageState.LEASED, PageState.SEALED):
                raise RuntimeError(f"页 {pid} 仍在租/封存，维护任务 {tid} 不能净化")
            if page.state == PageState.QUARANTINED:
                self.maintainer.recover(pid)
                kind = "recovered"
            else:
                self.maintainer.recycle([pid])
                kind = "sanitized"
            self.cleaning.append(CleaningRecord(self.now, pid, page.gen, kind, tid))
            task.sanitized_pids.append(pid)
        return self._close(tid, MaintenanceState.DONE)

    # ---- 业务动作的薄封装：状态以缓冲池真实账本为准 -----------------------
    def handback(self, tenant, lid: int) -> None:
        tenant.return_lease(lid)
        self._record()

    def borrow(self, tenant, count: int, contiguous: bool = False, shift: Optional[int] = None):
        reply = tenant.borrow(count, contiguous, shift)
        self._record()
        return reply

    def sanitize_page(self, pid: int, tid: Optional[str] = None) -> None:
        self.maintainer.recycle([pid])
        self.cleaning.append(CleaningRecord(self.now, pid, self.pool.pages[pid].gen,
                                            "sanitized", tid))
        self._record()

    def recover_page(self, pid: int, tid: Optional[str] = None) -> None:
        self.maintainer.recover(pid)
        self.cleaning.append(CleaningRecord(self.now, pid, self.pool.pages[pid].gen,
                                            "recovered", tid))
        self._record()


# --------------------------------------------------------------------------
# 可用时段计算：逐分钟回答“这张单此刻确能被服务吗”，并冻结依据
# --------------------------------------------------------------------------
@dataclass
class OrderSpec:
    order_id: str
    tenant: str
    count: int
    contiguous: bool
    start_minute: int
    end_minute: int                 # 左闭右开 [start, end)

    def in_window(self, minute: int) -> bool:
        return self.start_minute <= minute < self.end_minute


@dataclass
class MinuteBasis:
    minute: int
    serviceable: bool
    eligible_pids: list[int]
    reasons: dict[int, str]         # 每张不合格页的原因码（值班员口径）
    matched_pids: Optional[list[int]] = None


@dataclass
class ImpactSegment:
    start_minute: int
    end_minute: int
    minutes: int
    reason_summary: str
    basis: list[MinuteBasis] = field(default_factory=list)


@dataclass
class AvailabilityReport:
    order: OrderSpec
    total_minutes: int
    serviceable_minutes: int
    impact_minutes: int
    segments: list[ImpactSegment] = field(default_factory=list)
    minute_basis: list[MinuteBasis] = field(default_factory=list)
    cleaning_seen: list[CleaningRecord] = field(default_factory=list)

    def redacted_for_tenant(self) -> "AvailabilityReport":
        """生成租户视图：剥除别家使用记录，只留本单的服务影响依据。"""
        def redact_reason(pid: int, code: str) -> str:
            if code == "OCCUPIED_OTHER":
                return "OCCUPIED"          # 只告知“有占用”，不说是谁家
            return code

        red_minutes = []
        for mb in self.minute_basis:
            red_minutes.append(MinuteBasis(
                minute=mb.minute,
                serviceable=mb.serviceable,
                eligible_pids=list(mb.eligible_pids),
                reasons={pid: redact_reason(pid, c) for pid, c in mb.reasons.items()},
                matched_pids=None if mb.matched_pids is None else list(mb.matched_pids),
            ))
        red_segments = []
        for seg in self.segments:
            red_segments.append(ImpactSegment(
                start_minute=seg.start_minute,
                end_minute=seg.end_minute,
                minutes=seg.minutes,
                reason_summary=seg.reason_summary.replace("OCCUPIED_OTHER", "OCCUPIED"),
                basis=[],                  # 逐页归属不进租户视图
            ))
        return AvailabilityReport(
            order=self.order,
            total_minutes=self.total_minutes,
            serviceable_minutes=self.serviceable_minutes,
            impact_minutes=self.impact_minutes,
            segments=red_segments,
            minute_basis=red_minutes,
            cleaning_seen=list(self.cleaning_seen),
        )


class AvailabilityCalculator:
    """只读时间线与池状态，不产生任何副作用。"""

    # 原因码：值班员口径可见归属差异；租户视图再做脱敏
    UNDER_MAINTENANCE = "UNDER_MAINTENANCE"
    NOT_CLEAN = "NOT_CLEAN"
    OCCUPIED_OTHER = "OCCUPIED_OTHER"
    QUARANTINED = "QUARANTINED"

    def __init__(self, timeline: ShiftTimeline):
        self.timeline = timeline

    def _classify(self, frame: dict[int, PageFrame], order: OrderSpec,
                  minute: int) -> tuple[list[int], dict[int, str]]:
        eligible: list[int] = []
        reasons: dict[int, str] = {}
        for pid, fr in frame.items():
            if fr.maintenance:
                reasons[pid] = self.UNDER_MAINTENANCE
            elif fr.state == PageState.QUARANTINED:
                reasons[pid] = self.QUARANTINED
            elif fr.owner is not None and fr.owner != order.tenant:
                reasons[pid] = self.OCCUPIED_OTHER      # 先判占用：LEASED 页天然非 CLEAN
            elif fr.state != PageState.CLEAN:
                reasons[pid] = self.NOT_CLEAN
            else:
                eligible.append(pid)
        return eligible, reasons

    @staticmethod
    def _match(eligible: list[int], order: OrderSpec) -> Optional[list[int]]:
        """复刻 BufferPool._alloc：成组按相邻 run，零散按干净页总数。"""
        clean = sorted(eligible)
        if order.contiguous:
            run: list[int] = []
            for pid in clean:
                if run and pid == run[-1] + 1:
                    run.append(pid)
                else:
                    run = [pid]
                if len(run) >= order.count:
                    return list(run[:order.count])
            return None
        return clean[:order.count] if len(clean) >= order.count else None

    def calculate(self, order: OrderSpec,
                  up_to_minute: Optional[int] = None) -> AvailabilityReport:
        """逐分钟重放订单窗口；up_to_minute 给出“当班中途询价”的截断口径。"""
        end = order.end_minute if up_to_minute is None else min(up_to_minute, order.end_minute)
        minute_basis: list[MinuteBasis] = []
        serviceable = 0
        for minute in range(order.start_minute, end):
            frame = self.timeline.frame(minute)
            eligible, reasons = self._classify(frame, order, minute)
            matched = self._match(eligible, order)
            ok = matched is not None
            if ok:
                serviceable += 1
            minute_basis.append(MinuteBasis(
                minute=minute, serviceable=ok, eligible_pids=eligible,
                reasons=reasons, matched_pids=matched,
            ))

        segments = self._build_segments(minute_basis)
        total = end - order.start_minute
        cleaning_seen = [c for c in self.timeline.cleaning
                         if order.start_minute <= c.minute < end]
        return AvailabilityReport(
            order=order,
            total_minutes=total,
            serviceable_minutes=serviceable,
            impact_minutes=total - serviceable,
            segments=segments,
            minute_basis=minute_basis,
            cleaning_seen=cleaning_seen,
        )

    def _build_segments(self, basis: list[MinuteBasis]) -> list[ImpactSegment]:
        """把连续不可服务分钟聚成段，段理由取该段出现过的原因码并集。"""
        segments: list[ImpactSegment] = []
        cur: list[MinuteBasis] = []

        def flush() -> None:
            if not cur:
                return
            codes = sorted({code for mb in cur for code in mb.reasons.values()})
            segments.append(ImpactSegment(
                start_minute=cur[0].minute,
                end_minute=cur[-1].minute + 1,
                minutes=len(cur),
                reason_summary="+".join(codes),
                basis=list(cur),
            ))

        for mb in basis:
            if mb.serviceable:
                flush()
                cur = []
            else:
                cur.append(mb)
        flush()
        return segments


# --------------------------------------------------------------------------
# 补时台账：服务档、可抵扣时段、已兑现余额
# --------------------------------------------------------------------------
class TierEntitlement(Enum):
    NONE = "none"          # 未购补时权益：同一段中断也不发额度
    STANDARD = "standard"  # 标准补时档
    PREMIUM = "premium"    # 预购容量补时档


class CreditStatus(Enum):
    PROVISIONAL = "provisional"   # 早出：依据冻结，待维护结束结算
    CONFIRMED = "confirmed"       # 已确认可抵扣
    SETTLED = "settled"           # 已完成最终结算


class EntryKind(Enum):
    GRANT_PROVISIONAL = "grant_provisional"
    GRANT_CONFIRMED = "grant_confirmed"
    REDEMPTION = "redemption"
    SETTLE_TOPUP = "settle_topup"        # 实际影响更长：补登
    SETTLE_TRIM = "settle_trim"          # 实际影响更短：只冲未用余额
    SETTLE_CONFIRM = "settle_confirm"    # 早出额度恰好成立：转 settled


@dataclass
class ServiceTier:
    tier_id: str
    name: str
    entitlement: TierEntitlement
    covered_shifts: tuple[int, int]      # 适用班次区间 [lo, hi]


@dataclass
class Credit:
    credit_id: str
    customer: str
    source_order_id: str
    status: CreditStatus
    granted_minutes: int
    tier_id: str


@dataclass
class LedgerEntry:
    entry_id: int
    kind: EntryKind
    customer: str
    minutes: int                         # 正数入账、负数冲减
    credit_id: Optional[str] = None
    order_id: Optional[str] = None
    reservation_id: Optional[str] = None
    parent_entry_id: Optional[int] = None
    note: str = ""
    frozen_report: Optional[AvailabilityReport] = None  # 逐分钟依据快照（仅入账时冻结）


@dataclass
class ServiceReservation:
    reservation_id: str
    customer: str
    shift: int
    billed_minutes: int                  # 实际登记时长（交接自可用时段计算）
    deducted_minutes: int = 0
    deduction_entries: list[int] = field(default_factory=list)


class CompensationDesk:
    def __init__(self):
        self.tiers: dict[str, ServiceTier] = {}
        self.customer_tiers: dict[str, str] = {}
        self.credits: dict[str, Credit] = {}
        self.entries: list[LedgerEntry] = []
        self.reservations: dict[str, ServiceReservation] = {}
        self._credit_seq = 0
        self._entry_seq = 0

    # ---- 服务档与客户 ----------------------------------------------------
    def define_tier(self, tier_id: str, name: str,
                    entitlement: TierEntitlement,
                    covered_shifts: tuple[int, int]) -> ServiceTier:
        tier = ServiceTier(tier_id, name, entitlement, covered_shifts)
        self.tiers[tier_id] = tier
        return tier

    def register_customer(self, customer: str, tier_id: Optional[str]) -> None:
        if tier_id is not None and tier_id not in self.tiers:
            raise KeyError(f"未知服务档 {tier_id}")
        self.customer_tiers[customer] = tier_id  # None 表示未购补时权益

    def _tier_of(self, customer: str) -> Optional[ServiceTier]:
        tier_id = self.customer_tiers.get(customer)
        return None if tier_id is None else self.tiers[tier_id]

    def is_entitled(self, customer: str, shift: int) -> bool:
        tier = self._tier_of(customer)
        if tier is None or tier.entitlement == TierEntitlement.NONE:
            return False
        lo, hi = tier.covered_shifts
        return lo <= shift <= hi

    # ---- 台账记账 --------------------------------------------------------
    def _post(self, kind: EntryKind, customer: str, minutes: int,
              credit_id: Optional[str] = None, order_id: Optional[str] = None,
              reservation_id: Optional[str] = None, parent_entry_id: Optional[int] = None,
              note: str = "", frozen_report: Optional[AvailabilityReport] = None) -> LedgerEntry:
        self._entry_seq += 1
        entry = LedgerEntry(
            entry_id=self._entry_seq, kind=kind, customer=customer, minutes=minutes,
            credit_id=credit_id, order_id=order_id, reservation_id=reservation_id,
            parent_entry_id=parent_entry_id, note=note, frozen_report=frozen_report,
        )
        self.entries.append(entry)
        return entry

    def _new_credit_id(self, customer: str) -> str:
        self._credit_seq += 1
        return f"C-{customer}-{self._credit_seq}"

    # ---- 补时发放 --------------------------------------------------------
    def grant_for_interruption(self, customer: str, source_order_id: str,
                               report: AvailabilityReport, shift: int,
                               final: bool = True) -> Optional[Credit]:
        """凭可用时段报告交接实际影响分钟，发放可抵扣时段。

        final=True ：单一而明确的中断，直接办 confirmed 正常补时；
        final=False：中断仍在发展（维护重叠），先出 provisional 并冻结依据快照。
        未购补时权益的档次：同一中断也不发额度。
        """
        if not self.is_entitled(customer, shift):
            return None
        minutes = report.impact_minutes
        if minutes <= 0:
            return None
        cid = self._new_credit_id(customer)
        status = CreditStatus.CONFIRMED if final else CreditStatus.PROVISIONAL
        self.credits[cid] = Credit(cid, customer, source_order_id, status,
                                   minutes, self.customer_tiers[customer])
        self._post(EntryKind.GRANT_CONFIRMED if final else EntryKind.GRANT_PROVISIONAL,
                   customer, minutes, credit_id=cid, order_id=source_order_id,
                   note=("正常补时" if final else "早出补时：冻结当时不足依据，待结算"),
                   frozen_report=None if final else report)
        return self.credits[cid]

    # ---- 余额查询（只兑现本人额度）----------------------------------------
    def _redeemable(self, customer: str) -> list[Credit]:
        return [c for c in self.credits.values()
                if c.customer == customer and c.status in
                (CreditStatus.CONFIRMED, CreditStatus.PROVISIONAL, CreditStatus.SETTLED)]

    def balance(self, customer: str) -> int:
        granted = sum(c.granted_minutes for c in self._redeemable(customer))
        redeemed = sum(e.minutes for e in self.entries
                       if e.customer == customer and e.kind == EntryKind.REDEMPTION)
        return granted + redeemed          # 兑现记录为负数

    def credit_view(self, customer: str, credit_id: str) -> Credit:
        credit = self.credits[credit_id]
        if credit.customer != customer:
            raise PermissionError("只能查询本户额度")
        return credit

    def ledger_of(self, customer: str) -> list[LedgerEntry]:
        """客户对账：只回本户台账，且逐分钟依据给脱敏租户视图。"""
        out = []
        for e in self.entries:
            if e.customer != customer:
                continue
            view = LedgerEntry(
                entry_id=e.entry_id, kind=e.kind, customer=e.customer, minutes=e.minutes,
                credit_id=e.credit_id, order_id=e.order_id, reservation_id=e.reservation_id,
                parent_entry_id=e.parent_entry_id, note=e.note,
                frozen_report=None if e.frozen_report is None
                else e.frozen_report.redacted_for_tenant(),
            )
            out.append(view)
        return out

    # ---- 额度抵扣到另一张符合条件的预约 -----------------------------------
    def register_reservation(self, reservation_id: str, customer: str,
                             shift: int, billed_minutes: int) -> ServiceReservation:
        """登记后续预约：实际登记时长由可用时段计算交接而来。"""
        rsv = ServiceReservation(reservation_id, customer, shift, billed_minutes)
        self.reservations[reservation_id] = rsv
        return rsv

    def _reservation_eligible(self, customer: str, shift: int) -> bool:
        tier = self._tier_of(customer)
        if tier is None or tier.entitlement == TierEntitlement.NONE:
            return False
        lo, hi = tier.covered_shifts
        return lo <= shift <= hi

    def redeem(self, customer: str, credit_id: str, reservation_id: str,
               minutes: int) -> LedgerEntry:
        credit = self.credits.get(credit_id)
        if credit is None or credit.customer != customer:
            raise PermissionError("只能抵扣本户额度")
        rsv = self.reservations.get(reservation_id)
        if rsv is None or rsv.customer != customer:
            raise PermissionError("预约不存在或不属于本户")
        if not self._reservation_eligible(customer, rsv.shift):
            raise PermissionError("该档次不含补时权益，预约不可被抵扣")
        if minutes <= 0:
            raise ValueError("抵扣分钟数必须为正")
        available = self.balance(customer)
        if minutes > available:
            raise PermissionError(f"可兑现余额不足：余额 {available} 分钟，申请 {minutes} 分钟")
        entry = self._post(EntryKind.REDEMPTION, customer, -minutes,
                           credit_id=credit_id, reservation_id=reservation_id,
                           note="额度抵扣后续预约实际登记时长")
        rsv.deducted_minutes += minutes
        rsv.deduction_entries.append(entry.entry_id)
        return entry

    # ---- 维护结束后的最终结算（可复核）------------------------------------
    def settle(self, customer: str, source_order_id: str,
               final_report: AvailabilityReport,
               provisional: Credit) -> tuple[Credit, list[LedgerEntry]]:
        """用维护结束后重放的最终工况，对早出额度做差额结算。

        早出的抵扣若已被用掉：不追回、不抹账。实际影响更长只补登差额；
        实际影响更短只冲“尚未兑现”的余额，冲减不会使余额为负。
        """
        entries: list[LedgerEntry] = []
        actual = final_report.impact_minutes
        if provisional.status == CreditStatus.SETTLED:
            raise RuntimeError("该额度已结算，不能重复结算")

        if actual == provisional.granted_minutes:
            provisional.status = CreditStatus.SETTLED
            entries.append(self._post(EntryKind.SETTLE_CONFIRM, customer, 0,
                                      credit_id=provisional.credit_id,
                                      order_id=source_order_id,
                                      note="早出依据与最终工况一致，额度坐实"))
        elif actual > provisional.granted_minutes:
            delta = actual - provisional.granted_minutes
            provisional.granted_minutes = actual
            provisional.status = CreditStatus.SETTLED
            entries.append(self._post(EntryKind.SETTLE_TOPUP, customer, delta,
                                      credit_id=provisional.credit_id,
                                      order_id=source_order_id,
                                      parent_entry_id=self._grant_entry(provisional.credit_id),
                                      note=f"实际影响多 {delta} 分钟，补登不追溯已用额度",
                                      frozen_report=final_report))
        else:
            delta = provisional.granted_minutes - actual
            used = -sum(e.minutes for e in self.entries
                        if e.customer == customer and e.kind == EntryKind.REDEMPTION
                        and e.credit_id == provisional.credit_id)
            trim = min(delta, provisional.granted_minutes - used)  # 只冲未用余额
            provisional.granted_minutes -= trim
            provisional.status = CreditStatus.SETTLED
            entries.append(self._post(EntryKind.SETTLE_TRIM, customer, -trim,
                                      credit_id=provisional.credit_id,
                                      order_id=source_order_id,
                                      parent_entry_id=self._grant_entry(provisional.credit_id),
                                      note=(f"实际影响少 {delta} 分钟，仅冲未用余额 {trim} 分钟，"
                                            "已兑现抵扣不追回"),
                                      frozen_report=final_report))
        return provisional, entries

    def _grant_entry(self, credit_id: str) -> Optional[int]:
        for e in self.entries:
            if e.credit_id == credit_id and e.kind in (
                    EntryKind.GRANT_PROVISIONAL, EntryKind.GRANT_CONFIRMED):
                return e.entry_id
        return None

    # ---- 本单兑现记录（租户自查）------------------------------------------
    def order_redemption_view(self, customer: str,
                              reservation_id: str) -> ServiceReservation:
        rsv = self.reservations[reservation_id]
        if rsv.customer != customer:
            raise PermissionError("只能查询本单记录")
        return rsv


# --------------------------------------------------------------------------
# 班次夹具：四张页、一张连续两页的单、两个短暂重叠的维护任务
# --------------------------------------------------------------------------
def build_four_page_shift(nr_pages: int = 4):
    """四张页的本班布局：

       P0、P1 ... 甲租下的相邻两页（占用中，按约定分钟先后交还）
       P2 ....... 内容不明的脏页，等待净化
       P3 ....... 已净化干净页
    """
    from bufferpool import SimDevice

    pool = BufferPool(SimDevice(nr_pages))
    for pid in range(nr_pages):
        pool.mark_clean_for_setup(pid)
    pool.events.clear()
    maintainer = Maintainer(pool)
    jia = pool.new_tenant("甲")
    reply = jia.borrow(2, contiguous=True)
    p0, p1 = reply.pids                 # 干净页从 0 号起分配，即 P0、P1
    pool.pages[2].state = PageState.UNKNOWN
    # P3 保持 CLEAN
    timeline = ShiftTimeline(pool, maintainer, shift_length=20)
    return pool, maintainer, timeline, jia, reply.lease_id, (p0, p1)


# --------------------------------------------------------------------------
# 中文演示：早出补时 → 抵扣 → 最终结算，并对照“多释一张页/换无权益档次”
# --------------------------------------------------------------------------
def demo() -> None:
    def build_timeline(early_sanitize_p2: bool = False, long_outage: bool = False):
        pool, m, tl, jia, lid, (p0, p1) = build_four_page_shift()
        yi = pool.new_tenant("乙")
        order = OrderSpec("O1", "乙", count=2, contiguous=True,
                          start_minute=5, end_minute=20)

        # 窗口前两分钟（t=5、6）：P0、P1 仍被甲占用，本单只能看到“有占用”
        tl.advance(7)                                  # t=7
        # 维护任务一：回收甲的相邻两页（占用页，先交还再净化）
        t1 = tl.open_maintenance([p0, p1], note="回收甲的连续两页")
        tl.handback(jia, lid)                          # 两张页同时还，但净化按任务节奏
        tl.advance(3)                                  # t=10
        # 维护任务二：净化脏页 P2，与任务一短暂重叠
        t2 = tl.open_maintenance([2], note="净化脏页 P2")
        tl.advance(2)                                  # t=12
        if early_sanitize_p2:
            tl.complete_maintenance(t2)                # 撤销改判：P2 提前净化
        else:
            tl.cancel_maintenance(t2)                  # 任务二撤销，P2 仍脏
        tl.advance(3)                                  # t=15
        tl.sanitize_page(p0, tid=t1)                   # 任务一净化 P0
        if long_outage:
            tl.advance(10)                             # t=25：任务一迟迟不收尾
            tl.sanitize_page(p1, tid=t1)
            tl.complete_maintenance(t1, pids=[])
            order.end_minute = 30
        else:
            tl.advance(5)                              # t=20
            tl.sanitize_page(p1, tid=t1)
            tl.complete_maintenance(t1, pids=[])
        return pool, m, tl, yi, order

    def heading(title: str) -> None:
        print("=" * 72)
        print(title)
        print("=" * 72)

    # ---- 主工况：重叠 + 任务二撤销 ---------------------------------------
    pool, m, tl, yi, order = build_timeline()
    calc = AvailabilityCalculator(tl)

    heading("班中询价（t=12，依据只算到当前分钟；重叠按并集，不重复计）")
    mid = calc.calculate(order, up_to_minute=12)
    print(f"  订单窗口 [{order.start_minute},{order.end_minute})，"
          f"已发生 {mid.total_minutes} 分钟，影响 {mid.impact_minutes} 分钟")
    for seg in mid.segments:
        print(f"  影响段 [{seg.start_minute},{seg.end_minute}) {seg.minutes} 分钟：{seg.reason_summary}")

    desk = CompensationDesk()
    desk.define_tier("prem", "预购容量补时档", TierEntitlement.PREMIUM, (1, 99))
    desk.define_tier("base", "无补时权益档", TierEntitlement.NONE, (1, 99))
    desk.register_customer("乙", "prem")

    heading("早出补时：按当时能确认的不足依据发 provisional 额度并冻结快照")
    credit = desk.grant_for_interruption("乙", "O1", mid, shift=1, final=False)
    print(f"  额度 {credit.credit_id}：{credit.granted_minutes} 分钟，状态 {credit.status.value}")

    heading("额度用在另一张符合条件的预约上")
    rsv = desk.register_reservation("R2", "乙", shift=2, billed_minutes=5)
    entry = desk.redeem("乙", credit.credit_id, "R2", 5)
    print(f"  抵扣分录 #{entry.entry_id}：{entry.minutes} 分钟；余额 {desk.balance('乙')} 分钟")
    view = desk.order_redemption_view("乙", "R2")
    print(f"  本单兑现记录：登记 {view.billed_minutes}，已抵扣 {view.deducted_minutes}")

    heading("维护结束重放工况，出可复核结算")
    final = calc.calculate(order)
    settled, settle_entries = desk.settle("乙", "O1", final, credit)
    print(f"  最终影响 {final.impact_minutes} 分钟；额度状态 {settled.status.value}，"
          f"余额 {desk.balance('乙')} 分钟")
    for e in settle_entries:
        print(f"  结算分录 #{e.entry_id} {e.kind.value}：{e.minutes} 分钟（{e.note}）")

    heading("租户视图脱敏：乙看不到甲的任何使用记录")
    red = final.redacted_for_tenant()
    leak = [mb for mb in red.minute_basis
            if "OCCUPIED_OTHER" in mb.reasons.values()]
    print(f"  租户视图原因码：{sorted({c for mb in red.minute_basis for c in mb.reasons.values()})}")
    print(f"  含别家归属的依据条数：{len(leak)}（应为 0）")

    heading("对照一：维护区多释放一张合格页（P2 提前净化），本单影响时长改变")
    _, _, tl2, _, order2 = build_timeline(early_sanitize_p2=True)
    report2 = AvailabilityCalculator(tl2).calculate(order2)
    print(f"  本单最终影响：{report2.impact_minutes} 分钟（原工况 {final.impact_minutes} 分钟）")

    heading("对照二：相同中断换成未购补时权益的档次，后续预约不被抵扣")
    desk2 = CompensationDesk()
    desk2.define_tier("base", "无补时权益档", TierEntitlement.NONE, (1, 99))
    desk2.register_customer("丙", "base")
    none_credit = desk2.grant_for_interruption("丙", "O1", final, shift=1)
    print(f"  补时发放结果：{none_credit}（None = 不发额度）")
    rsv3 = desk2.register_reservation("R3", "丙", shift=2, billed_minutes=10)
    try:
        desk2.redeem("丙", "nope", "R3", 5)
    except PermissionError as exc:
        print(f"  抵扣被拒：{exc}")
    print(f"  后续预约实际抵扣：{rsv3.deducted_minutes} 分钟（应为 0）")

    heading("对照三：中断拉长（实际影响超过早出额度），已用抵扣不追回，只补登")
    _, _, tl3, _, order3 = build_timeline(long_outage=True)
    desk3 = CompensationDesk()
    desk3.define_tier("prem", "预购容量补时档", TierEntitlement.PREMIUM, (1, 99))
    desk3.register_customer("乙", "prem")
    mid3 = AvailabilityCalculator(tl3).calculate(order3, up_to_minute=12)
    c3 = desk3.grant_for_interruption("乙", "O1", mid3, shift=1, final=False)
    desk3.register_reservation("R2", "乙", shift=2, billed_minutes=5)
    desk3.redeem("乙", c3.credit_id, "R2", 5)
    final3 = AvailabilityCalculator(tl3).calculate(order3)
    settled3, entries3 = desk3.settle("乙", "O1", final3, c3)
    print(f"  最终影响 {final3.impact_minutes} 分钟，补登 {[e.minutes for e in entries3]}，"
          f"余额 {desk3.balance('乙')} 分钟")


if __name__ == "__main__":
    demo()
