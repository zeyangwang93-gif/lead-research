"""加载 profiles/<supplier_id>.json，并选择一次调研需要的档案内容。"""
import argparse
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel, TypeAdapter, ValidationError

from schemas import ICP, ProductProfile, ProfileId, ResearchContext, SupplierProfile


class ProfileConfigError(ValueError):
    """可直接展示给用户的档案诊断。"""


ProfileModel = TypeVar("ProfileModel", bound=BaseModel)
_FIELD_NAMES = set(ICP.model_fields) | set(SupplierProfile.model_fields) | set(ProductProfile.model_fields)
_HINTS = {
    "extra_forbidden": "移除未定义的字段",
    "missing": "补全必填字段",
    "json_invalid": "检查 JSON 语法",
    "literal_error": "检查枚举选项",
    "duplicate_business_mode": "删除重复的合作模式",
}


def _validation_message(exc: ValidationError, root: str) -> str:
    lines = []
    for error in exc.errors(include_input=False, include_context=False, include_url=False):
        # loc 也可能包含自由填写的规格键或多余字段名，只展示已知字段和数组下标。
        location = [root]
        for part in error["loc"]:
            location.append(str(part) if isinstance(part, int) or part in _FIELD_NAMES else "*")
        code = error["type"]
        hint = _HINTS.get(code, "检查此字段的类型、格式和取值约束")
        lines.append(f"{'.'.join(location)} ({code})：{hint}")
    return "\n".join(lines)


def _load_json(path: Path, model: type[ProfileModel]) -> ProfileModel:
    try:
        return model.model_validate_json(path.read_text(encoding="utf-8-sig"))
    except ValidationError as exc:
        raise ProfileConfigError(_validation_message(exc, "档案")) from None
    except UnicodeDecodeError:
        raise ProfileConfigError("档案 (invalid_encoding)：请使用 UTF-8 编码") from None
    except OSError as exc:
        raise ProfileConfigError(f"档案 ({type(exc).__name__})：检查文件路径和读取权限") from None


def load_icp(path: str) -> ICP:
    return _load_json(Path(path), ICP)


def load_context(supplier_id: str, product_id: str, mode: str | None = None,
                 directory: Path = Path("profiles")) -> ResearchContext:
    # ID 会成为路径的一部分，读取前就校验。
    try:
        TypeAdapter(ProfileId).validate_python(supplier_id)
    except ValidationError as exc:
        raise ProfileConfigError(_validation_message(exc, "supplier_id")) from None
    path = directory / f"{supplier_id}.json"
    supplier = _load_json(path, SupplierProfile)
    if supplier.supplier_id != supplier_id:
        raise ProfileConfigError("supplier_id (id_mismatch)：检查档案 ID 与文件名是否一致")
    product = next((p for p in supplier.products if p.product_id == product_id), None)
    if product is None:
        raise ProfileConfigError("--product (unknown_product)：请选择该供应商档案内的产品 ID")
    if mode is None and len(supplier.business_models) == 1:
        mode = supplier.business_models[0]
    if mode not in supplier.business_models:
        raise ProfileConfigError("--mode (invalid_mode)：请选择该供应商 business_models 中的一种模式")
    return ResearchContext(**supplier.model_dump(exclude={"products", "business_models"}),
                           product=product, mode=mode)


def add_profile_arguments(parser: argparse.ArgumentParser) -> None:
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--icp", help="旧版 ICP 文件，默认 icp.json")
    source.add_argument("--supplier", help="供应商 ID，对应 profiles/<ID>.json")
    parser.add_argument("--product", help="该供应商下的产品 ID")
    parser.add_argument("--mode", help="合作模式；仅支持一种模式的供应商可省略")


def resolve_cli_context(parser: argparse.ArgumentParser, args: argparse.Namespace) -> ICP | ResearchContext:
    if args.supplier is None and (args.product is not None or args.mode is not None):
        parser.error("--product 和 --mode 需要 --supplier")
    if args.supplier is not None and args.product is None:
        parser.error("--supplier 需要 --product")
    try:
        if args.supplier is not None:
            return load_context(args.supplier, args.product, args.mode)
        return load_icp(args.icp or "icp.json")
    except ProfileConfigError as error:
        parser.error(str(error))
