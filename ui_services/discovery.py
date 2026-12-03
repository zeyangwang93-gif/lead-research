import json

from discover import Query
from market_rules import LANGUAGES, MARKETS as MARKET_RULES, RESOURCES, ROLES, market_ids
from profiles import read_mail_profile
from schemas import ProductProfile, ResearchContext
from .email_search import discover_leads

MARKETS = [market["label"] for market in MARKET_RULES.values()]
CATEGORY_TERMS = json.loads((RESOURCES / "category_terms.json").read_text("utf8"))


def context_for(ws, supplier, country, role, product_id=None):
    countries = [country] if isinstance(country, str) else list(country or [])
    if not countries or any(not market_ids([name]) for name in countries):
        raise ValueError("请选择已配置搜索语言和主体规则的目标国家")
    if role not in ROLES:
        raise ValueError("请选择已配置本地经营用语的客户类型")
    with ws.connect() as db:
        version, profile = read_mail_profile(db, supplier)
    cat = profile.catalogue
    if not cat:
        raise ValueError("当前供应商没有可用于搜索的结构化产品目录")
    models = list(cat.models.values())
    if product_id and product_id != cat.category_id:
        if product_id not in cat.models:
            raise ValueError("所选产品不在当前供应商目录中")
        models = [cat.models[product_id]]
    selected_model = models[0] if product_id and product_id != cat.category_id else None
    specs = {key: fact.value for key, fact in selected_model.parameters.items()} if selected_model else {}
    selected = ROLES[role]
    company = next((f.value for f in profile.facts if f.field == "company" and f.status == "confirmed"), supplier)
    markets = []
    groups = []
    aliases = []
    features = list(dict.fromkeys(word for model in models for word in model.keywords))
    for code in market_ids(countries):
        market = MARKET_RULES[code]
        language = market["language"]
        markets.append(market["name"])
        terms = (cat.search_terms.get(language)
                 or ([cat.category] if cat.category_language == language else [])
                 or CATEGORY_TERMS.get(cat.category_id, {}).get(language))
        if not terms:
            raise ValueError(f"请在产品目录 search_terms.{language} 中填写 {market['name']} 的产品搜索词")
        aliases.extend(terms)
        local = LANGUAGES[language]
        buyer = " OR ".join(local["roles"][key] for key in selected["terms"])
        buyer_query = f"({buyer})" if len(selected["terms"]) > 1 else buyer
        translations = CATEGORY_TERMS.get(cat.category_id, {}).get("feature_terms", {}).get(language, {})
        translated = [translations[word] for word in features if word in translations]
        localized_features = cat.search_features.get(language, translated or (features if language == "en" else []))
        basis = dict(profile_version=version, category=cat.category_id, market_id=code, role=role,
                     local_role=buyer, models=[m.model for m in models], features=localized_features,
                     specifications=specs, catalogue_keywords=features, angles=local["angles"], contact=local["contact"])
        model_term = selected_model.model if selected_model else ""
        groups.append([Query(query=" ".join(filter(None, (term, model_term, buyer_query, market["name"]))),
                             language=language, angle=role, target_market=market["name"],
                             basis=dict(basis, product_term=term)) for term in dict.fromkeys(terms)])
    product = ProductProfile(product_id=product_id or cat.category_id,
                             name=selected_model.model if selected_model else cat.category, category=cat.category,
                             specifications=specs, aliases=[] if selected_model else list(dict.fromkeys(aliases)),
                             category_aliases=list(dict.fromkeys(aliases)) if selected_model else [],
                             keywords=[m.model for m in models])
    context = ResearchContext(supplier_id=supplier, supplier_name=company, product=product, mode=selected["mode"],
                              target_markets=markets, target_customer_types=selected["screen"])
    # Interleave countries so a tight call budget reaches different markets first.
    plan = [group[i] for i in range(max(map(len, groups))) for group in groups if i < len(group)]
    return context, plan
