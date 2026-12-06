import hashlib
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import log_audit
from app.core.database import get_db
from app.core.security import require_admin
from app.models.entities import MediaAsset

router = APIRouter(
    prefix="/media",
    tags=["Media Asset Library"],
    dependencies=[Depends(require_admin)],
)

MAX_DATA_URL_CHARS = 4_500_000  # ~3.2MB image in base64


class MediaAssetCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    filename: str = Field(..., min_length=1, max_length=255)
    file_path: str = Field(..., min_length=1, max_length=MAX_DATA_URL_CHARS)
    category: str = Field(default="Cold Storage", max_length=100)
    caption: Optional[str] = Field(default=None, max_length=1000)
    media_type: str = Field(default="image", max_length=30)
    tags: Optional[str] = Field(default=None, max_length=300)
    sku: Optional[str] = Field(default=None, max_length=50)
    thumbnail_url: Optional[str] = Field(default=None, max_length=500)


class MediaAssetUpdate(BaseModel):
    title: Optional[str] = Field(default=None, max_length=200)
    category: Optional[str] = Field(default=None, max_length=100)
    caption: Optional[str] = Field(default=None, max_length=1000)
    tags: Optional[str] = Field(default=None, max_length=300)
    sku: Optional[str] = Field(default=None, max_length=50)


class MediaAssetOut(BaseModel):
    id: int
    title: str
    filename: str
    file_path: str
    category: str
    caption: Optional[str] = None
    media_type: Optional[str] = "image"
    tags: Optional[str] = None
    sku: Optional[str] = None
    file_hash: Optional[str] = None
    usage_count: Optional[int] = 0
    thumbnail_url: Optional[str] = None
    is_verified_real_shop_photo: bool

    model_config = {"from_attributes": True}


@router.get("", response_model=List[MediaAssetOut])
async def list_media_assets(db: AsyncSession = Depends(get_db)):
    """Lists all persisted depot/product media assets stored in Neon Postgres."""
    res = await db.execute(select(MediaAsset).order_by(MediaAsset.id.desc()))
    return list(res.scalars().all())


@router.post("", response_model=MediaAssetOut)
async def create_media_asset(
    payload: MediaAssetCreate,
    admin_user: str = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Persists a depot or product photo (data URI or HTTPS URL) in Neon Postgres with SHA-256 deduplication."""
    fp = payload.file_path.strip()
    if not (
        fp.startswith("https://")
        or fp.startswith("http://")
        or fp.startswith("data:image/")
    ):
        raise HTTPException(
            status_code=400,
            detail="Only HTTPS/HTTP image URLs or base64 image data URIs are supported.",
        )

    fhash = hashlib.sha256(fp.encode("utf-8")).hexdigest()
    existing = (await db.execute(select(MediaAsset).where(MediaAsset.file_hash == fhash))).scalar_one_or_none()
    if existing:
        return existing

    asset = MediaAsset(
        title=payload.title.strip(),
        filename=payload.filename.strip(),
        file_path=fp,
        category=payload.category.strip() or "Cold Storage",
        caption=(payload.caption or "").strip() or "Uploaded depot photo for Google Maps & social publishing.",
        media_type=payload.media_type.strip() or "image",
        tags=payload.tags.strip() if payload.tags else None,
        sku=payload.sku.strip() if payload.sku else None,
        thumbnail_url=payload.thumbnail_url.strip() if payload.thumbnail_url else None,
        file_hash=fhash,
        is_verified_real_shop_photo=True,
    )
    db.add(asset)
    await db.commit()
    await db.refresh(asset)
    await log_audit(db=db, action="MEDIA_ASSET_CREATED", resource_type="MEDIA", resource_id=str(asset.id), actor=admin_user, details={"title": asset.title, "category": asset.category})
    return asset


@router.patch("/{asset_id}", response_model=MediaAssetOut)
async def update_media_asset(
    asset_id: int,
    payload: MediaAssetUpdate,
    admin_user: str = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    asset = (await db.execute(select(MediaAsset).where(MediaAsset.id == asset_id))).scalar_one_or_none()
    if not asset:
        raise HTTPException(status_code=404, detail="Media asset not found")
    for k, v in payload.model_dump(exclude_unset=True).items():
        setattr(asset, k, v.strip() if isinstance(v, str) else v)
    await db.commit()
    await db.refresh(asset)
    await log_audit(db=db, action="MEDIA_ASSET_UPDATED", resource_type="MEDIA", resource_id=str(asset.id), actor=admin_user)
    return asset


@router.delete("/{asset_id}")
async def delete_media_asset(
    asset_id: int,
    admin_user: str = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Removes a persisted media asset from Neon Postgres."""
    asset = (
        await db.execute(select(MediaAsset).where(MediaAsset.id == asset_id))
    ).scalar_one_or_none()
    if not asset:
        raise HTTPException(status_code=404, detail="Media asset not found")
    title = asset.title
    await db.delete(asset)
    await db.commit()
    await log_audit(db=db, action="MEDIA_ASSET_DELETED", resource_type="MEDIA", resource_id=str(asset_id), actor=admin_user, details={"title": title})
    return {"status": "DELETED", "id": asset_id}
