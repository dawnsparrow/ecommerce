"""商品图在库中保存相对路径，ORM 读取时提供本机绝对路径。"""
from pathlib import Path, PurePosixPath, PureWindowsPath

from sqlalchemy import String, TypeDecorator

from app import config


def _relative(value: str) -> Path:
    # 旧库的路径必须按来源系统解析。只允许配置过的旧根目录，
    # 不根据路径中碰巧出现的 data 或 products 猜测根目录。
    path_type = PureWindowsPath if PureWindowsPath(value).drive else PurePosixPath
    path = path_type(value.replace("\\", "/"))
    if ".." in path.parts or not path.name:
        raise ValueError("无效的图片路径")
    if path.anchor:
        if not path.is_absolute():
            raise ValueError("图片路径缺少绝对根目录")
        current = path_type(config.DATA_DIR.as_posix())
        if path.is_relative_to(current):
            path = path.relative_to(current)
        elif config.LEGACY_DATA_DIR:
            path = path.relative_to(path_type(config.LEGACY_DATA_DIR))
        else:
            raise ValueError("图片位于数据目录之外")
    relative = Path(*path.parts)
    if not relative.name or relative.anchor:
        raise ValueError("无效的图片相对路径")
    if not (config.DATA_DIR / relative).resolve().is_relative_to(config.DATA_DIR):
        raise ValueError("图片路径越过数据目录")
    return relative


class ProductImagePath(TypeDecorator):
    """保留原 VARCHAR(512) 列，加载历史记录时不写回数据库。"""

    impl = String(512)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return _relative(value).as_posix() if value else value

    def process_result_value(self, value, dialect):
        if not value:
            return value
        try:
            return str(config.DATA_DIR / _relative(value))
        except (OSError, ValueError, RuntimeError):
            # 旧目录未映射、链接越界等情况按图片缺失处理，其他商品仍可查看。
            return None
