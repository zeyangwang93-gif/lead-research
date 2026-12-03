"""Persist the exact query and its generation inputs before issuing requests."""
import json
from discover import Query
from market_rules import LANGUAGES


def for_wave(db, batch, wave, ctx, initial, report):
    old = db.execute("SELECT plan FROM campaign_waves WHERE batch=? AND wave=?", (batch, wave)).fetchone()
    if old:
        return [Query.model_validate(q) for q in json.loads(old[0])]
    gap = "official_contacts" if report["related_count"] > report["public_email_count"] else "product_sellers"
    target, limits = db.execute("SELECT target,limits FROM outreach_batches WHERE id=?", (batch,)).fetchone()
    basis = dict(supplier=ctx.supplier_id, product=ctx.product.product_id, roles=ctx.target_customer_types,
                 market=ctx.target_markets, gap=gap, remaining=report["remaining"], target=target,
                 limits=json.loads(limits), queries=[])
    plan = []
    for q in initial:
        inputs = dict(q.basis, base_query=q.query, market=q.target_market, language=q.language)
        query = q
        if wave:
            local = LANGUAGES.get(q.language, {})
            angles = inputs.get("angles") or local.get("angles") or [q.angle]
            angle = angles[(wave - 1) % len(angles)]
            clues = (inputs.get("models") if wave == 1 else inputs.get("features")) or []
            alternatives = [angle]
            if clues and clues[0].casefold() not in q.query.casefold():
                alternatives.append(clues[0])
            contact = inputs.get("contact", local.get("contact"))
            if gap == "official_contacts" and contact:
                alternatives.append(contact)
            inputs["expansion_terms"] = alternatives
            query = q.model_copy(update={"query": f"{q.query} ({' OR '.join(alternatives)})", "angle": angle})
        basis["queries"].append(inputs)
        plan.append(query)
    db.execute("INSERT INTO campaign_waves VALUES(?,?,?,?)", (batch, wave,
               json.dumps([q.model_dump() for q in plan], ensure_ascii=False), json.dumps(basis, ensure_ascii=False)))
    db.execute("UPDATE search_campaigns SET expansion_rounds_used=max(expansion_rounds_used,?) WHERE batch=?", (wave,batch))
    return plan
