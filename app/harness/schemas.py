"""外部 harness 提交决策时使用的请求结构。"""
from __future__ import annotations

from pydantic import BaseModel, Field


class CopySubmitIn(BaseModel):
    title: str
    description: str
    color_names: dict[str, str] = Field(default_factory=dict)
    size_names: dict[str, str] = Field(default_factory=dict)
    note: str = ""


class ImageDecisionIn(BaseModel):
    id: int
    screen: dict | None = None
    captions: dict[str, str] | None = None
    lines: list[dict] | None = None
    action: str | None = None
    mode: str | None = None


class ImagesSubmitIn(BaseModel):
    images: list[ImageDecisionIn] = Field(default_factory=list)
    note: str = ""
    batch_limit: int | None = Field(default=None, ge=1)


class ListingSubmitIn(BaseModel):
    cid: int
    attributes: dict = Field(default_factory=dict)
    note: str = ""


class SelectionSubmitIn(BaseModel):
    picks: list[dict] = Field(default_factory=list)
    summary: str = ""
    note: str = ""


class GeneralSubmitIn(BaseModel):
    deliverable: str = Field(min_length=1)
    note: str = ""
