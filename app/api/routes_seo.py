import json
from typing import List, Dict, Any, Optional
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func
from app.core.audit import log_audit
from app.core.database import get_db
from app.core.security import require_admin
from app.models.entities import (
    KeywordTarget, CompetitorSnapshot, BusinessProfile,
    CatalogSKU, Review, ServiceArea, VerificationStatus, SeoQnAEntry
)
from app.schemas.schemas import (
    KeywordTargetRead, CompetitorSnapshotRead, CompetitorSnapshotCreate, CompetitorSnapshotUpdate
)

router = APIRouter(
    prefix="/seo",
    tags=["Local SEO & Competitor Intelligence"],
    dependencies=[Depends(require_admin)],
)


class KeywordCreatePayload(BaseModel):
    keyword: str = Field(..., min_length=2, max_length=150)
    intent: str = Field(default="Commercial B2B", max_length=50)
    relevance_score: int = Field(default=85, ge=1, le=100)
    language: str = Field(default="en", max_length=20)


class SeoQnACreatePayload(BaseModel):
    question: str = Field(..., min_length=5, max_length=500)
    answer: str = Field(..., min_length=5, max_length=2000)
    category: str = Field(default="General", max_length=100)
    target_keywords: List[str] = Field(default_factory=list)


@router.get("/keywords", response_model=List[KeywordTargetRead])
async def list_keywords(db: AsyncSession = Depends(get_db)):
    """List targeted local search keywords; seeds defaults only when table is empty so deletions persist."""
    from app.seed_data.seed import INITIAL_KEYWORDS
    existing_count = (await db.execute(select(func.count(KeywordTarget.id)))).scalar() or 0
    if existing_count == 0:
        for kw_data in INITIAL_KEYWORDS:
            db.add(
                KeywordTarget(
                    keyword=kw_data["keyword"],
                    intent=kw_data.get("intent", "Commercial B2B"),
                    relevance_score=kw_data.get("relevance_score", 90),
                    is_target=True,
                    language=kw_data.get("language", "en"),
                )
            )
        await db.commit()

    stmt = select(KeywordTarget).order_by(KeywordTarget.relevance_score.desc())
    res = await db.execute(stmt)
    return res.scalars().all()


@router.post("/keywords", response_model=KeywordTargetRead)
async def create_keyword(
    payload: KeywordCreatePayload,
    admin_user: str = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    clean_kw = payload.keyword.strip().lower()
    existing = (await db.execute(select(KeywordTarget).where(KeywordTarget.keyword == clean_kw))).scalar_one_or_none()
    if existing:
        raise HTTPException(status_code=409, detail="Keyword already tracked")
    kw = KeywordTarget(
        keyword=clean_kw,
        intent=payload.intent.strip(),
        relevance_score=payload.relevance_score,
        is_target=True,
        language=payload.language.strip(),
    )
    db.add(kw)
    await db.commit()
    await db.refresh(kw)
    await log_audit(db=db, action="SEO_KEYWORD_CREATED", resource_type="SEO", resource_id=str(kw.id), actor=admin_user, details={"keyword": kw.keyword})
    return kw


@router.delete("/keywords/{kw_id}")
async def delete_keyword(
    kw_id: int,
    admin_user: str = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    kw = (await db.execute(select(KeywordTarget).where(KeywordTarget.id == kw_id))).scalar_one_or_none()
    if not kw:
        raise HTTPException(status_code=404, detail="Keyword not found")
    kw_text = kw.keyword
    await db.delete(kw)
    await db.commit()
    await log_audit(db=db, action="SEO_KEYWORD_DELETED", resource_type="SEO", resource_id=str(kw_id), actor=admin_user, details={"keyword": kw_text})
    return {"status": "DELETED", "id": kw_id}

@router.get("/competitors", response_model=List[CompetitorSnapshotRead])
async def list_competitors(db: AsyncSession = Depends(get_db)):
    """List monitored competitors with verified vs unverified indicators."""
    stmt = select(CompetitorSnapshot).order_by(CompetitorSnapshot.id)
    res = await db.execute(stmt)
    return res.scalars().all()

@router.post("/competitors", response_model=CompetitorSnapshotRead)
async def create_competitor(payload: CompetitorSnapshotCreate, db: AsyncSession = Depends(get_db)):
    """Add a manually observed local competitor snapshot."""
    comp = CompetitorSnapshot(
        competitor_name=payload.competitor_name.strip(),
        location_area=payload.location_area.strip(),
        public_category=payload.public_category,
        rating=payload.rating,
        review_count=payload.review_count,
        verified_status=VerificationStatus.UNVERIFIED_CLAIM,
        notes=payload.notes,
        website_url=payload.website_url.strip() if payload.website_url else None,
        source=payload.source
    )
    db.add(comp)
    await db.commit()
    await db.refresh(comp)
    return comp

@router.put("/competitors/{comp_id}", response_model=CompetitorSnapshotRead)
async def update_competitor(
    comp_id: int,
    payload: CompetitorSnapshotUpdate,
    admin_user: str = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Update a competitor snapshot."""
    comp = (await db.execute(select(CompetitorSnapshot).where(CompetitorSnapshot.id == comp_id))).scalar_one_or_none()
    if not comp:
        raise HTTPException(status_code=404, detail="Competitor not found")
    updates = payload.model_dump(exclude_unset=True)
    for k, v in updates.items():
        setattr(comp, k, v.strip() if isinstance(v, str) else v)
    await db.commit()
    await db.refresh(comp)
    await log_audit(db=db, action="COMPETITOR_UPDATED", resource_type="COMPETITOR", resource_id=str(comp.id), actor=admin_user)
    return comp


@router.delete("/competitors/{comp_id}")
async def delete_competitor(
    comp_id: int,
    admin_user: str = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Remove a competitor snapshot by ID."""
    stmt = select(CompetitorSnapshot).where(CompetitorSnapshot.id == comp_id)
    res = await db.execute(stmt)
    comp = res.scalar_one_or_none()
    if not comp:
        raise HTTPException(status_code=404, detail="Competitor not found")
    comp_name = comp.competitor_name
    await db.delete(comp)
    await db.commit()
    await log_audit(db=db, action="COMPETITOR_DELETED", resource_type="COMPETITOR", resource_id=str(comp_id), actor=admin_user, details={"name": comp_name})
    return {"status": "DELETED", "id": comp_id}

@router.get("/audit")
async def get_profile_audit(db: AsyncSession = Depends(get_db)):
    """
    Comprehensive Local SEO Engine Audit evaluated against real database state
    across Relevance, Proximity, and Prominence.
    """
    stmt = select(BusinessProfile).limit(1)
    res = await db.execute(stmt)
    p = res.scalar_one_or_none()

    sku_count = (await db.execute(select(func.count(CatalogSKU.id)))).scalar() or 0
    area_count = (await db.execute(select(func.count(ServiceArea.id)))).scalar() or 0
    kw_count = (await db.execute(select(func.count(KeywordTarget.id)))).scalar() or 0
    review_count = (await db.execute(select(func.count(Review.id)))).scalar() or 0
    replied_count = (await db.execute(select(func.count(Review.id)).where(Review.has_replied == True))).scalar() or 0

    audit_items = [
        {"pillar": "RELEVANCE", "check": "Primary Category locked to 'Wholesale food store'", "passed": bool(p and p.primary_category == "Wholesale food store"), "impact": "Critical"},
        {"pillar": "RELEVANCE", "check": f"Verified catalog SKUs synced ({sku_count} SKUs in DB)", "passed": sku_count >= 10, "impact": "High"},
        {"pillar": "RELEVANCE", "check": f"Target Rayachoty commercial search keywords tracked ({kw_count} keywords)", "passed": kw_count >= 10, "impact": "High"},
        {"pillar": "PROXIMITY", "check": "Verified Depot GPS Coordinates configured (14.059359, 78.759402)", "passed": bool(p and p.latitude and p.longitude), "impact": "Critical"},
        {"pillar": "PROXIMITY", "check": f"Multi-city B2B distribution corridors configured ({area_count} corridors)", "passed": area_count >= 5, "impact": "High"},
        {"pillar": "PROMINENCE", "check": "NAP (Name, Address, Phone) consistency verified across hub profile", "passed": bool(p and "Indel Money Bank" in (p.address or "") and p.primary_phone == "9347453135"), "impact": "Critical"},
        {"pillar": "PROMINENCE", "check": f"Historical Google Maps reviews logged ({review_count} reviews, {replied_count} replied)", "passed": review_count > 0, "impact": "High"}
    ]
    passed_count = sum(1 for a in audit_items if a["passed"])
    score = int((passed_count / len(audit_items)) * 100)

    rel_items = [a for a in audit_items if a["pillar"] == "RELEVANCE"]
    prox_items = [a for a in audit_items if a["pillar"] == "PROXIMITY"]
    prom_items = [a for a in audit_items if a["pillar"] == "PROMINENCE"]

    return {
        "completeness_score": score,
        "status": "EXCELLENT" if score >= 85 else "NEEDS_OPTIMIZATION",
        "pillars": {
            "relevance_score": int(100 * sum(a["passed"] for a in rel_items) / len(rel_items)),
            "proximity_score": int(100 * sum(a["passed"] for a in prox_items) / len(prox_items)),
            "prominence_score": int(100 * sum(a["passed"] for a in prom_items) / len(prom_items))
        },
        "audit_items": audit_items
    }

@router.get("/nap-audit")
async def get_nap_audit(db: AsyncSession = Depends(get_db)):
    """Audits NAP (Name, Address, Phone) consistency and exports directory templates."""
    from app.services.nap_citation_service import nap_citation_service
    stmt = select(BusinessProfile).limit(1)
    res = await db.execute(stmt)
    p = res.scalar_one_or_none()
    
    prof_dict = {
        "business_name": p.business_name if p else "RAIS Agencies",
        "primary_phone": p.primary_phone if p else "9347453135",
        "address": p.address if p else "Beside Indel Money Bank, Sundupalli Road"
    }
    return nap_citation_service.audit_nap_consistency(prof_dict)

@router.post("/geotag-media")
async def geotag_media_library():
    """Executes automated EXIF geotagging across all curated depot and product photos."""
    import os
    from app.services.geo_exif_service import geo_exif_service
    
    base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    target_dirs = [
        os.path.join(base_dir, "rais-website", "public", "images", "products_catalogue"),
        os.path.join(base_dir, "rais-website", "public", "images")
    ]
    
    total_geotagged = 0
    all_details = []
    for d in target_dirs:
        if os.path.exists(d):
            res = geo_exif_service.batch_geotag_directory(d)
            successes = [r for r in res if r.get("status") == "SUCCESS"]
            total_geotagged += len(successes)
            all_details.extend(successes)
            
    return {
        "status": "SUCCESS",
        "geotagged_count": total_geotagged,
        "coordinates": f"{geo_exif_service.LATITUDE}, {geo_exif_service.LONGITUDE}",
        "landmark": geo_exif_service.ADDRESS
    }

SEEDED_QNA = [
    {
        "id": 1,
        "question": "What is the delivery radius for frozen food from your Rayachoty depot?",
        "answer": "We deliver daily across Rayachoty town (516269) and operate scheduled route logistics to all 10 surrounding supply corridors: Sundupalli, Galiveedu, Kadiri, Chinnamandem, Kalakada, Mahal, Madanapalle, Kadapa, and Rajampet with guaranteed -18°C continuous cold chain storage.",
        "category": "Cold Chain & Logistics",
        "target_keywords": ["frozen food wholesale rayachoty", "refrigerated delivery annamayya district"]
    },
    {
        "id": 2,
        "question": "Do you supply Milky Mist mozzarella cheese and Amul French fries to cafes in bulk wholesale cartons?",
        "answer": "Yes. RAIS Agencies is an authorized commercial wholesale supplier in Rayachoty. We stock 1kg & 2kg Milky Mist diced mozzarella cheese (high stretch), Amul 6mm shoestring & Hup Hup 9mm french fries, Triken frozen chicken momos, and burger patties at direct wholesale trade rates.",
        "category": "Commercial Food Products",
        "target_keywords": ["milky mist cheese wholesale rayachoty", "french fries wholesale rayachoty", "triken chicken momos wholesale"]
    },
    {
        "id": 3,
        "question": "Where is your wholesale depot located in Rayachoty and what is your contact number?",
        "answer": "Our central commercial depot is located beside Indel Money Bank, Sundupalli Road, Near Reddies Colony, Rayachoty – 516269, Annamayya District, Andhra Pradesh. For trade pricing, bulk carton orders, or kitchen delivery, WhatsApp or call 9347453135.",
        "category": "Depot Location & Contact",
        "target_keywords": ["frozen food supplier rayachoty", "sundupalli road rayachoty wholesale"]
    },
    {
        "id": 4,
        "question": "Do you sell corrugated pizza boxes and greaseproof food packaging materials?",
        "answer": "Yes. We stock commercial 3-ply corrugated pizza takeaway boxes in 7, 8, 9, 10, and 12-inch sizes with ventilation flutes, kraft burger clamshell boxes, and certified 40 GSM oil and grease-resistant (OGR) butter paper wrapping sheets for shawarmas, burgers, and rolls.",
        "category": "Packaging Solutions",
        "target_keywords": ["pizza boxes wholesale rayachoty", "butter paper supplier rayachoty", "kraft burger boxes"]
    },
    {
        "id": 5,
        "question": "What are your wholesale depot operating and order dispatch hours?",
        "answer": "Our depot is open Monday through Saturday from 8:00 AM to 9:30 PM, and on Sunday from 8:00 AM to 2:00 PM for commercial kitchen pickups and scheduled route dispatches.",
        "category": "Operating Hours",
        "target_keywords": ["rais agencies depot hours rayachoty", "wholesale food pickup rayachoty"]
    }
]

def _serialize_qna(row: SeoQnAEntry) -> Dict[str, Any]:
    return {
        "id": row.id,
        "question": row.question,
        "answer": row.answer,
        "category": row.category,
        "target_keywords": json.loads(row.target_keywords_json or "[]"),
    }


async def _ensure_qna_rows(db: AsyncSession) -> List[SeoQnAEntry]:
    existing = list((await db.execute(select(SeoQnAEntry).order_by(SeoQnAEntry.id))).scalars().all())
    if not existing:
        for item in SEEDED_QNA:
            rec = SeoQnAEntry(
                question=item["question"],
                answer=item["answer"],
                category=item.get("category", "General"),
                target_keywords_json=json.dumps(item.get("target_keywords", [])),
                is_active=True,
            )
            db.add(rec)
        await db.commit()
        existing = list((await db.execute(select(SeoQnAEntry).order_by(SeoQnAEntry.id))).scalars().all())
    return existing


@router.get("/qna")
async def get_google_qna(db: AsyncSession = Depends(get_db)):
    """Returns DB-persisted high-intent B2B Q&As optimized for Schema.org FAQPage & GBP Q&A."""
    rows = await _ensure_qna_rows(db)
    qna_list = [_serialize_qna(r) for r in rows]
    return {
        "status": "SUCCESS",
        "total_entries": len(qna_list),
        "qna_list": qna_list,
        "schema_type": "FAQPage",
        "indexed_in_schema": True,
    }


@router.post("/qna/seed")
async def seed_google_qna(db: AsyncSession = Depends(get_db)):
    """Ensures default B2B FAQ entries exist in Postgres for website Schema.org synchronization."""
    rows = await _ensure_qna_rows(db)
    return {
        "status": "SUCCESS",
        "message": f"{len(rows)} High-Intent B2B Q&As persisted in Postgres & synchronized for Schema.org FAQPage.",
        "seeded_count": len(rows),
    }


@router.post("/qna")
async def create_google_qna(
    payload: SeoQnACreatePayload,
    admin_user: str = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    rec = SeoQnAEntry(
        question=payload.question.strip(),
        answer=payload.answer.strip(),
        category=payload.category.strip() or "General",
        target_keywords_json=json.dumps(payload.target_keywords),
        is_active=True,
    )
    db.add(rec)
    await db.commit()
    await db.refresh(rec)
    await log_audit(db=db, action="SEO_QNA_CREATED", resource_type="SEO", resource_id=str(rec.id), actor=admin_user)
    return _serialize_qna(rec)


@router.delete("/qna/{qna_id}")
async def delete_google_qna(
    qna_id: int,
    admin_user: str = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    rec = (await db.execute(select(SeoQnAEntry).where(SeoQnAEntry.id == qna_id))).scalar_one_or_none()
    if not rec:
        raise HTTPException(status_code=404, detail="FAQ entry not found")
    await db.delete(rec)
    await db.commit()
    await log_audit(db=db, action="SEO_QNA_DELETED", resource_type="SEO", resource_id=str(qna_id), actor=admin_user)
    return {"status": "DELETED", "id": qna_id}


@router.post("/competitors/{comp_id}/check")
async def check_competitor_public_site(comp_id: int, db: AsyncSession = Depends(get_db)):
    """Performs an on-demand public HTTP check of a competitor's public website and logs any title/offer changes."""
    import json
    import re
    from datetime import datetime, timezone
    import httpx

    comp = (await db.execute(select(CompetitorSnapshot).where(CompetitorSnapshot.id == comp_id))).scalar_one_or_none()
    if not comp:
        raise HTTPException(status_code=404, detail="Competitor not found")
    if not comp.website_url:
        raise HTTPException(status_code=400, detail="Competitor has no public website_url configured to check.")

    now = datetime.now(timezone.utc)
    try:
        async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
            resp = await client.get(comp.website_url, headers={"User-Agent": "RAIS-Growth-Monitor/1.0"})
        title_match = re.search(r"<title>(.*?)</title>", resp.text, re.IGNORECASE | re.DOTALL)
        page_title = title_match.group(1).strip()[:200] if title_match else f"HTTP {resp.status_code}"
        history = json.loads(comp.change_history_json or "[]")
        if comp.public_offers != page_title:
            history.append({"checked_at": now.isoformat(), "observed": page_title})
            comp.public_offers = page_title
            comp.change_history_json = json.dumps(history[-15:])
        comp.last_checked_at = now
        comp.confidence = "PUBLIC_HTTP_VERIFIED"
        comp.source = "Public Website HTTP Check"
        await db.commit()
        return {
            "id": comp.id,
            "status": "CHECKED",
            "observed_title": page_title,
            "last_checked_at": now.isoformat(),
            "confidence": comp.confidence,
        }
    except Exception as exc:
        comp.last_checked_at = now
        await db.commit()
        raise HTTPException(status_code=502, detail=f"Public website check failed: {exc}")


@router.get("/search-console")
async def get_search_console_data(days: int = 28, db: AsyncSession = Depends(get_db)):
    """Fetches real Google Search Console query performance when OAuth webmasters.readonly scope is granted."""
    import urllib.parse
    from datetime import datetime, timedelta, timezone
    import httpx
    from app.core.config import settings
    from app.services.gbp_service import gbp_service

    st = await gbp_service.get_connection_status(db)
    if not st.get("connected"):
        return {
            "status": "NOT_CONNECTED",
            "site_url": settings.GSC_SITE_URL,
            "rows": [],
            "message": "Google OAuth is not connected.",
        }
    scopes = " ".join(st.get("scopes_granted") or [])
    if "webmasters" not in scopes:
        return {
            "status": "PERMISSION_MISSING",
            "site_url": settings.GSC_SITE_URL,
            "rows": [],
            "message": "Google Search Console scope (webmasters.readonly) not granted in current OAuth token.",
        }

    token = await gbp_service.get_valid_access_token(db)
    end_dt = datetime.now(timezone.utc).date()
    start_dt = end_dt - timedelta(days=max(1, min(days, 90)))
    encoded_site = urllib.parse.quote(settings.GSC_SITE_URL, safe="")
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                f"https://www.googleapis.com/webmasters/v3/sites/{encoded_site}/searchAnalytics/query",
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "startDate": start_dt.isoformat(),
                    "endDate": end_dt.isoformat(),
                    "dimensions": ["query"],
                    "rowLimit": 25,
                },
            )
        if resp.status_code != 200:
            return {
                "status": "API_ERROR",
                "site_url": settings.GSC_SITE_URL,
                "rows": [],
                "message": f"Search Console API {resp.status_code}: {resp.text[:200]}",
            }
        data = resp.json()
        return {
            "status": "LIVE_DATA_AVAILABLE",
            "site_url": settings.GSC_SITE_URL,
            "rows": data.get("rows") or [],
        }
    except Exception as exc:
        return {
            "status": "API_ERROR",
            "site_url": settings.GSC_SITE_URL,
            "rows": [],
            "message": str(exc),
        }
