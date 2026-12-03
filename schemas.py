from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, field_validator
from pydantic_core import PydanticCustomError

from sources import SourceSnapshot

BusinessType = Literal[
    "importer", "distributor", "wholesaler", "retailer", "brand",
    "manufacturer", "service", "other", "unknown",
]


class ICP(BaseModel):
    """理想客户画像：由使用者（外贸企业）填写。"""
    our_products: str
    target_markets: list[str]
    target_customer_types: list[str]
    exclude: list[str] = []
    product_keywords: list[str] = []


def _check_profile_id(value: str) -> str:
    if value in {"con", "prn", "aux", "nul"} or (
        len(value) == 4 and value[:3] in {"com", "lpt"} and value[3].isdigit()
    ):
        raise ValueError("档案 ID 不能使用系统保留文件名")
    return value


ProfileId = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$"), AfterValidator(_check_profile_id)]
ProfileText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
BusinessMode = Literal["oem", "odm", "wholesale", "brand_distribution"]


class ProductProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product_id: ProfileId
    name: ProfileText
    category: ProfileText | None = None
    keywords: list[ProfileText] = Field(default_factory=list)
    specifications: dict[ProfileText, ProfileText] = Field(default_factory=dict)
    aliases: list[ProfileText] = Field(default_factory=list)
    category_aliases: list[ProfileText] = Field(default_factory=list)
    # Explicit out-of-series qualifiers in the same product phrase (e.g. a different application).
    series_exclusions: list[ProfileText] = Field(default_factory=list)
    customization_capabilities: list[ProfileText] = Field(default_factory=list)


class _SupplierDetails(BaseModel):
    model_config = ConfigDict(extra="forbid")

    supplier_id: ProfileId
    supplier_name: ProfileText
    supply_capabilities: list[ProfileText] = Field(default_factory=list)
    target_markets: list[ProfileText] = Field(min_length=1)
    target_customer_types: list[ProfileText] = Field(min_length=1)
    exclusions: list[ProfileText] = Field(default_factory=list)


class SupplierProfile(_SupplierDetails):
    business_models: list[BusinessMode] = Field(min_length=1)
    products: list[ProductProfile] = Field(min_length=1)

    @field_validator("business_models")
    @classmethod
    def unique_business_modes(cls, modes: list[BusinessMode]) -> list[BusinessMode]:
        if len(modes) != len(set(modes)):
            raise PydanticCustomError("duplicate_business_mode", "合作模式必须唯一")
        return modes

    @field_validator("products")
    @classmethod
    def unique_product_ids(cls, products: list[ProductProfile]) -> list[ProductProfile]:
        if len({p.product_id for p in products}) != len(products):
            raise ValueError("同一供应商的 product_id 必须唯一")
        return products


class ResearchContext(_SupplierDetails):
    """本次研究使用的档案快照，仅包含选中的产品及模式。"""
    product: ProductProfile
    mode: BusinessMode


class Evidence(BaseModel):
    claim: str = Field(description="这条证据支持的判断，简体中文")
    source_url: str = Field(description="原文所在页面的 URL，必须是提供的页面之一")
    quote: str = Field(description="网页原文片段，逐字摘录，不超过 30 个词")


class CompanyDraft(BaseModel):
    """LLM 输出的结构。联系邮箱不让模型生成，由正则从网页提取，避免编造。"""
    company_name: str | None
    country: str | None
    business_type: BusinessType
    main_products: list[str]
    imports_from_abroad: bool | None = Field(description="有直接证据才填 true/false，否则 null")
    risks: list[str] = Field(description="不确定因素或不匹配的信号")
    evidence: list[Evidence]



class CompanyProfile(CompanyDraft):
    """Historical reports can be deserialized. New runs publish a descriptive draft only."""
    match_score: int | None = Field(default=None, ge=0, le=100)
    confidence: Literal["high", "medium", "low"] | None = None
    match_reasons: list[str] = Field(default_factory=list)


class EvidenceCheck(BaseModel):
    total: int = 0
    bad_url: int = 0          # 引用了未抓取的页面，已删除
    quote_not_found: int = 0  # 引文在原网页中找不到，已删除


class ResearchResult(BaseModel):
    url: str
    # 旧版结果缺少这些字段，仍可反序列化。
    supplier_id: str | None = None
    product_id: str | None = None
    run_id: str | None = None
    context: ResearchContext | ICP | None = None
    profile: CompanyProfile | None = None
    contact_emails: list[str] = []
    pages_fetched: list[str] = []
    page_sources: list[SourceSnapshot] = Field(default_factory=list)
    recommendation_status: Literal["requires_review"] = "requires_review"
    fetch_errors: list[str] = []
    evidence_check: EvidenceCheck | None = None
    error: str | None = None
    model: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    llm_attempts: int = 0  # 模型调用次数，0 表示没调用过
    unknown_usage_attempts: int = 0  # 有未报告用量的调用时，tokens 和 cost 仅包含已知部分
    cost: float | None = None
    latency_s: float = 0.0
