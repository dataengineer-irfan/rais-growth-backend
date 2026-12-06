import json
from typing import List
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.core.database import get_db
from app.core.security import require_admin
from app.models.entities import B2BLead, CatalogSKU, CustomerEnquiry
from app.schemas.schemas import B2BLeadRead, B2BLeadCreate, B2BLeadUpdate
from app.core.audit import log_audit

router = APIRouter(prefix="/leads", tags=["B2B Lead Management"])

@router.get("", response_model=List[B2BLeadRead], dependencies=[Depends(require_admin)])
async def list_leads(db: AsyncSession = Depends(get_db)):
    """List all commercial leads."""
    stmt = select(B2BLead).order_by(B2BLead.created_at.desc())
    res = await db.execute(stmt)
    return res.scalars().all()

@router.post("", response_model=B2BLeadRead)
async def create_lead(data: B2BLeadCreate, db: AsyncSession = Depends(get_db)):
    """Add a new commercial kitchen inquiry and structured multi-SKU enquiry when items are provided."""
    from app.services.automation_engine import automation_engine, compute_lead_score

    lead_payload = data.model_dump()
    line_items = lead_payload.pop("items", None) or []
    channel = (lead_payload.pop("channel", None) or "WEBSITE").upper()

    new_lead = B2BLead(**lead_payload)
    score, segment = compute_lead_score(new_lead)
    new_lead.lead_score = score
    new_lead.segment = segment
    db.add(new_lead)
    await db.commit()
    await db.refresh(new_lead)

    if line_items:
        first_sku = str(line_items[0].get("sku") or "")[:60] or None
        first_name = str(line_items[0].get("name") or "")[:200] or None
        total_qty = sum(int(it.get("qty") or 1) for it in line_items if isinstance(it, dict))
        qty_summary = f"{total_qty} units across {len(line_items)} SKU(s)"
        if first_sku and not first_name:
            sku_obj = (await db.execute(select(CatalogSKU).where(CatalogSKU.sku == first_sku))).scalar_one_or_none()
            if sku_obj:
                first_name = sku_obj.name
        enq = CustomerEnquiry(
            lead_id=new_lead.id,
            channel=channel,
            customer_name=(new_lead.contact_person or new_lead.business_name)[:150],
            phone=new_lead.phone[:30],
            product_sku=first_sku,
            product_name=first_name or "Multi-SKU Wholesale Quote",
            quantity_text=qty_summary[:120],
            line_items_json=json.dumps(line_items),
            notes=new_lead.notes,
            status="NEW",
        )
        db.add(enq)
        await db.commit()
        await db.refresh(enq)
        await automation_engine.trigger_event(
            db=db,
            trigger_type="new_enquiry",
            payload={
                "enquiry_id": enq.id,
                "lead_id": new_lead.id,
                "customer_name": enq.customer_name,
                "phone": enq.phone,
                "product_name": enq.product_name,
            },
            idempotency_key=f"enquiry-{enq.id}",
        )

    await log_audit(
        db=db,
        action="B2B_LEAD_RECORDED",
        resource_type="LEAD",
        resource_id=str(new_lead.id),
        details={"business": new_lead.business_name, "phone": new_lead.phone, "items_count": len(line_items)}
    )
    await automation_engine.trigger_event(
        db=db,
        trigger_type="new_lead",
        payload={
            "lead_id": new_lead.id,
            "business_name": new_lead.business_name,
            "phone": new_lead.phone,
            "business_type": new_lead.business_type,
            "location": new_lead.location,
            "product_interest": new_lead.product_interest,
        },
        idempotency_key=f"lead-{new_lead.id}",
    )
    await db.refresh(new_lead)
    return new_lead

@router.put("/{lead_id}", response_model=B2BLeadRead)
async def update_lead(
    lead_id: int,
    data: B2BLeadUpdate,
    admin_user: str = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Update lead profile, status, or follow-up notes with audit logging."""
    stmt = select(B2BLead).where(B2BLead.id == lead_id)
    res = await db.execute(stmt)
    lead = res.scalar_one_or_none()
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")

    updates = data.model_dump(exclude_unset=True)
    for k, v in updates.items():
        setattr(lead, k, v)
    await db.commit()
    await db.refresh(lead)
    await log_audit(
        db=db,
        action="B2B_LEAD_UPDATED",
        resource_type="LEAD",
        resource_id=str(lead.id),
        actor=admin_user,
        details={"updated_fields": sorted(updates.keys())},
    )
    return lead


@router.delete("/{lead_id}")
async def delete_lead(
    lead_id: int,
    admin_user: str = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Deletes a B2B lead and writes an audit record."""
    lead = (await db.execute(select(B2BLead).where(B2BLead.id == lead_id))).scalar_one_or_none()
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    name = lead.business_name
    await db.delete(lead)
    await db.commit()
    await log_audit(
        db=db,
        action="B2B_LEAD_DELETED",
        resource_type="LEAD",
        resource_id=str(lead_id),
        actor=admin_user,
        details={"business_name": name},
    )
    return {"status": "DELETED", "id": lead_id}

@router.post("/{lead_id}/trigger-review-request", dependencies=[Depends(require_admin)])
async def trigger_lead_review_request(
    lead_id: int,
    admin_user: str = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """
    Automated Post-Order Review Velocity Engine (Google Prominence):
    Generates a personalized WhatsApp dispatch link containing the direct 1-click
    Google Maps review URL to accelerate verified customer reviews from commercial buyers.
    """
    from app.services.nap_citation_service import nap_citation_service

    stmt = select(B2BLead).where(B2BLead.id == lead_id)
    res = await db.execute(stmt)
    lead = res.scalar_one_or_none()
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")

    cust_name = lead.contact_person or lead.business_name or "Valued Partner"
    phone = lead.phone or "9347453135"

    dispatch_data = nap_citation_service.generate_review_request(
        customer_name=cust_name,
        phone=phone,
        order_summary=f"supplying {lead.business_name} in {lead.location or 'Rayachoty'}"
    )

    await log_audit(
        db=db,
        action="REVIEW_REQUEST_DISPATCHED",
        resource_type="LEAD",
        resource_id=str(lead.id),
        actor=admin_user,
        details={"customer": cust_name, "phone": phone}
    )

    return {
        "status": "SUCCESS",
        "lead_id": lead.id,
        "business_name": lead.business_name,
        **dispatch_data
    }
