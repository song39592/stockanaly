# -*- coding: utf-8 -*-
"""显式资金 + 股数的组合记账层（**统计层的默认口径**）。

为什么从「权重目标金额」换成「现金 + 股数」
------------------------------------------------
旧口径把持仓记成**目标权重**，每日成交额 = `Δ权重 × 净值`。它有三个实测出来的缺陷：

1. **卖出价因子必须靠代数推导 → 写错过一次**。
   「被卖出的那部分吃哪个收益因子」在权重口径下不是现金流，只能翻译成收益因子：
   `sell_ret = OC×(1+R)-1`（错）vs `(1+R)/OC-1`（对）。写错就把「开盘→收盘」的
   涨幅重复算了一遍（实测虚高 +2.9%/笔，真实值 −2.1%/笔）。

2. **整手约束的余款凭空消失**。买入金额不按股数 → 整手在事后才算
   （`floor(amt/(px×lot))×lot`）→ 实测 **100% 的买入都留有不足一手的余款**
   （中位 629 元）。这部分钱在净值层面按全额参与收益，实际一股没买。

3. **没有现金账户** → 「卖出所得当天能不能再买入」在引擎里无法表达。

本模块的口径
------------
- 持仓记**实际股数**（买入整手、卖出可零股），现金记**真实余额**。
- 净值 = `cash + Σ 股数 × 收盘价`（**未复权价** → 与实盘账户一致）。
- 卖出就是「股数 × 成交价 → 现金进账」，**不再需要推导收益因子**
  → 缺陷 1 从根上消失。
- 买入按整手 → 余款**留在现金里**（不再消失）→ 缺陷 2 消失。
- 现金余额真实存在 → 「卖出所得当天能不能用」自动可表达 → 缺陷 3 消失。

价格口径的分工（**不可混用**）
------------------------------
- **未复权价（raw）**：成交价、股数、现金、市值 —— 都是真实金额与真实股数。
- **后复权价（hfq）**：只用于**策略信号**与**基准曲线**（`close_by_code` 喂给策略）。
  持仓市值用 raw 价，除权通过 `dividends`（送转股 + 现金分红）显式处理。

⚠️ **除权必须处理**：10 送 3 的除权日，股价除权下跌、股数增加、现金分红到账。
不处理 → 市值在除权日凭空跳变（看起来像亏损，实际是股票变多了）。

为什么是**数组化**而不是 dict
---------------------------
回测的极端规模是「全市场 5559 只 × 数百个交易日」。dict 记账意味着**每个交易日
都要对每只票做一次 Python 层的 dict 存取** → 5559 × 700 = 390 万次 → 全市场回测
从秒级掉到分钟级（本机可用内存只有 1.2GB，跑不动分钟级）。
数组化后每日递推是 O(C) 的 numpy 运算，全市场仍是秒级。

口径版本：`stats.SCHEMA_VERSION` 递增（报告可比性依据）。
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

#: 整手股数；0 = 不做整手约束（研究口径）
_LOT_DEFAULT = 100


@dataclass
class Position:
    """单只票的持仓状态（股数口径）。

    bought / sold / cost 都是**真实元**（累计值），用于逐笔归因。
    """
    shares: int = 0
    #: 累计买入金额（真实元）
    bought: float = 0.0
    #: 累计卖出金额（真实元）
    sold: float = 0.0
    #: 累计成本（佣金 + 印花税 + 滑点，真实元）
    cost: float = 0.0
    #: 当前持仓对应的买入金额（真实元，卖出按比例扣减、分红扣减、送转不改）
    #: —— 止盈止损的成本基准；`bought` 是累计值，不能当当前成本用
    cost_basis: float = 0.0


class Ledger:
    """组合的现金 + 持仓账本（显式口径的核心状态）。

    每日递推：
      1. 除权处理（送转股加股、现金分红到账）
      2. 目标权重 → 目标市值 → **目标股数**
      3. 与实际股数比较 → 买入 / 卖出
      4. 成交 → 现金变动、股数变动、成本累加
      5. 收盘估值：`nav = cash + Σ 股数 × 收盘价`

    持仓按**列下标**（`idx`）索引，`codes` 保留下标 → 代码的映射。
    """

    def __init__(self, codes, initial_capital: float,
                 lot_size: int = _LOT_DEFAULT):
        self.codes = [str(c) for c in (codes or [])]
        self.n = len(self.codes)
        self._idx = {c: i for i, c in enumerate(self.codes)}
        self.initial_capital = float(initial_capital)
        self.lot_size = int(lot_size)
        self.cash = float(initial_capital)
        # 持仓与累计量（数组化 → 全市场规模下仍是秒级）
        self.shares = np.zeros(self.n, dtype=np.int64)
        self.bought = np.zeros(self.n, dtype=np.float64)
        self.sold = np.zeros(self.n, dtype=np.float64)
        self.cost = np.zeros(self.n, dtype=np.float64)
        # 止盈止损的成本基准：当前持仓对应的买入金额（真实元）。
        # ⚠️ 与 bought 的区别：bought 是累计买入额（卖出不扣减、送转不调整），
        #    只用于逐笔归因；cost_basis 随卖出按比例扣减、随现金分红扣减、
        #    送转股不改总额（股数增加 → 每股成本自然下降）。
        self.cost_basis = np.zeros(self.n, dtype=np.float64)

        # ---- 现金约束的统计（暴露到 metrics，缺了就看不出「买不进去」）----
        #: 因现金不足而**削减**的买入次数（0 = 从未发生）
        self.cash_capped_buys: int = 0
        #: 因现金不足被削减的买入股数合计
        self.cash_capped_shares: int = 0
        #: 因现金不足而**放弃**的建仓次数（连一手都买不起）
        self.cash_blocked_buys: int = 0

    # ------------------------------------------------------------------ #
    # 索引
    # ------------------------------------------------------------------ #
    def idx_of(self, code: str) -> int:
        return self._idx[str(code)]

    def position(self, code: str) -> Position:
        """某只票的持仓快照（用于逐笔归因）。"""
        i = self._idx[str(code)]
        return Position(shares=int(self.shares[i]),
                        bought=float(self.bought[i]),
                        sold=float(self.sold[i]),
                        cost=float(self.cost[i]),
                        cost_basis=float(self.cost_basis[i]))

    def positions(self) -> dict[str, Position]:
        """全部持仓快照（{code: Position}）—— 逐笔明细用。"""
        return {c: self.position(c) for c in self.codes}

    # ------------------------------------------------------------------ #
    # 现金
    # ------------------------------------------------------------------ #
    def can_afford(self, amount: float) -> bool:
        return self.cash >= amount - 1e-9

    # ------------------------------------------------------------------ #
    # 成交
    # ------------------------------------------------------------------ #
    def buy(self, idx: int, shares: int, price: float, cost: float) -> None:
        """买入成交：扣现金、加股数、累加成本。"""
        if shares <= 0:
            return
        amount = shares * price
        self.shares[idx] += shares
        self.bought[idx] += amount
        self.cost[idx] += cost
        self.cash -= amount + cost
        # 成本基准只累加成交金额（不含佣金/滑点 → 与 raw 价格同量纲，
        # 止盈止损按价格比例判定才不会被费率污染）
        self.cost_basis[idx] += amount

    def sell(self, idx: int, shares: int, price: float, cost: float) -> None:
        """卖出成交：加现金、减股数、累加成本。"""
        if shares <= 0:
            return
        i = int(idx)
        sold = min(int(shares), int(self.shares[i]))
        if sold <= 0:
            return
        amount = sold * price
        # ⚠️ 先按比例扣成本基准（用**卖出前**的股数），再减股数
        self.cost_basis[i] -= self.cost_basis[i] * (sold / self.shares[i])
        self.shares[i] -= sold
        self.sold[i] += amount
        self.cost[i] += cost
        self.cash += amount - cost

    def cost_price(self, idx: int) -> float:
        """当前持仓的成本均价（元/股）；无持仓返回 0。

        止盈止损的成本基准 = 这个价 × (1 ± 阈值)。
        """
        i = int(idx)
        sh = int(self.shares[i])
        return float(self.cost_basis[i]) / sh if sh > 0 else 0.0

    # ------------------------------------------------------------------ #
    # 除权（送转股 + 现金分红）
    # ------------------------------------------------------------------ #
    def apply_ex_dividend(self, idx: int, shares_factor: float,
                          cash_per_share: float) -> tuple[int, float]:
        """除权日：按送转比例加股、按每股分红派现。

        参数：
          shares_factor   股数乘数（10 送 3 + 转增 2 → 1 + 3/10 + 2/10 = 1.5）
          cash_per_share  每股现金分红（每 10 股派 3 元 → 0.3）

        ⚠️ **分红按除权前的股数派**（A 股规则：股权登记日在除权日之前，
        登记日持股才有分红权 → 分红基数是送股前的股数）。
        顺序必须是「先按旧股数派现、再加股」→ 下面实现就是这个顺序。

        ⚠️ 股数加完可能不再是整手（A 股允许卖出零股，但买入必须整手）→ 保留真实股数。
        ⚠️ 现金分红会等额降低当前持仓的成本基准（止盈止损按 raw 价比较，
        分红已落袋 → 不能再算作仍持仓的成本）；送转股只改变股数，不改变基准总额。

        返回 (新增股数, 分红金额) —— 供逐笔明细同步（否则明细的股数与账本不一致）。
        """
        i = int(idx)
        if self.shares[i] <= 0:
            return 0, 0.0
        dividend = 0.0
        if cash_per_share:
            # 先派现（按送股前的股数）
            dividend = float(self.shares[i]) * float(cash_per_share)
            self.cash += dividend
            if dividend > 0:
                # 分红已落袋 → 成本基准等额降低；下限 0，避免异常分红造出负成本
                self.cost_basis[i] = max(0.0, self.cost_basis[i] - dividend)
        added = 0
        if shares_factor and abs(float(shares_factor) - 1.0) > 1e-12:
            # 再送股/转增：股数增加（可能产生零股，真实世界里允许持有）
            new_shares = int(round(int(self.shares[i]) * float(shares_factor)))
            added = new_shares - int(self.shares[i])
            self.shares[i] = new_shares
        return added, dividend

    # ------------------------------------------------------------------ #
    # 估值
    # ------------------------------------------------------------------ #
    def market_value(self, prices) -> float:
        """持仓市值（按未复权收盘价）。缺价（0）的持仓按 0 计。"""
        px = np.asarray(prices, dtype=np.float64)
        if px.size != self.n:
            raise ValueError(f"价格数组长度 {px.size} != 持仓数 {self.n}")
        return float(np.dot(self.shares.astype(np.float64), px))

    def nav(self, prices) -> float:
        """净值 = 现金 + 持仓市值。"""
        return self.cash + self.market_value(prices)


# ------------------------------------------------------------------ #
# 买入股数的现金约束分配
# ------------------------------------------------------------------ #

def allocate_buys(want_shares, prices, cash: float,
                  lot_size: int = _LOT_DEFAULT):
    """把「想买多少股」在**现金余额**约束下分配成「实际能买多少股」。

    参数：
      want_shares  每只票想买的股数（数组，长度 C；<=0 的忽略）
      prices       每只票的成交价（数组，长度 C）
      cash         可用现金（真实元）
      lot_size     整手股数；0 = 不做整手约束

    语义（用户 2026-12-09 定）：现金不够时**按比例削减各笔买入**
    （而不是放弃某几笔）—— 按比例才与「削减比例」无关地保持组合结构，
    且可预期、可解释。

    ⚠️ **判据只看「买入金额」，不含成本**：最低佣金是**固定金额**、不随买入额
    缩放（比例预留会把成本算错，实测多预留 3%）；代价是**允许现金短暂为负**
    （差一笔佣金），由净值层如实反映（净值转负 → `bankrupt` 标记照旧生效）。
    这也更贴近实盘：券商允许资金不足时先成交、事后追缴。

    返回 (实际股数数组, 实际花费, 是否发生过削减)。
    """
    want = np.asarray(want_shares, dtype=np.float64)
    px = np.asarray(prices, dtype=np.float64)
    if want.size != px.size:
        raise ValueError("want_shares 与 prices 长度不一致")
    if want.size == 0:
        return np.zeros(0, dtype=np.int64), 0.0, False

    active = (want > 0) & (px > 0) & np.isfinite(want) & np.isfinite(px)
    if not active.any():
        return np.zeros(want.size, dtype=np.int64), 0.0, False

    # 买入必须是整手（卖出才可以零股）→ 先向下取整到整手
    if lot_size > 0:
        shares = np.floor(want / lot_size) * lot_size
    else:
        shares = np.floor(want)
    shares = np.where(active, shares, 0.0)

    gross = float(np.dot(shares, np.where(active, px, 0.0)))
    if gross <= cash + 1e-9:
        return shares.astype(np.int64), gross, False

    # ---- 现金不够 → 按比例削减 ----
    ratio = max(0.0, cash / gross) if gross > 0 else 0.0
    if lot_size > 0:
        scaled = np.floor(shares * ratio / lot_size) * lot_size
    else:
        scaled = np.floor(shares * ratio)
    shares = np.minimum(shares, np.maximum(scaled, 0.0))
    # 整手离散性可能仍超 → 逐手退（只在真正超出时）
    for _ in range(60):
        amt = float(np.dot(shares, np.where(active, px, 0.0)))
        if amt <= cash + 1e-9:
            break
        step = lot_size if lot_size > 0 else 1
        over_idx = np.flatnonzero(active & (shares > 0))
        for k in over_idx:
            shares[k] = max(0.0, shares[k] - step)
            amt = float(np.dot(shares, np.where(active, px, 0.0)))
            if amt <= cash + 1e-9:
                break
    gross = float(np.dot(shares, np.where(active, px, 0.0)))
    return shares.astype(np.int64), gross, True


def shares_for_amount(amount: float, price: float, lot_size: int = _LOT_DEFAULT) -> int:
    """给定金额与价格，算能买多少股（整手向下取整）。

    整手约束只在**买入**侧生效 —— A 股规则：买入必须整手，卖出可以是零股。
    """
    if price <= 0 or amount <= 0:
        return 0
    if lot_size <= 0:
        return int(amount / price)
    return int(amount / (price * lot_size)) * lot_size
