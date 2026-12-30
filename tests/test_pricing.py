import pytest

from app import pricing
from app.pricing import HiddenFee, PricingError, SiteCosts

GENERAL = HiddenFee(((500, 25), (1000, 55), (1500, 95), (2000, 135), (2500, 185)), 500, 60)
SPECIAL = HiddenFee(((500, 45), (1000, 85), (1500, 135), (2000, 185), (2500, 245)), 500, 70)
COSTS = SiteCosts(
    exchange_rate=4.5,
    commission_rate=0.06,
    transaction_fee_rate=0.02,
    other_fee_rate=0.0,
    domestic_shipping_cny=2.0,
    forwarder_fee_cny=1.0,
    target_margin=0.2,
    hidden_fee={"general": GENERAL, "special": SPECIAL},
)

# 取自官方表格“台湾虾皮普货 / 特货”两张查找表的原始数值：(重量克, 普货藏价, 特货藏价)
OFFICIAL_SAMPLES = [
    (130, 25, 45),
    (500, 25, 45),
    (510, 55, 85),
    (1000, 55, 85),
    (1010, 95, 135),
    (1500, 95, 135),
    (1510, 135, 185),
    (2000, 135, 185),
    (2010, 185, 245),
    (2500, 185, 245),
    (2510, 245, 315),
    (3000, 245, 315),
    (3010, 305, 385),
    (3500, 305, 385),
    (10000, 1085, 1295),
    (20000, 2285, 2695),
    (30000, 3485, 4095),
]


@pytest.mark.parametrize("weight,general,special", OFFICIAL_SAMPLES)
def test_shipped_config_reproduces_official_table(weight, general, special):
    costs = pricing.load_costs("shopee_tw")
    assert pricing.cross_border_shipping(costs, weight, "general") == general
    assert pricing.cross_border_shipping(costs, weight, "special") == special


def test_weight_is_rounded_up_to_10g_before_lookup():
    assert GENERAL.fee(500.4) == 55  # 官方工具先向上取整到 510 克
    assert GENERAL.fee(495) == 25


def test_invalid_weight_and_unknown_goods_type():
    with pytest.raises(PricingError):
        GENERAL.fee(0)
    with pytest.raises(PricingError):
        pricing.cross_border_shipping(COSTS, 100, "bulky")


def test_quote_hits_target_margin():
    # 固定成本 = (14.9 + 2 + 1) × 4.5 + 25 = 105.55；售价 = ceil(105.55 / (1 − 0.08 − 0.2)) = 147
    q = pricing.quote(COSTS, goods_cny=14.9, weight_g=130)
    assert q.price == 147
    assert q.cost_local == 105.55 and q.shipping_local == 25
    assert q.fees_local == pytest.approx(11.76)
    assert q.profit_local == pytest.approx(29.69)
    assert q.margin >= 0.2


def test_special_goods_cost_more():
    assert pricing.quote(COSTS, 14.9, 130, "special").price > pricing.quote(COSTS, 14.9, 130).price


def test_evaluate_shows_loss_at_low_price():
    q = pricing.evaluate(COSTS, goods_cny=14.9, weight_g=130, price=73.38)
    assert q.profit_local < 0 and q.margin < 0


def test_impossible_margin_is_rejected():
    costs = SiteCosts(**{**COSTS.__dict__, "target_margin": 0.95})
    with pytest.raises(PricingError):
        pricing.quote(costs, 10, 100)


def test_missing_parameters_are_named(tmp_path):
    path = tmp_path / "business.toml"
    path.write_text("[shopee_tw]\nexchange_rate = 4.5\ncommission_rate = 0.06\n", encoding="utf-8")
    with pytest.raises(PricingError) as exc:
        pricing.load_costs("shopee_tw", path)
    message = str(exc.value)
    assert "forwarder_fee_cny" in message and "hidden_fee.general" in message and "exchange_rate" not in message
    with pytest.raises(PricingError):
        pricing.load_costs("tiktok_my", path)


def test_unsorted_tiers_are_rejected(tmp_path):
    path = tmp_path / "business.toml"
    scalars = "\n".join(f"{n} = 0.1" for n in pricing.SCALAR_FIELDS)
    path.write_text(
        f"[shopee_tw]\n{scalars}\n[shopee_tw.hidden_fee.general]\n"
        "tiers = [{up_to_g = 1000, fee = 55}, {up_to_g = 500, fee = 25}]\nover_step_g = 500\nover_step_fee = 60\n",
        encoding="utf-8",
    )
    with pytest.raises(PricingError):
        pricing.load_costs("shopee_tw", path)


def test_platform_formula_uses_example_rates():
    costs, platform = pricing.load_costs("shopee_tw"), pricing.load_platform_price("shopee_tw")
    assert round(pricing.shop_price_from_global(costs, platform, 43.0, 100)) == 400
    assert round(pricing.shop_price_from_global(costs, platform, 50.0, 130)) == 450


@pytest.mark.parametrize("target,weight", [(229, 100), (246, 130), (399, 900), (1280, 2600)])
def test_global_price_is_the_inverse_of_the_platform_formula(target, weight):
    costs, platform = pricing.load_costs("shopee_tw"), pricing.load_platform_price("shopee_tw")
    global_cny = pricing.global_price_for(costs, platform, target, weight)
    assert round(pricing.shop_price_from_global(costs, platform, global_cny, weight)) == target


def test_target_too_low_for_the_platform_formula_is_rejected():
    costs, platform = pricing.load_costs("shopee_tw"), pricing.load_platform_price("shopee_tw")
    with pytest.raises(PricingError):
        pricing.global_price_for(costs, platform, 90, 100)  # 90 × 0.70 = 63，小于固定加项 65


def test_missing_platform_price_section_is_reported(tmp_path):
    path = tmp_path / "business.toml"
    path.write_text("[shopee_tw]\nexchange_rate = 4.9\n", encoding="utf-8")
    with pytest.raises(PricingError):
        pricing.load_platform_price("shopee_tw", path)


def test_shipped_config_has_logistics_defaults():
    site = pricing.load_site("shopee_tw")
    assert site["logistics_channel_ids"] == [38010, 38011, 38012, 38018, 38020]
    assert site["image_size"] == 800


def test_miaoshou_formula_round_trip():
    formula = pricing.MiaoshouFormula(miaoshou_rate=4.8, discount=0.6)
    for target in (229, 246, 99, 1234):
        wanted = formula.list_price_for(target)
        assert formula.discounted_price(wanted) == target
        assert formula.list_price(formula.global_price_for(target)) == wanted
    assert formula.list_price_for(229) == 381 and formula.global_price_for(229) == 79.27
    assert (formula.discounted_price(101), formula.discounted_price(204)) == (61, 123)


def test_miaoshou_formula_applies_multiplier():
    formula = pricing.MiaoshouFormula(miaoshou_rate=5, multiplier=2)
    assert (formula.list_price(25), formula.list_price(30)) == (250, 300)


def test_miaoshou_formula_with_add_and_subtract():
    formula = pricing.MiaoshouFormula(miaoshou_rate=5, add=30, subtract=10, discount=1)
    assert formula.list_price(formula.global_price_for(300)) == 300


def test_business_file_formula_matches_example():
    formula = pricing.load_miaoshou_formula("shopee_tw")
    assert (formula.miaoshou_rate, formula.multiplier, formula.discount) == (5, 1, 0.75)
    assert pricing.use_miaoshou_setting("shopee_tw") is True


def test_shipped_config_fee_rates_match_example():
    costs = pricing.load_costs("shopee_tw")
    assert costs.commission_rate == 0.10
    assert costs.transaction_fee_rate == 0.03
