"""限制网页回传字段。业务对象不接受网页脚本、会话或登录信息。"""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, ValidationError


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False, str_max_length=1024)


class MarketRow(Model):
    pid: str = Field(pattern=r"^[0-9]+$")
    shopId: str = Field(pattern=r"^[0-9]+$")
    title: str = Field(min_length=1)
    price: float = Field(gt=0)
    sold: int = Field(ge=0)
    minPrice: float | None = None
    maxPrice: float | None = None
    historicalSold: int | None = None
    payment: float | None = None
    soldIn30Growth: float | None = None
    genTime: str | None = None
    categoryStructure: str = ""
    shopLocation: str = ""
    shopName: str = ""
    skuNumber: int | None = None
    image: str = ""


class Page(Model):
    rows: list[MarketRow] = Field(max_length=20)


class Market(Model):
    pages: list[Page] = Field(min_length=1, max_length=5)


class SessionCheck(Model):
    accountCount: int = Field(ge=0)
    valid1688Count: int = Field(ge=0)


class AccountCheck(SessionCheck):
    addressMatched: bool
    forwarderBound: bool


class ProductCheck(Model):
    itemId: str
    shop: str
    title: str
    listed: bool


class Record(Model):
    purchaseOrderSn: str = Field(min_length=1)
    purchaseOrderStatus: str
    waybillCode: str = ""
    logisticsName: str = ""


class Shipping(Model):
    orderSn: str
    records: list[Record]


class Package(Model):
    orderSn: str
    packageId: str


class Receipt(Package):
    purchaseOrderSns: list[str] = Field(min_length=1)


class Line(Model):
    opOrderItemId: str
    sourceItemId: str
    sourceSkuId: str
    quantity: int = Field(gt=0)


class Preview(Package):
    items: list[Line] = Field(min_length=1)
    addressMatched: bool
    forwarderBound: bool
    stockChecked: bool
    alreadyOrdered: bool
    sumPaymentCny: float = Field(gt=0)
    shippingCny: float = Field(ge=0)


class Forwarder(Package):
    forwarderName: str
    pushed: bool


SCHEMAS = {
    "haiying.search": {"ok": Market},
    "shopee.inspect": {"ok": ProductCheck},
    "shopee.delist": {"confirmed": ProductCheck},
    "miaoshou.keep_alive": {"ok": SessionCheck},
    "miaoshou.check_session": {"ok": AccountCheck},
    "miaoshou.sync_purchase_status": {"ok": Shipping},
    "miaoshou.preview": {"preview_ok": Preview, "already_ordered": Receipt},
    "miaoshou.order": {"ordered": Receipt, "already_ordered": Receipt},
    "miaoshou.forwarder": {"ok": Forwarder},
    "miaoshou.push": {"confirmed": Forwarder},
}


def validate(action: str, payload: dict, raw: dict) -> dict:
    if not isinstance(raw, dict) or raw.keys() - {"state", "data"} or not isinstance(raw.get("state"), str):
        raise ValueError("结果必须为 {state, data}")
    state, data = raw["state"], raw.get("data", {})
    if state in {"blocked", "waiting_login", "retry", "needs_check", "waiting_forwarder"}:
        if data != {} or (state == "waiting_forwarder" and action != "miaoshou.forwarder"):
            raise ValueError("异常状态不得携带其他数据，或状态不适用于该动作")
        return {"state": state, "data": {}}
    schema = SCHEMAS[action].get(state)
    if not schema:
        raise ValueError("结果状态与领取的动作不匹配")
    try:
        data = schema.model_validate(data).model_dump(exclude_none=True)
    except ValidationError as exc:
        fields = [str(e["loc"]) for e in exc.errors(include_input=False)[:5]]
        raise ValueError(f"结果字段不符合约定：{fields}") from None
    if "pages" in data and len(data["pages"]) != len(payload["bodies"]):
        raise ValueError("查询页数不符")
    if "valid1688Count" in data and data["valid1688Count"] > data["accountCount"]:
        raise ValueError("有效账号数超过总账号数")
    if "purchaseOrderSns" in data and not all(sn.strip() for sn in data["purchaseOrderSns"]):
        raise ValueError("需要有效采购单号")
    return {"state": state, "data": data}
