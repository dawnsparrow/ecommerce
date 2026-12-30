"""定价与利润测算。费用参数来自 config/business.toml，不写死在代码里。

售价 = (货价 + 国内运费 + 货代费) × 汇率 + 跨境物流成本（藏价）
       ─────────────────────────────────────────────────
                 1 − 各项费率之和 − 目标利润率
"""
from __future__ import annotations

import math
import tomllib
from dataclasses import dataclass
from pathlib import Path

from app.config import ROOT

BUSINESS_FILE = ROOT / "config" / "business.toml"
if not BUSINESS_FILE.exists():
    BUSINESS_FILE = ROOT / "config" / "business.example.toml"
SCALAR_FIELDS = (
    "exchange_rate",
    "commission_rate",
    "transaction_fee_rate",
    "other_fee_rate",
    "domestic_shipping_cny",
    "forwarder_fee_cny",
    "target_margin",
)
GOODS_TYPES = {"general": "普货", "special": "特货"}


class PricingError(Exception):
    pass


@dataclass(frozen=True)
class HiddenFee:
    """跨境物流成本（藏价）的阶梯表。tiers: ((重量上限克, 费用), ...) 按重量升序。"""

    tiers: tuple[tuple[float, float], ...]
    over_step_g: float
    over_step_fee: float

    def fee(self, weight_g: float) -> float:
        if weight_g <= 0:
            raise PricingError("重量必须大于 0")
        weight = math.ceil(weight_g / 10) * 10  # 官方工具按 10 克向上取整后查表
        for up_to, fee in self.tiers:
            if weight <= up_to:
                return fee
        last_weight, last_fee = self.tiers[-1]
        return last_fee + math.ceil((weight - last_weight) / self.over_step_g) * self.over_step_fee


@dataclass(frozen=True)
class SiteCosts:
    exchange_rate: float
    commission_rate: float
    transaction_fee_rate: float
    other_fee_rate: float
    domestic_shipping_cny: float
    forwarder_fee_cny: float
    target_margin: float
    hidden_fee: dict[str, HiddenFee]

    @property
    def fee_rate(self) -> float:
        return self.commission_rate + self.transaction_fee_rate + self.other_fee_rate


@dataclass(frozen=True)
class Quote:
    price: int  # 售价（当地货币，取整）
    cost_local: float  # 每单固定成本合计（当地货币）
    shipping_local: float  # 其中的跨境物流成本（藏价）
    fees_local: float  # 按比例收的费用
    profit_local: float
    profit_cny: float
    margin: float  # 利润 ÷ 售价


def load_site(site: str, path: Path = BUSINESS_FILE) -> dict:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    if site not in data:
        raise PricingError(f"{path.name} 里没有 [{site}] 这一节")
    return data[site]


def _parse_hidden_fee(name: str, raw: dict) -> HiddenFee:
    try:
        tiers = tuple((float(t["up_to_g"]), float(t["fee"])) for t in raw["tiers"])
        table = HiddenFee(tiers, float(raw["over_step_g"]), float(raw["over_step_fee"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise PricingError(f"hidden_fee.{name} 格式不对：{exc}") from None
    weights = [w for w, _ in tiers]
    if not tiers or weights != sorted(set(weights)) or table.over_step_g <= 0:
        raise PricingError(f"hidden_fee.{name} 的档位必须按重量从小到大排列，且 over_step_g 大于 0")
    return table


def load_costs(site: str, path: Path = BUSINESS_FILE) -> SiteCosts:
    section = load_site(site, path)
    missing = [n for n in SCALAR_FIELDS if n not in section]
    tables = section.get("hidden_fee") or {}
    if "general" not in tables:
        missing.append("hidden_fee.general")
    if missing:
        raise PricingError(f"{path.name} 的 [{site}] 还有参数没填：{', '.join(missing)}")
    costs = SiteCosts(
        **{n: float(section[n]) for n in SCALAR_FIELDS},
        hidden_fee={name: _parse_hidden_fee(name, raw) for name, raw in tables.items()},
    )
    if costs.exchange_rate <= 0:
        raise PricingError("exchange_rate 必须大于 0")
    return costs


def cross_border_shipping(costs: SiteCosts, weight_g: float, goods_type: str = "general") -> float:
    if goods_type not in costs.hidden_fee:
        raise PricingError(f"没有配置 {GOODS_TYPES.get(goods_type, goods_type)} 的藏价表（hidden_fee.{goods_type}）")
    return costs.hidden_fee[goods_type].fee(weight_g)


def _fixed_cost(costs: SiteCosts, goods_cny: float, weight_g: float, goods_type: str) -> tuple[float, float]:
    shipping = cross_border_shipping(costs, weight_g, goods_type)
    local = (goods_cny + costs.domestic_shipping_cny + costs.forwarder_fee_cny) * costs.exchange_rate + shipping
    return local, shipping


def evaluate(costs: SiteCosts, goods_cny: float, weight_g: float, price: float, goods_type: str = "general") -> Quote:
    """给定售价，算出利润。"""
    cost_local, shipping = _fixed_cost(costs, goods_cny, weight_g, goods_type)
    fees = price * costs.fee_rate
    profit = price - fees - cost_local
    return Quote(
        price=int(price),
        cost_local=round(cost_local, 2),
        shipping_local=round(shipping, 2),
        fees_local=round(fees, 2),
        profit_local=round(profit, 2),
        profit_cny=round(profit / costs.exchange_rate, 2),
        margin=round(profit / price, 4) if price else 0.0,
    )


def quote(costs: SiteCosts, goods_cny: float, weight_g: float, goods_type: str = "general") -> Quote:
    """按目标利润率反推售价（向上取整到整数）。"""
    denominator = 1 - costs.fee_rate - costs.target_margin
    if denominator <= 0:
        raise PricingError("各项费率加目标利润率已经达到或超过 100%，无法定价")
    cost_local, _ = _fixed_cost(costs, goods_cny, weight_g, goods_type)
    return evaluate(costs, goods_cny, weight_g, math.ceil(cost_local / denominator), goods_type)


@dataclass(frozen=True)
class PlatformPrice:
    """Shopee 把全球商品价格（人民币）换算成店铺商品价格的公式参数。

    只在发布时不引用妙手的发布设置（publish_use_miaoshou_setting = false）时才适用；
    引用时售价由妙手的定价模板或公式生成，与这里无关。
    请根据目标站点的费用和定价设置核对公式参数。
    """

    market_exchange_rate: float
    site_ratio: float
    fee_rate: float
    extra_fixed: float


def load_platform_price(site: str, path: Path = BUSINESS_FILE) -> PlatformPrice:
    section = load_site(site, path).get("platform_price")
    names = ("market_exchange_rate", "site_ratio", "fee_rate", "extra_fixed")
    if not isinstance(section, dict) or any(n not in section for n in names):
        raise PricingError(f"{path.name} 的 [{site}.platform_price] 没填全：需要 {', '.join(names)}")
    params = PlatformPrice(**{n: float(section[n]) for n in names})
    if params.market_exchange_rate <= 0 or params.site_ratio <= 0 or not 0 <= params.fee_rate < 1:
        raise PricingError(f"[{site}.platform_price] 的数值不合理")
    return params


@dataclass(frozen=True)
class MiaoshouFormula:
    """妙手“全球产品发布设置”里的公式定价：
    店铺折前价 = 全球价 × 妙手自己的汇率 × 网页上填的倍数 + 加数 − 减数，向上取整。

    妙手先用它自己的汇率（miaoshou_rate，人民币→当地货币，会变，接口读不到）换算，倍数是在这之上再乘的。
    如不需要额外调价，倍数应填 1。

    发布时引用妙手的发布设置（publish_use_miaoshou_setting = true）才适用。
    discount 是发布后自动加入的折扣活动的折扣（0.6 即 6 折），买家实际支付 折前价 × discount。
    这些数必须和妙手网页上保存的一致，接口读不到那份配置。见 config/business.toml。
    """

    miaoshou_rate: float
    multiplier: float = 1
    add: float = 0
    subtract: float = 0
    discount: float = 1

    def list_price(self, global_cny: float) -> int:
        """妙手按公式算出的店铺折前价。"""
        return math.ceil(round(global_cny * self.miaoshou_rate * self.multiplier + self.add - self.subtract, 6))

    def list_price_for(self, target_price: float) -> int:
        """要让买家折后支付 target_price，折前价应是多少。

        折后价是 折前价 × 折扣 再向上取整，
        所以折前价向下取整，折后价才正好是 target_price 而不会多出 1 元。
        """
        return math.floor(round(target_price / self.discount, 6))

    def discounted_price(self, list_price: float) -> int:
        """买家实际支付的折后价。"""
        return math.ceil(round(list_price * self.discount, 6))

    def global_price_for(self, target_price: float) -> float:
        """全球价（人民币，精确到分）应填多少，折前价才正好等于 list_price_for(target_price)。"""
        wanted = self.list_price_for(target_price)
        # 瞄准 wanted − 0.5：妙手的汇率有小幅波动，留出余量，向上取整后仍落在 wanted
        cents = round((wanted - 0.5 - self.add + self.subtract) / (self.miaoshou_rate * self.multiplier) * 100)
        for candidate in (cents, cents - 1, cents + 1, cents - 2, cents + 2):
            if candidate > 0 and self.list_price(candidate / 100) == wanted:
                return candidate / 100
        raise PricingError(f"按妙手的公式凑不出折前价 {wanted}：检查 miaoshou_formula 的倍数和加减数")


def load_miaoshou_formula(site: str, path: Path = BUSINESS_FILE) -> MiaoshouFormula:
    section = load_site(site, path).get("miaoshou_formula")
    if not isinstance(section, dict) or "miaoshou_rate" not in section:
        raise PricingError(f"{path.name} 的 [{site}.miaoshou_formula] 没填：至少需要 miaoshou_rate")
    names = ("miaoshou_rate", "multiplier", "add", "subtract", "discount")
    formula = MiaoshouFormula(**{k: float(section[k]) for k in names if k in section})
    if formula.miaoshou_rate <= 0 or formula.multiplier <= 0 or not 0 < formula.discount <= 1:
        raise PricingError(f"[{site}.miaoshou_formula] 的数值不合理")
    return formula


def use_miaoshou_setting(site: str, path: Path = BUSINESS_FILE) -> bool:
    """发布到店铺时是否引用妙手的发布设置（isUseShopeeGlobalSetting）。"""
    return bool(load_site(site, path).get("publish_use_miaoshou_setting", False))


def shop_price_from_global(costs: SiteCosts, platform: PlatformPrice, global_cny: float, weight_g: float, goods_type: str = "general") -> float:
    """Shopee 按换算公式从全球价算出的店铺价：(全球价 × 汇率 × 调价比例 + 藏价 + 额外固定项) ÷ (1 − 费率合计)。"""
    fixed = cross_border_shipping(costs, weight_g, goods_type) + platform.extra_fixed
    return (global_cny * platform.market_exchange_rate * platform.site_ratio + fixed) / (1 - platform.fee_rate)


def global_price_for(costs: SiteCosts, platform: PlatformPrice, target_price: float, weight_g: float, goods_type: str = "general") -> float:
    """要让店铺价落在 target_price，全球价（人民币，精确到分）应填多少。"""
    fixed = cross_border_shipping(costs, weight_g, goods_type) + platform.extra_fixed
    value = (target_price * (1 - platform.fee_rate) - fixed) / (platform.market_exchange_rate * platform.site_ratio)
    if value <= 0:
        raise PricingError(
            f"目标售价 {target_price} 太低：按平台的换算公式，光是固定加项和费率就超过了它，全球价算出来不是正数"
        )
    return round(value, 2)
