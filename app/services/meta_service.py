import asyncio
from datetime import datetime, timezone
import hashlib
import hmac
import re
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional

import httpx
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.security import decrypt_token, encrypt_token
from app.models.entities import MetaConnection, YouTubeDriveSetting
from app.services.video_ai_service import build_default_first_comment


class MetaService:
    """Service for verifying Meta Page Access Tokens and publishing Drive videos to Instagram Reels & Facebook Pages."""

    GRAPH_BASE = "https://graph.facebook.com/v21.0"
    GRAPH_VIDEO_BASE = "https://graph-video.facebook.com/v21.0"

    @classmethod
    def _signing_secret(cls) -> bytes:
        return (settings.SECRET_KEY or "rais-meta-stream-key").encode("utf-8")

    @classmethod
    def sign_media_url(cls, drive_file_id: str, exp_seconds: int = 900, base_url: Optional[str] = None) -> str:
        exp = int(time.time()) + exp_seconds
        payload = f"{drive_file_id}:{exp}".encode("utf-8")
        sig = hmac.new(cls._signing_secret(), payload, hashlib.sha256).hexdigest()
        root = (base_url or settings.BACKEND_PUBLIC_URL or "").rstrip("/")
        return f"{root}{settings.API_V1_STR}/meta/media-stream/{drive_file_id}?exp={exp}&sig={sig}"

    @classmethod
    def verify_media_signature(cls, drive_file_id: str, exp: int, sig: str) -> bool:
        if not drive_file_id or not sig or exp < int(time.time()):
            return False
        payload = f"{drive_file_id}:{exp}".encode("utf-8")
        expected = hmac.new(cls._signing_secret(), payload, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, sig)

    @classmethod
    async def get_credentials(cls, db: AsyncSession) -> Optional[Dict[str, Any]]:
        res = await db.execute(
            select(MetaConnection)
            .where(MetaConnection.is_connected == True)
            .order_by(MetaConnection.id.desc())
        )
        conn = res.scalars().first()
        if conn and conn.encrypted_page_token:
            token = decrypt_token(conn.encrypted_page_token)
            if token:
                return {
                    "access_token": token,
                    "page_id": conn.page_id,
                    "page_name": conn.page_name,
                    "ig_user_id": conn.ig_user_id,
                    "ig_username": conn.ig_username,
                    "source": "database",
                    "token_verified_at": conn.token_verified_at,
                }

        if settings.META_PAGE_ACCESS_TOKEN:
            return {
                "access_token": settings.META_PAGE_ACCESS_TOKEN,
                "page_id": settings.META_PAGE_ID or None,
                "page_name": None,
                "ig_user_id": settings.META_IG_USER_ID or None,
                "ig_username": None,
                "source": "env",
                "token_verified_at": None,
            }

        return None

    @classmethod
    async def get_status(cls, db: AsyncSession) -> Dict[str, Any]:
        creds = await cls.get_credentials(db)
        if not creds or not creds.get("access_token"):
            return {
                "status": "NOT_CONNECTED",
                "connected": False,
                "page_id": None,
                "page_name": None,
                "ig_user_id": None,
                "ig_username": None,
                "source": "none",
                "message": "Meta Page Access Token is not configured yet. Connect your linked Facebook Page & Instagram Business Account.",
                "token_verified_at": None,
            }

        ig_label = f" (@{creds['ig_username']})" if creds.get("ig_username") else ""
        page_label = creds.get("page_name") or creds.get("page_id") or "Facebook Page"
        return {
            "status": "CONNECTED",
            "connected": True,
            "page_id": creds.get("page_id"),
            "page_name": creds.get("page_name"),
            "ig_user_id": creds.get("ig_user_id"),
            "ig_username": creds.get("ig_username"),
            "source": creds.get("source", "database"),
            "message": f"Connected to {page_label}{ig_label} via {creds.get('source', 'database')} token.",
            "token_verified_at": creds.get("token_verified_at"),
        }

    @classmethod
    def _extract_graph_error(cls, resp: httpx.Response) -> str:
        try:
            body = resp.json()
            err = body.get("error") or {}
            return err.get("message") or resp.text[:300]
        except Exception:
            return resp.text[:300]

    @classmethod
    async def _discover_connection_details(
        cls,
        client: httpx.AsyncClient,
        token: str,
        preferred_page_id: Optional[str],
        preferred_ig_id: Optional[str],
    ) -> Dict[str, Optional[str]]:
        resolved_token = token
        resolved_page_id: Optional[str] = preferred_page_id
        resolved_page_name: Optional[str] = None
        resolved_ig_id: Optional[str] = preferred_ig_id
        resolved_ig_username: Optional[str] = None
        last_error = ""

        # 1. Try User/System-User /me/accounts (lists Pages & linked Instagram Business Accounts)
        acct_resp = await client.get(
            f"{cls.GRAPH_BASE}/me/accounts",
            params={
                "fields": "id,name,access_token,instagram_business_account{id,username}",
                "access_token": token,
            },
        )
        if acct_resp.status_code == 200:
            pages = acct_resp.json().get("data") or []
            if pages:
                selected = None
                if preferred_page_id:
                    selected = next((p for p in pages if p.get("id") == preferred_page_id), None)
                if not selected:
                    selected = next((p for p in pages if p.get("instagram_business_account")), pages[0])

                resolved_token = selected.get("access_token") or token
                resolved_page_id = selected.get("id") or resolved_page_id
                resolved_page_name = selected.get("name")
                ig_obj = selected.get("instagram_business_account") or {}
                resolved_ig_id = preferred_ig_id or ig_obj.get("id")
                resolved_ig_username = ig_obj.get("username")
        else:
            last_error = cls._extract_graph_error(acct_resp)

        # 2. If not resolved via /me/accounts, treat token as a Page Access Token via /me
        if not resolved_page_id or (not resolved_ig_id and not resolved_page_name):
            me_resp = await client.get(
                f"{cls.GRAPH_BASE}/me",
                params={
                    "fields": "id,name,instagram_business_account{id,username}",
                    "access_token": resolved_token,
                },
            )
            if me_resp.status_code == 200:
                me_data = me_resp.json()
                resolved_page_id = resolved_page_id or me_data.get("id")
                resolved_page_name = resolved_page_name or me_data.get("name")
                ig_obj = me_data.get("instagram_business_account") or {}
                resolved_ig_id = resolved_ig_id or ig_obj.get("id")
                resolved_ig_username = resolved_ig_username or ig_obj.get("username")
            elif not resolved_page_id:
                last_error = cls._extract_graph_error(me_resp) or last_error

        # 3. If page_id is known but IG link wasn't fetched yet, query page node directly
        if resolved_page_id and not resolved_ig_id:
            page_resp = await client.get(
                f"{cls.GRAPH_BASE}/{resolved_page_id}",
                params={
                    "fields": "id,name,instagram_business_account{id,username}",
                    "access_token": resolved_token,
                },
            )
            if page_resp.status_code == 200:
                p_data = page_resp.json()
                resolved_page_name = resolved_page_name or p_data.get("name")
                ig_obj = p_data.get("instagram_business_account") or {}
                resolved_ig_id = resolved_ig_id or ig_obj.get("id")
                resolved_ig_username = resolved_ig_username or ig_obj.get("username")

        # 4. If IG ID known without username, fetch IG username
        if resolved_ig_id and not resolved_ig_username:
            ig_resp = await client.get(
                f"{cls.GRAPH_BASE}/{resolved_ig_id}",
                params={"fields": "id,username", "access_token": resolved_token},
            )
            if ig_resp.status_code == 200:
                resolved_ig_username = ig_resp.json().get("username")

        if not resolved_page_id and not resolved_ig_id:
            detail = f" ({last_error})" if last_error else ""
            raise ValueError(
                f"Meta Graph API could not verify a Facebook Page or Instagram Business Account{detail}."
            )

        return {
            "access_token": resolved_token,
            "page_id": resolved_page_id,
            "page_name": resolved_page_name,
            "ig_user_id": resolved_ig_id,
            "ig_username": resolved_ig_username,
        }

    @classmethod
    async def verify_and_connect(
        cls,
        db: AsyncSession,
        access_token: str,
        page_id: Optional[str] = None,
        ig_user_id: Optional[str] = None,
        client: Optional[httpx.AsyncClient] = None,
    ) -> Dict[str, Any]:
        clean_token = (access_token or "").strip()
        if not clean_token:
            raise ValueError("Meta Page Access Token is required.")

        if client is not None:
            discovered = await cls._discover_connection_details(
                client, clean_token, page_id, ig_user_id
            )
        else:
            async with httpx.AsyncClient(timeout=30.0) as local_client:
                discovered = await cls._discover_connection_details(
                    local_client, clean_token, page_id, ig_user_id
                )

        await db.execute(delete(MetaConnection))
        conn = MetaConnection(
            page_id=discovered["page_id"],
            page_name=discovered["page_name"],
            ig_user_id=discovered["ig_user_id"],
            ig_username=discovered["ig_username"],
            encrypted_page_token=encrypt_token(discovered["access_token"] or clean_token),
            is_connected=True,
            token_verified_at=datetime.now(timezone.utc),
        )
        db.add(conn)
        await db.commit()
        return await cls.get_status(db)

    @classmethod
    async def disconnect(cls, db: AsyncSession) -> None:
        await db.execute(delete(MetaConnection))
        await db.commit()

    @classmethod
    async def _post_first_comment(
        cls, http: httpx.AsyncClient, media_or_video_id: str, token: str, comment_text: Optional[str]
    ) -> Optional[str]:
        msg = (comment_text or "").strip()
        if not msg:
            return None
        try:
            c_resp = await http.post(
                f"{cls.GRAPH_BASE}/{media_or_video_id}/comments",
                data={"message": msg[:2000], "access_token": token},
            )
            if c_resp.status_code == 200 and c_resp.json().get("id"):
                return str(c_resp.json()["id"])
        except Exception:
            pass
        return None

    @classmethod
    async def publish_to_instagram(
        cls,
        creds: Dict[str, Any],
        video_url: str,
        caption: str,
        first_comment: Optional[str] = None,
        poll_interval: float = 4.0,
        max_polls: int = 20,
        client: Optional[httpx.AsyncClient] = None,
    ) -> Dict[str, Optional[str]]:
        ig_user_id = creds.get("ig_user_id")
        token = creds.get("access_token")
        page_id = creds.get("page_id")
        if not ig_user_id or not token:
            raise ValueError("Linked Instagram Business Account ID and Meta token are required.")

        async def _run(http: httpx.AsyncClient) -> Dict[str, Optional[str]]:
            container_payload: Dict[str, str] = {
                "media_type": "REELS",
                "video_url": video_url,
                "caption": caption[:2200],
                "share_to_feed": "true",
                "access_token": token,
            }
            # Best-effort Rayachoty Facebook Page location tag
            if page_id:
                try:
                    loc_resp = await http.get(
                        f"{cls.GRAPH_BASE}/{page_id}",
                        params={"fields": "location", "access_token": token},
                    )
                    if loc_resp.status_code == 200 and loc_resp.json().get("location"):
                        container_payload["location_id"] = str(page_id)
                except Exception:
                    pass

            # 1. Create Reels media container (retrying cleanly without location_id if Page isn't a valid IG Place)
            create_resp = await http.post(
                f"{cls.GRAPH_BASE}/{ig_user_id}/media",
                data=container_payload,
            )
            if create_resp.status_code != 200 and "location_id" in container_payload:
                container_payload.pop("location_id", None)
                create_resp = await http.post(
                    f"{cls.GRAPH_BASE}/{ig_user_id}/media",
                    data=container_payload,
                )

            if create_resp.status_code != 200:
                raise ValueError(
                    f"Instagram container creation failed ({create_resp.status_code}): {cls._extract_graph_error(create_resp)}"
                )
            creation_id = create_resp.json().get("id")
            if not creation_id:
                raise ValueError("Instagram API did not return a container creation ID.")

            # 2. Poll until container video processing reaches FINISHED
            ready = False
            for _ in range(max_polls):
                status_resp = await http.get(
                    f"{cls.GRAPH_BASE}/{creation_id}",
                    params={"fields": "status_code,status", "access_token": token},
                )
                if status_resp.status_code == 200:
                    sdata = status_resp.json()
                    code = str(sdata.get("status_code") or "").upper()
                    if code == "FINISHED":
                        ready = True
                        break
                    if code in ("ERROR", "EXPIRED"):
                        raise ValueError(f"Instagram Reels processing failed: {sdata}")
                if poll_interval > 0:
                    await asyncio.sleep(poll_interval)

            if not ready:
                raise ValueError("Instagram Reels container processing timed out before publish.")

            # 3. Publish container
            pub_resp = await http.post(
                f"{cls.GRAPH_BASE}/{ig_user_id}/media_publish",
                data={"creation_id": creation_id, "access_token": token},
            )
            if pub_resp.status_code != 200:
                raise ValueError(
                    f"Instagram Reels publish failed ({pub_resp.status_code}): {cls._extract_graph_error(pub_resp)}"
                )
            media_id = pub_resp.json().get("id")
            if not media_id:
                raise ValueError("Instagram publish response missing media ID.")

            # 4. Fetch real permalink
            permalink = f"https://www.instagram.com/{creds.get('ig_username') or 'rais_agencies_frozen_foods'}/"
            link_resp = await http.get(
                f"{cls.GRAPH_BASE}/{media_id}",
                params={"fields": "permalink", "access_token": token},
            )
            if link_resp.status_code == 200 and link_resp.json().get("permalink"):
                permalink = link_resp.json()["permalink"]

            # 5. Auto-post first comment (Rayachoty location, WhatsApp link & hashtags)
            comment_id = await cls._post_first_comment(http, str(media_id), token, first_comment)

            return {
                "media_id": str(media_id),
                "permalink": permalink,
                "comment_id": comment_id,
            }

        if client is not None:
            return await _run(client)
        async with httpx.AsyncClient(timeout=120.0) as local_client:
            return await _run(local_client)

    @classmethod
    async def publish_to_facebook(
        cls,
        creds: Dict[str, Any],
        video_bytes: bytes,
        filename: str,
        title: str,
        description: str,
        first_comment: Optional[str] = None,
        client: Optional[httpx.AsyncClient] = None,
    ) -> Dict[str, Optional[str]]:
        page_id = creds.get("page_id")
        token = creds.get("access_token")
        if not page_id or not token:
            raise ValueError("Facebook Page ID and Meta Page Access Token are required.")

        async def _run(http: httpx.AsyncClient) -> Dict[str, Optional[str]]:
            video_id: Optional[str] = None
            reel_uploaded = False

            # Prefer native Facebook Reels 3-step API (distributes in FB Reels discovery feed instead of Page feed).
            try:
                start_resp = await http.post(
                    f"{cls.GRAPH_BASE}/{page_id}/video_reels",
                    data={"upload_phase": "start", "access_token": token},
                )
                if start_resp.status_code == 200:
                    start_data = start_resp.json()
                    cand_id = start_data.get("video_id")
                    upload_url = start_data.get("upload_url")
                    if cand_id and upload_url:
                        bin_resp = await http.post(
                            upload_url,
                            headers={
                                "Authorization": f"OAuth {token}",
                                "offset": "0",
                                "file_size": str(len(video_bytes)),
                                "Content-Type": "application/octet-stream",
                            },
                            content=video_bytes,
                        )
                        if bin_resp.status_code in (200, 201):
                            finish_resp = await http.post(
                                f"{cls.GRAPH_BASE}/{page_id}/video_reels",
                                data={
                                    "upload_phase": "finish",
                                    "video_id": str(cand_id),
                                    "video_state": "PUBLISHED",
                                    "description": (description or "")[:2200],
                                    "access_token": token,
                                },
                            )
                            if finish_resp.status_code == 200:
                                video_id = str(cand_id)
                                reel_uploaded = True
            except Exception:
                video_id = None
                reel_uploaded = False

            if not video_id:
                upload_resp = await http.post(
                    f"{cls.GRAPH_VIDEO_BASE}/{page_id}/videos",
                    data={
                        "title": (title or "RAIS Agencies Wholesale Update")[:255],
                        "description": (description or "")[:5000],
                        "access_token": token,
                    },
                    files={
                        "source": (filename or "rais_promo_video.mp4", video_bytes, "video/mp4")
                    },
                )
                if upload_resp.status_code != 200:
                    raise ValueError(
                        f"Facebook Page video upload failed ({upload_resp.status_code}): {cls._extract_graph_error(upload_resp)}"
                    )
                video_id = upload_resp.json().get("id")
                if not video_id:
                    raise ValueError("Facebook video upload response missing video ID.")

            fb_url = (
                f"https://www.facebook.com/reel/{video_id}/"
                if reel_uploaded
                else f"https://www.facebook.com/{page_id}/videos/{video_id}"
            )
            link_resp = await http.get(
                f"{cls.GRAPH_BASE}/{video_id}",
                params={"fields": "permalink_url", "access_token": token},
            )
            if link_resp.status_code == 200 and link_resp.json().get("permalink_url"):
                p = link_resp.json()["permalink_url"]
                fb_url = f"https://www.facebook.com{p}" if p.startswith("/") else p

            # Auto-post first comment (location + WhatsApp order link + hashtags)
            comment_id = await cls._post_first_comment(http, str(video_id), token, first_comment)

            return {
                "video_id": str(video_id),
                "url": fb_url,
                "comment_id": comment_id,
            }

        if client is not None:
            return await _run(client)
        async with httpx.AsyncClient(timeout=120.0) as local_client:
            return await _run(local_client)

    @classmethod
    def build_meta_caption(cls, item: Any) -> str:
        desc = (getattr(item, "description", "") or "").strip()
        title = (getattr(item, "video_title", "") or getattr(item, "product_name", "") or "").strip()
        title = re.sub(r"\s*#shorts\b", "", title, flags=re.IGNORECASE).strip()
        # Keep main Meta Reels captions clean (no external URLs / engagement bait / #Shorts spam that hurt discovery)
        desc = re.sub(r"https?://\S+", "", desc)
        desc = re.sub(r"[^\n]*\bComment\s*['\"]RATES['\"][^\n]*\n?", "", desc, flags=re.IGNORECASE)
        desc = re.sub(r"[^\n]*(?:1-?Tap\s+Hub|Maps\s+Location[^:\n]*:|Full\s+Catalogue\s*&\s*Rate\s+Hub[^:\n]*:|Supplying\s+to\s*:)[^\n]*\n?", "", desc, flags=re.IGNORECASE)
        desc = re.sub(r"\s*#shorts\b", "", desc, flags=re.IGNORECASE)
        # Extract & cap hashtags to <= 5 high-signal tags while keeping the hook text readable
        raw_tags = re.findall(r"#[A-Za-z0-9_]+", desc)
        body_no_tags = re.sub(r"#[A-Za-z0-9_]+", "", desc)
        body_no_tags = re.sub(r"\n{3,}", "\n\n", body_no_tags).strip(" \n|:-")

        if title and title.lower() not in body_no_tags.lower():
            base = f"{title}\n\n{body_no_tags}".strip()
        else:
            base = body_no_tags or title

        if "9347453135" not in base:
            base += "\n\nWholesale Trade Desk: +91 9347453135 · Rayachoty"

        deduped_tags: List[str] = []
        for t in raw_tags:
            if all(t.lower() != x.lower() for x in deduped_tags):
                deduped_tags.append(t)
        if not deduped_tags:
            deduped_tags = ["#RAISAgencies", "#Rayachoty", "#FrozenFoodWholesale", "#CafeSupplies", "#FoodService"]
        tag_block = " ".join(deduped_tags[:5])
        return f"{base}\n\n{tag_block}"[:2200]

    @classmethod
    async def publish_queue_item(
        cls,
        db: AsyncSession,
        item: Any,
        platforms: List[str],
        download_bytes_fn: Callable[[str, AsyncSession], Awaitable[bytes]],
        base_url: Optional[str] = None,
        poll_interval: float = 4.0,
        client: Optional[httpx.AsyncClient] = None,
    ) -> Dict[str, Any]:
        creds = await cls.get_credentials(db)
        if not creds or not creds.get("access_token"):
            raise ValueError(
                "Meta Page Access Token is not configured. Connect your Facebook Page & Instagram Business Account first."
            )
        if not getattr(item, "drive_file_id", None):
            raise ValueError(
                "Queued item has no authentic Google Drive file ID. Sync directly from Drive first."
            )

        targets = [p.strip().lower() for p in platforms if p and p.strip()]
        if not targets:
            targets = ["instagram", "facebook"]

        caption = cls.build_meta_caption(item)
        stg = (await db.execute(select(YouTubeDriveSetting).limit(1))).scalar_one_or_none()
        should_comment = True if not stg or stg.auto_first_comment is None else bool(stg.auto_first_comment)
        first_comment = None
        if should_comment:
            first_comment = (getattr(item, "first_comment", None) or "").strip() or build_default_first_comment(
                getattr(item, "product_name", None) or "Wholesale Frozen Foods"
            )

        now = datetime.now(timezone.utc)
        results: Dict[str, Any] = {}
        errors: List[str] = []

        if "instagram" in targets:
            try:
                signed_url = cls.sign_media_url(item.drive_file_id, base_url=base_url)
                ig_res = await cls.publish_to_instagram(
                    creds=creds,
                    video_url=signed_url,
                    caption=caption,
                    first_comment=first_comment,
                    poll_interval=poll_interval,
                    client=client,
                )
                item.ig_status = "PUBLISHED"
                item.ig_media_id = ig_res["media_id"]
                item.ig_url = ig_res["permalink"]
                item.ig_comment_id = ig_res.get("comment_id")
                item.ig_published_at = now
                item.ig_error = None
                results["instagram"] = ig_res
            except Exception as exc:
                item.ig_status = "FAILED"
                item.ig_error = str(exc)
                errors.append(f"Instagram: {exc}")

        if "facebook" in targets:
            try:
                video_bytes = await download_bytes_fn(item.drive_file_id, db)
                fb_res = await cls.publish_to_facebook(
                    creds=creds,
                    video_bytes=video_bytes,
                    filename=getattr(item, "file_name", None) or "rais_reel.mp4",
                    title=getattr(item, "video_title", "RAIS Agencies Promo"),
                    description=caption,
                    first_comment=first_comment,
                    client=client,
                )
                item.fb_status = "PUBLISHED"
                item.fb_video_id = fb_res["video_id"]
                item.fb_url = fb_res["url"]
                item.fb_comment_id = fb_res.get("comment_id")
                item.fb_published_at = now
                item.fb_error = None
                results["facebook"] = fb_res
            except Exception as exc:
                item.fb_status = "FAILED"
                item.fb_error = str(exc)
                errors.append(f"Facebook: {exc}")

        try:
            from app.api.routes_meta import evict_media_stream_cache

            evict_media_stream_cache(getattr(item, "drive_file_id", None))
        except Exception:
            pass

        await db.commit()
        await db.refresh(item)

        if errors and not results:
            raise RuntimeError(" | ".join(errors))

        return {
            "status": "PARTIAL" if errors else "SUCCESS",
            "item_id": item.id,
            "results": results,
            "errors": errors,
        }

