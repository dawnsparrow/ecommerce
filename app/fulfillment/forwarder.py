"""货代导入表格。

货代系统只能在网页上手动批量导入：下载模板 → 填写 → 上传。本模块生成填好的表格，老板每天上传一次。
模板在 docs/reference/货代导入模板-*.xlsx：第 1 行是说明，第 2 行是表头，数据从第 3 行开始。
老板平时用“国内快递单号 + 物流公司”的出货方式，这里也按这种方式填。

已实现：把要出货的明细写成表格。未实现：从订单和采购单里自动取出这些明细（要等采购跟单做完）。
表格没有用真实订单在货代系统里导入验证过。
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from openpyxl import load_workbook

from app.config import ROOT

TEMPLATE_GLOB = "货代导入模板-*.xlsx"
HEADER_ROW, FIRST_DATA_ROW = 2, 3
# 模板的列（B 到 J；K 以后是另外两种出货方式用的，留空）
COLUMNS = {"order_sn": "B", "warehouse": "C", "item_id": "D", "sku_id": "E", "seller_sku": "F", "spec": "G", "image_url": "H", "tracking_no": "I", "courier": "J"}
REQUIRED = ("order_sn", "warehouse", "item_id", "sku_id", "tracking_no", "courier")


@dataclass(frozen=True)
class ShipmentLine:
    """一个订单里的一个规格，对应一个国内快递包裹。"""

    order_sn: str  # 平台订单编号
    warehouse: str  # 货代的仓库名称
    item_id: str  # 平台商品 ID
    sku_id: str  # 平台 SKU ID
    tracking_no: str  # 国内快递单号
    courier: str  # 物流公司
    seller_sku: str = ""
    spec: str = ""
    image_url: str = ""


def template_path() -> Path:
    found = sorted((ROOT / "docs" / "reference").glob(TEMPLATE_GLOB),
                   key=lambda p: (p.name != "货代导入模板-example.xlsx", p.name))
    if not found:
        raise FileNotFoundError("找不到货代导入模板（docs/reference/货代导入模板-*.xlsx）")
    return found[-1]


def validate(lines: list[ShipmentLine]) -> list[str]:
    problems = []
    for index, line in enumerate(lines, start=1):
        missing = [name for name in REQUIRED if not str(getattr(line, name)).strip()]
        if missing:
            problems.append(f"第 {index} 行（订单 {line.order_sn or '?'}）缺少：{', '.join(missing)}")
    return problems


def write_sheet(lines: list[ShipmentLine], target: Path, template: Path | None = None) -> Path:
    """按模板生成导入表格。必填项不全时不生成，抛出 ValueError 说明哪几行有问题。"""
    problems = validate(lines)
    if problems:
        raise ValueError("货代表格有必填项没填：\n" + "\n".join(problems))
    workbook = load_workbook(template or template_path())
    sheet = workbook.active
    for offset, line in enumerate(lines):
        for name, column in COLUMNS.items():
            sheet[f"{column}{FIRST_DATA_ROW + offset}"] = str(getattr(line, name))
    target.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(target)
    return target
