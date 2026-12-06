# 多租户模拟缓冲池

只操作**模拟字节页**的多租户缓冲池，纯 Python 标准库实现，无外部依赖。

## 运行

```bash
python3 bufferpool.py            # 中文演示：同一批状态重放“甲回来 / 甲放弃”
python3 -m unittest test_bufferpool -v   # 11 个端到端测试

python3 compensation.py          # 补时台演示：班中询价 → 早出补时 → 抵扣 → 结束结算
python3 -m unittest test_compensation -v # 20 个补时域测试（与上面 11 个互不影响）
```

## 模型

- 6 张虚构页（`SimDevice`），每页 4 段 × 8 字节 = 32 字节；设备只存模拟字节。
- 写入生命周期：`PENDING`（已受理、可撤回）→ `INFLIGHT`（已交设备、不可撤回）→
  `DONE`。设备“先接受、后回报”，回报到达时才真正落字节。
- **代次（generation）**：每页一个代次，每个写请求记录提交时的有效代次，
  页映射（`MAPPED` 事件）也记代次。净化清零时代次 +1。
- 三个不同事件分别留痕，互不合并：
  - `HANDBACK`：上家退出、交还缓冲（普通交还立刻拆旧映射；封存则保留归属）；
  - `OLD_GEN_DRAINED`：旧代次在途写全部收尾；
  - `SANITIZED`：页被覆盖为全零，可跨户借用。
- 清零之后才落到本页的旧代写（代次不匹配）判 `LATE_STALE`，**绝不落字节**，
  该页转 `QUARANTINED` 阻断交接，须重新净化（`recover`）后才能再出租。

## 三个角色

| 角色 | 入口 | 能力 |
| --- | --- | --- |
| 租户 | `TenantHandle` | 分段写、读、交还、封存续跑、开机领回、放弃、借新缓冲 |
| 维护端 | `Maintainer` | 撤回尚可撤回的写、等旧写收尾、清零净化、隔离恢复、重启重建账本 |
| 受理者 | `BufferPool.borrow` | 连续/零散分配、签保障、排队等候、班次截止判定 |

## 受理策略（服务条款）

1. **已签出的保障必须兑现**——所以只在确实有干净库存时才签 `Guarantee`。
2. 无库存时：未来班次的订单只进 `waiting`（无保障，可改期）；当班订单直接
   `rejected`，不做空头承诺。过了首班的订单只能改期。
3. 连续空间按相邻干净页段（run）分配；两张不相邻的干净散页可办零散小单，
   不能凑连续单。
4. 同租户续接权：甲的封存页保留原主归属与内容，不进入可承诺库存，因此
   乙的连续订单在甲表态前只能等候；甲一旦放弃，维护端净化后等候单自动转正。
5. 净化/恢复产生新干净页时，`_promote_waiting()` 会让可满足的等候单转正并
   补签保障。

## 关键场景（均在测试中固化）

- `test_borrow_reads_zero_then_own_bytes`：跨户借用读到全零，再写自己的值。
- `test_late_stale_write_after_sanitize_blocks_handoff`：清零后注入一条仍对
  原页生效的旧代写 → 原交接不能照发、页隔离、恢复后才能再借。
- `test_nonadjacent_pages_cannot_serve_contiguous_order`：乙改要两张相邻，
  唯一另一张空页不相邻 → 单页仍合格、乙的订单不能成交。
- `test_fork_replays_two_outcomes...`：`fork()` 深拷贝同一批状态，分别重放
  甲回来（内容完好、乙等候单过期改期）与甲放弃（净化后乙转正拿保障、读到全零）。
- `test_*_guarantee_fulfilled` / `..._rejected_not_waited` /
  `..._reschedule`：连续空间、截止班次、已签保障必兑现。

## 补时台（compensation.py）

在不改缓冲池既有规则的前提下，于真实页状态之上叠加容量补偿域，回答
“同一时段两次维护受限，租户到底能领几分钟补偿”。

### 数据来源（只认真实工况）

- **实际页状态与占用**：`ShiftTimeline` 在每个动作后固化一帧 `PageFrame`
  （`PageState`、归属、进行中的维护任务号）；
- **清洁记录**：`sanitize` / 隔离 `recover` 各留一条 `CleaningRecord`，
  与普通状态变更区分；
- **可用时段计算**（`AvailabilityCalculator`）只读时间线，逐分钟复刻受理者的
  run 分配规则，按预约容量 `count` 与是否成组 `contiguous` 判定本单能否交货。

### “有页净化” ≠ “订单已能履行”

页变 `CLEAN` 只是单页合格；连续两页的单还要存在长度 ≥2 的相邻干净 run。
四张页班次里，单独一张 P3 干净时连续单全程不可履行；维护区多释放一张
合格的相邻页（P2 提前净化）后，本单影响分钟立刻缩短（测试固化为 15 → 7）。

### 重叠口径与补时决策

- 两个维护任务短暂重叠时，影响分钟按各任务限制区间对**订单窗口的并集**计算，
  同一分钟本单不能被服务只计一次，不按任务时长相加；
- 单一而明确的中断 → `grant_for_interruption(final=True)` 直接发 **confirmed**
  正常补时；
- 中断仍在发展（任务重叠、一件撤销后净化提前）→ 先发 **provisional** 额度并
  冻结逐分钟依据快照；维护结束重放完整工况后 `settle()` 出可复核结算：
  - 实际更长 → `settle_topup` 只补差额，**已用抵扣不追回**；
  - 实际更短 → `settle_trim` 只冲尚未兑现的余额，余额不为负；
  - 恰好一致 → `settle_confirm` 坐实，不补不冲。

### 服务档、抵扣与隐私

- `CompensationDesk` 自管服务档（`PREMIUM` / `STANDARD` / `NONE`）、可抵扣
  时段与已兑现余额；额度可花在**另一张符合条件**的预约上（`redeem`），
  客户经 `order_redemption_view` / `ledger_of` 只查本户、本单记录；
- `NONE` 档次面对同一中断不发额度，后续预约的抵扣尝试被拒、实际抵扣为 0；
- `AvailabilityReport.redacted_for_tenant()` 输出租户视图：别家占用只显示
  `OCCUPIED`（值班员视图才是带归属的 `OCCUPIED_OTHER`），逐页依据不带入，
  报告文本不含任何别家租户名。
