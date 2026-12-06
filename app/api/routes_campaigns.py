from typing import List, Dict, Any, Optional
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from sqlalchemy.orm import selectinload
from app.core.audit import log_audit
from app.core.database import get_db
from app.core.security import require_admin
from app.models.entities import Campaign, CampaignPost, PostStatus, VerificationStatus
from app.schemas.schemas import (
    CampaignRead,
    CampaignCreate,
    CampaignPostRead,
    CampaignPostCreate,
    CampaignPostUpdate,
    PublishCycleResponse,
)
from app.services.ai_content_engine import ai_content_engine
from app.services.scheduler_service import scheduler_service

router = APIRouter(
    prefix="/campaigns",
    tags=["Campaigns & Content Studio"],
    dependencies=[Depends(require_admin)],
)

@router.get("", response_model=List[CampaignRead])
async def list_campaigns(db: AsyncSession = Depends(get_db)):
    """List all marketing campaigns with their posts."""
    stmt = select(Campaign).options(selectinload(Campaign.posts)).order_by(Campaign.id.desc())
    res = await db.execute(stmt)
    return res.scalars().all()

@router.post("", response_model=CampaignRead)
async def create_campaign(data: CampaignCreate, db: AsyncSession = Depends(get_db)):
    """Create a new campaign with draft posts."""
    new_campaign = Campaign(
        title=data.title,
        objective=data.objective,
        theme=data.theme,
        status=PostStatus.DRAFT,
        is_approved_by_user=False
    )
    db.add(new_campaign)
    await db.flush()

    for p in data.posts:
        post_obj = CampaignPost(
            campaign_id=new_campaign.id,
            headline=p.headline,
            content_english=p.content_english,
            content_telugu=p.content_telugu,
            call_to_action=p.call_to_action,
            target_product_sku=p.target_product_sku,
            media_url=p.media_url,
            status=PostStatus.DRAFT,
            verification_status=VerificationStatus.UNVERIFIED_DRAFT
        )
        db.add(post_obj)

    await db.commit()
    await db.refresh(new_campaign)
    return new_campaign

@router.post("/{campaign_id}/approve")
async def approve_and_schedule_campaign(campaign_id: int, db: AsyncSession = Depends(get_db)):
    """
    Explicit user approval of a campaign.
    Converts drafts into scheduled posts and registers them in the publishing queue.
    """
    try:
        return await scheduler_service.approve_and_schedule_campaign(db, campaign_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

@router.post("/generate-post")
async def generate_post(
    theme: str = "B2B Snacks Promotion",
    target_sku: Optional[str] = None,
    language_mode: str = "bilingual",
    db: AsyncSession = Depends(get_db)
):
    """Generates an AI post and runs deterministic validation checks."""
    return await ai_content_engine.generate_campaign_post(
        db=db,
        theme=theme,
        target_sku=target_sku,
        language_mode=language_mode
    )

@router.post("/trigger-publish-cycle", response_model=PublishCycleResponse)
async def trigger_publish_cycle(db: AsyncSession = Depends(get_db)):
    """Manually triggers a check on the publishing queue to publish ready posts."""
    return await scheduler_service.execute_publishing_cycle(db)

@router.post("/{campaign_id}/posts", response_model=CampaignPostRead)
async def add_campaign_post(
    campaign_id: int,
    data: CampaignPostCreate,
    admin_user: str = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Creates a validated draft or scheduled post inside a campaign."""
    camp = (await db.execute(select(Campaign).where(Campaign.id == campaign_id))).scalar_one_or_none()
    if not camp:
        raise HTTPException(status_code=404, detail="Campaign not found")
    report = await ai_content_engine.validate_post_content(
        db,
        {
            "headline": data.headline,
            "content_english": data.content_english,
            "content_telugu": data.content_telugu,
            "target_product_sku": data.target_product_sku,
        },
    )
    if not report["is_valid"]:
        raise HTTPException(status_code=400, detail="; ".join(report["errors"]))
    post_obj = CampaignPost(
        campaign_id=campaign_id,
        day_number=data.day_number,
        headline=data.headline.strip(),
        content_english=data.content_english.strip(),
        content_telugu=(data.content_telugu or "").strip() or None,
        call_to_action=data.call_to_action or "CALL_NOW",
        target_product_sku=data.target_product_sku,
        media_url=data.media_url,
        scheduled_for=data.scheduled_for,
        status=PostStatus.SCHEDULED if data.scheduled_for else PostStatus.DRAFT,
        verification_status=VerificationStatus.VERIFIED,
    )
    db.add(post_obj)
    await db.commit()
    await db.refresh(post_obj)
    await log_audit(db=db, action="CAMPAIGN_POST_CREATED", resource_type="CAMPAIGN_POST", resource_id=str(post_obj.id), actor=admin_user)
    return post_obj


@router.put("/posts/{post_id}", response_model=CampaignPostRead)
async def update_campaign_post(
    post_id: int,
    data: CampaignPostUpdate,
    admin_user: str = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Updates headline, copy, SKU, status, or schedule time of a campaign post after policy check."""
    post = (await db.execute(select(CampaignPost).where(CampaignPost.id == post_id))).scalar_one_or_none()
    if not post:
        raise HTTPException(status_code=404, detail="Campaign post not found")
    updates = data.model_dump(exclude_unset=True)
    candidate = {
        "headline": updates.get("headline", post.headline),
        "content_english": updates.get("content_english", post.content_english),
        "content_telugu": updates.get("content_telugu", post.content_telugu),
        "target_product_sku": updates.get("target_product_sku", post.target_product_sku),
    }
    report = await ai_content_engine.validate_post_content(db, candidate)
    if not report["is_valid"]:
        raise HTTPException(status_code=400, detail="; ".join(report["errors"]))
    for k, v in updates.items():
        setattr(post, k, v)
    post.verification_status = VerificationStatus.VERIFIED
    await db.commit()
    await db.refresh(post)
    await log_audit(db=db, action="CAMPAIGN_POST_UPDATED", resource_type="CAMPAIGN_POST", resource_id=str(post.id), actor=admin_user)
    return post


@router.delete("/posts/{post_id}")
async def delete_campaign_post(
    post_id: int,
    admin_user: str = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Deletes an unpublished or draft campaign post."""
    post = (await db.execute(select(CampaignPost).where(CampaignPost.id == post_id))).scalar_one_or_none()
    if not post:
        raise HTTPException(status_code=404, detail="Campaign post not found")
    await db.delete(post)
    await db.commit()
    await log_audit(db=db, action="CAMPAIGN_POST_DELETED", resource_type="CAMPAIGN_POST", resource_id=str(post_id), actor=admin_user)
    return {"status": "DELETED", "id": post_id}


@router.post("/posts/{post_id}/publish-now")
async def publish_post_now(post_id: int, admin_user: str = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    """
    ALGORITHMIC ENHANCEMENT 5: 1-Click Google LocalPost Publishing Engine.
    Dispatches a single approved post directly to Google Business Profile.
    """
    await scheduler_service.ensure_publishing_allowed(
        db, action_label="Google Business Profile publish", actor=admin_user, resource_type="CAMPAIGN_POST", resource_id=str(post_id)
    )
    stmt = select(CampaignPost).where(CampaignPost.id == post_id)
    res = await db.execute(stmt)
    post = res.scalar_one_or_none()
    if not post:
        raise HTTPException(status_code=404, detail="Campaign post not found.")

    summary_text = post.headline + "\n\n" + post.content_english
    if post.content_telugu:
        summary_text += "\n\n" + post.content_telugu

    payload = {
        "summary": summary_text,
        "call_to_action": post.call_to_action or "CALL_NOW",
        "cta_url": "https://wa.me/919347453135"
    }

    from app.services.gbp_service import gbp_service
    from datetime import datetime, timezone
    
    try:
        result = await gbp_service.create_local_post(None, payload, db=db)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except NotImplementedError as e:
        raise HTTPException(status_code=501, detail=str(e))

    is_live = bool(result.get("is_published_to_google") and result.get("state") == "LIVE")
    if is_live:
        post.status = PostStatus.PUBLISHED
        post.published_at = datetime.now(timezone.utc)
        post.google_post_id = result.get("name")
        await db.commit()
        msg = "Post successfully published live to Google Business Profile!"
    else:
        # Mock / simulated dry-run must never mark DB post as live-published to Google
        msg = result.get("notice") or "Dry-run completed (Demo mode — NOT published live to Google Maps)."

    return {
        "status": "SUCCESS",
        "message": msg,
        "post_id": post.id,
        "google_post_id": result.get("name"),
        "is_published_to_google": is_live
    }
