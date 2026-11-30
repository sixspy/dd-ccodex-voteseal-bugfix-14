# voteseal-bugfix-14 修复册 · 取消时锁漏改提案离开排队

- 领域：其它垂类行业 · web3 区块链 链上治理
- 修复对象：取消时锁只改时锁 `cancelled`，提案仍停留 `queued`，漏斗重复计数（双态分裂）
- 账号体系：冻结，本修零改动

## 一、正确性口径（当日钉死，只走一条写路径）

**择定甲路径**：取消请求在同一数据库事务、同一把「取消回写提案互斥」锁内，
先落时锁 `cancelled`，再把正式提案由 `queued` 回写为 `cancelled`；
提案回写未命中排队态或落库失败时，整笔回滚，时锁正式状态零改、提案正式状态零改、正式审计零留痕。

- 不设影子区、不做异步补偿、不做双清旁门；乙路径（影子区 + 原子升正）本修不启用。
- 提案取消后的正式态即 `cancelled`，不存在正式提案零改的中间态。

## 二、取消回写提案互斥（争用核销单独成段）

- 互斥键：`timelock-cancel:{queue_id}`（`locks.cancel_queue_key`）。
- 双会话并发取消同一条时锁：持锁方走完整事务（200），败方在锁闸处即得 409，
  败方对时锁、提案、审计三处正式态零改动（败方零正式）。
- `try_acquire` 以 `INSERT OR IGNORE` + 持锁人复核实现，并发同键争抢败方得到 409 而非 500。
- 争用核销：成功路在同一事务内删除锁行后提交；失败路整笔回滚连带锁插入一并撤销，
  `resource_locks` 不残留。

## 三、跨服务落点（假绿跨服务安置收束，禁止单点补丁）

1. 时锁服务 `timelock_svc.cancel_queue`：锁内同事务双写，异常显式回滚；
   队列列表联表带出 `proposal_status` 与 `states_aligned`。
2. 提案服务 `proposals_svc.leave_queue_on_cancel`：守卫 UPDATE 限定 `status='queued'`，
   命中 0 行即抛 409 触发整笔回滚，并写 `proposal.cancel-queue` 离队审计。
3. 锁服务 `locks`：互斥键工厂 + 原子争锁；`db.connect` 设 `busy_timeout=5000`。
4. 报表服务 `reports_svc.queue_proposal_reconciliation`：漏斗返回跨表对账，
   分裂双态点名时锁号与提案号，`consistent=false` 拒绝假绿；不是只改报表页徽章。
5. 总览服务 `dashboard`：复用同一对账口径暴露账实告警。
6. 审计服务 `audit_svc`：新增 `GET /api/audit/cancel-trace/{queue_id}`，
   联检取消痕迹与提案离队痕迹成对、双表正式态对齐。
7. 审计编号 `db.audit`：时间戳叠加进程内单调序号，消除同毫秒连写撞 UNIQUE 的账实缺陷。

页面（五页依次验收）：提案页、治理报表页、总览页、时间线页、时锁队列页。
其中提案页与时间线页沿用既有通用渲染（状态直出、审计流直出），后端落账即正确，不做角标式伪改。

## 四、红测与压测（先见红后消缺）

独占红测三份，修复前全部见红、修复后全部转绿：

| 文件 | 夹具/断言 |
| --- | --- |
| `tests/bug_can_prop_red.py` | 时锁 cancelled 提案仍 queued（失败测甲）；回写失败整笔回滚、正式态零改 |
| `tests/bug_can_prop_fake.py` | 漏斗把双态当已清队列假绿（失败测乙）；对账须识别注入分裂并点名 |
| `tests/bug_can_prop_race.py` | 两路「取消回写提案互斥」无锁双成；败方零正式、锁全核销 |

锁压脚本：`scripts/duel_can_skip_prop.py`（`python3 -I scripts/duel_can_skip_prop.py 20`），
20 轮并发对决全部一成一败、跨表零分裂、审计各一条、锁全核销。

## 五、交班证据（提案离队）

- 离队态：取消后 `proposals.status` 由 `queued` 变为 `cancelled`，与 `timelock_queue.status=cancelled` 同事务落账。
- 联检证据：审计 `timelock.cancel`（时锁号）与 `proposal.cancel-queue`（提案号）成对；
  `GET /api/audit/cancel-trace/{queue_id}` 返回 `linked=true、states_aligned=true、ok=true`。
- 账实证据：报表/总览对账 `split_duals=0、consistent=true`；时锁队列页 `states_aligned=1`。
- 五页联检与全量 `pytest`（14 项）全绿，真实 HTTP 服务端到端复核通过。

## 六、范围边界

本修只消「取消时锁漏改提案离开排队」。撤销漏回源、入队无锁双成等邻题不并入本修，
不以角标文案改动充当合入。
