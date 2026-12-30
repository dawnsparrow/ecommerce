"""财务：单笔订单的利润，以及用实际回款校准定价用的费率。

已实现的是两个纯计算；把它们接到订单和采购数据上、定期出报表、导入卖家中心的结算报表做精确对账，都还没做。
妙手的订单只有“预估回款”，没有逐笔结算明细。
"""
from __future__ import annotations

from dataclasses import dataclass

from app.errors import NotImplementedYet


@dataclass(frozen=True)
class OrderProfit:
    revenue_cny: float  # 回款折成人民币
    cost_cny: float  # 货价 + 国内运费 + 货代费
    profit_cny: float
    margin: float  # 利润 ÷ 回款


def order_profit(escrow_local: float, exchange_rate: float, goods_cny: float, domestic_shipping_cny: float, forwarder_fee_cny: float) -> OrderProfit:
    """一笔订单的利润。escrow_local 是平台回款（已扣佣金、手续费、藏价），当地货币。"""
    if exchange_rate <= 0:
        raise ValueError("汇率必须大于 0")
    revenue = escrow_local / exchange_rate
    cost = goods_cny + domestic_shipping_cny + forwarder_fee_cny
    profit = revenue - cost
    return OrderProfit(round(revenue, 2), round(cost, 2), round(profit, 2), round(profit / revenue, 4) if revenue else 0.0)


def effective_deduction_rate(pay_amount: float, escrow_amount: float) -> float:
    """平台实际扣掉的比例 = 1 − 回款 ÷ 买家支付金额。包含佣金、各种手续费和藏价。

    用来核对 config/business.toml 里的费率：定价时假设的扣费如果明显低于它，说明定价偏低。
    """
    if pay_amount <= 0:
        raise ValueError("支付金额必须大于 0")
    return round(1 - escrow_amount / pay_amount, 4)


def import_settlement_report(path: str):
    raise NotImplementedYet("结算报表导入", "需要一份卖家中心导出的结算报表样例来确定格式。")
