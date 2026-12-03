"""加载 profiles/<supplier_id>.json，并选择一次调研需要的档案内容。"""
import argparse
from datetime import date, datetime
from pathlib import Path
from typing import Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator

from schemas import ICP, ProductProfile, ProfileId, ProfileText, ResearchContext, SupplierProfile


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

# A supplier can approve a sentence in each correspondence language. Missing
# entries mean not provided. A pending entry stays visible only in the editor.
class PdfReference(BaseModel):
    model_config = ConfigDict(extra="forbid")
    page: int = Field(ge=1)
    original: ProfileText
    method: Literal["pdf_text", "ocr", "visual"] = "pdf_text"


class CatalogueFact(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fact_id: ProfileText
    value: ProfileText
    evidence: list[PdfReference] = Field(min_length=1)


class CatalogueModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: ProfileText
    series: ProfileText
    evidence: list[PdfReference] = Field(min_length=1)
    keywords: list[ProfileText]
    parameters: dict[ProfileText, CatalogueFact]
    brand_review: str | None = None


class ProductCatalogue(BaseModel):
    model_config = ConfigDict(extra="forbid")
    filename: ProfileText
    edition: ProfileText
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    pages: int = Field(ge=1)
    extracted_at: datetime
    category_id: ProfileId
    category: ProfileText
    category_language: ProfileText | None = None
    search_terms: dict[ProfileText, list[ProfileText]] = Field(default_factory=dict)
    search_features: dict[ProfileText, list[ProfileText]] = Field(default_factory=dict)
    models: dict[ProfileId, CatalogueModel]
    unknowns: list[ProfileText]

    @model_validator(mode="after")
    def validate_model_facts(self):
        ids = set()
        for key, model in self.models.items():
            if key != model.model.lower():
                raise ValueError("型号与档案键不符")
            for fact in model.parameters.values():
                if fact.fact_id in ids:
                    raise ValueError("产品事实 ID 重复")
                ids.add(fact.fact_id)
            refs = [*model.evidence, *(r for f in model.parameters.values() for r in f.evidence)]
            if any(r.page > self.pages for r in refs):
                raise ValueError("产品事实来源页码越界")
        return self

    def select(self, product_id, passages):
        if product_id != self.category_id:
            return self.models.get(product_id.lower())
        text = " ".join(passages).casefold()
        named = [model for key, model in self.models.items() if key in text]
        if named:
            return named[0] if len(named) == 1 else None
        scores = {key: sum(term.casefold() in text for term in model.keywords)
                  for key, model in self.models.items()}
        best = max(scores.values(), default=0)
        matches = [key for key, score in scores.items() if score == best]
        return self.models[matches[0]] if best and len(matches) == 1 else None


class MailFact(BaseModel):
    model_config = ConfigDict(extra="forbid")
    field: Literal["company", "country", "website", "sender", "signature", "product",
                   "series", "specification", "advantage", "oem_odm", "process",
                   "customization", "sample", "moq", "lead_time", "certification",
                   "brand", "business", "published_email", "published_whatsapp"]
    value: ProfileText
    product_id: ProfileId | None = None
    status: Literal["confirmed", "pending"] = "pending"
    basis: str = ""
    wording: dict[Literal["de", "fr", "en"], ProfileText] = Field(default_factory=dict)
    expires: date | None = None
    evidence: list[PdfReference] = Field(default_factory=list)

    @model_validator(mode="after")
    def confirmed_has_basis(self):
        if self.status == "confirmed" and not self.basis.strip():
            raise ValueError("请填写确认依据")
        return self


class MailProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    supplier_id: ProfileId
    test_profile: bool = False
    facts: list[MailFact] = Field(default_factory=list)
    catalogue: ProductCatalogue | None = None


PROFILE_TABLE = """CREATE TABLE IF NOT EXISTS supplier_mail_profiles (
    supplier_id TEXT PRIMARY KEY, version INTEGER NOT NULL, profile TEXT NOT NULL)"""


def read_mail_profile(db, supplier):
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='supplier_mail_profiles'").fetchone():
        row = db.execute("SELECT version,profile FROM supplier_mail_profiles WHERE supplier_id=?",
                         (supplier,)).fetchone()
        if row:
            return row[0], MailProfile.model_validate_json(row[1])
    return 0, MailProfile(supplier_id=supplier)


def save_mail_profile(db, profile, expected_version):
    db.execute(PROFILE_TABLE)
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    version, previous = read_mail_profile(db, profile.supplier_id)
    if version != expected_version:
        raise ValueError("档案已更新，请重新读取版本")
    if version and previous == profile:
        return version
    db.execute("""INSERT INTO supplier_mail_profiles VALUES(?,?,?)
                  ON CONFLICT(supplier_id) DO UPDATE SET version=excluded.version,profile=excluded.profile""",
               (profile.supplier_id, version + 1, profile.model_dump_json()))
    return version + 1


def profile_main():
    import json
    import sqlite3
    parser = argparse.ArgumentParser(description="查看或保存供应商邮件档案")
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("supplier", type=TypeAdapter(ProfileId).validate_python)
    parser.add_argument("--save", type=Path, help="UTF-8 JSON 档案")
    parser.add_argument("--from-legacy", type=Path, help="从旧调研 JSON 创建待核实档案")
    parser.add_argument("--version", type=int, help="编辑前读取的版本，新建为 0")
    args = parser.parse_args()
    with sqlite3.connect(args.db) as db:
        if args.save or args.from_legacy:
            if args.save and args.from_legacy:
                parser.error("请选择一种档案来源")
            if args.from_legacy:
                if args.version != 0:
                    parser.error("旧档案导入仅用于初次创建")
                legacy = _load_json(args.from_legacy, SupplierProfile)
                facts = [MailFact(field="company", value=legacy.supplier_name)]
                facts.extend(MailFact(field="process", value=v) for v in legacy.supply_capabilities)
                facts.extend(MailFact(field="oem_odm", value=v) for v in legacy.business_models if v in ("oem","odm"))
                for product in legacy.products:
                    values = [("product", product.name), ("series", product.category)]
                    values += [("specification", f"{k} {v}") for k,v in product.specifications.items()]
                    values += [("customization", v) for v in product.customization_capabilities]
                    facts.extend(MailFact(field=k, value=v, product_id=product.product_id) for k,v in values if v)
                profile = MailProfile(supplier_id=legacy.supplier_id, facts=facts,
                                      test_profile=legacy.supplier_id.startswith("demo-"))
            else:
                profile = _load_json(args.save, MailProfile)
            if profile.supplier_id != args.supplier or args.version is None:
                parser.error("保存需要相同供应商 ID 和 --version")
            print(save_mail_profile(db, profile, args.version))
        else:
            version, profile = read_mail_profile(db, args.supplier)
            print(json.dumps(dict(version=version, profile=profile.model_dump(mode="json")), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    profile_main()
