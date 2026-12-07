import asyncio
import base64
import json
import logging
import re
from typing import Any, Dict, List, Optional

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.security import decrypt_token
from app.models.entities import YouTubeDriveSetting

logger = logging.getLogger("rais.video_ai")

DEPOT_PHONE = "9347453135"
CONNECT_HUB_URL = "https://dataengineer-irfan.github.io/RAIS-AGENCIES/connect.html"
DEPOT_ADDRESS = (
    "Beside Indel Money Bank, Sundupalli Road, Opp. Reddies Colony, "
    "Rayachoty – 516269, Annamayya District, Andhra Pradesh"
)
CORRIDORS = (
    "Rayachoty, Sundupalli, Galiveedu, Kadiri, Chinnamandem, "
    "Kalakada, Mahal, Madanapalle, Kadapa & Rajampet"
)
DEFAULT_HASHTAGS = (
    "#RAISAgencies #Rayachoty #FrozenFoodWholesale #CafeSupplies #Shorts"
)


def build_default_first_comment(product_name: str, extra_tags: str = "") -> str:
    tag_line = f"#RAISAgencies #Rayachoty #Kadapa #Madanapalle #Kadiri #AnnamayyaDistrict #FrozenFoodWholesale {extra_tags}".strip()
    return (
        f"💬 Comment 'RATES' or tap 1-Tap Hub for Google Maps Pin & Today's Price List ({product_name}): {CONNECT_HUB_URL}\n"
        f"📲 WhatsApp Same-Day Dispatch Orders: +91 {DEPOT_PHONE} — https://wa.me/91{DEPOT_PHONE}\n"
        f"📍 Depot: RAIS Agencies, {DEPOT_ADDRESS}\n"
        f"🚚 Daily Supply Routes: {CORRIDORS}\n\n"
        f"{tag_line}"
    )[:2000]


class VideoAIService:
    """
    Analyzes uploaded Drive videos using Gemini Video Vision (when GEMINI_API_KEY is configured)
    and builds viral hook titles, bilingual Telugu+English captions, hashtags, and pinned first comments.
    """

    GEMINI_ENDPOINT_TEMPLATE = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        "{model}:generateContent"
    )
    GEMINI_MODELS = (
        "gemini-3-flash-preview",
        "gemini-3.1-flash-lite-preview",
        "gemini-flash-latest",
        "gemini-2.5-flash",
        "gemini-2.5-flash-lite",
    )

    @classmethod
    def gemini_base_url(cls) -> str:
        return (getattr(settings, "GEMINI_API_BASE_URL", "") or "https://generativelanguage.googleapis.com").rstrip("/")

    @classmethod
    def endpoint_url(cls, model: str) -> str:
        return f"{cls.gemini_base_url()}/v1beta/models/{model}:generateContent"

    @classmethod
    def files_upload_url(cls) -> str:
        return f"{cls.gemini_base_url()}/upload/v1beta/files"

    @classmethod
    def files_base_url(cls) -> str:
        return f"{cls.gemini_base_url()}/v1beta"
    MAX_INLINE_BYTES = 12 * 1024 * 1024  # Safe under 20MB JSON payload after ~1.33x base64 expansion
    MAX_FILES_API_BYTES = 50 * 1024 * 1024  # Safe in-memory video ceiling via Gemini Files API

    @classmethod
    async def resolve_gemini_key(cls, db: AsyncSession) -> Optional[str]:
        stmt = select(YouTubeDriveSetting).limit(1)
        stg = (await db.execute(stmt)).scalar_one_or_none()
        if stg and stg.encrypted_gemini_api_key:
            dec = decrypt_token(stg.encrypted_gemini_api_key)
            if dec:
                return dec.strip()
        if settings.GEMINI_API_KEY:
            return settings.GEMINI_API_KEY.strip()
        return None

    @classmethod
    def is_generic_filename(cls, file_name: str) -> bool:
        stem = (file_name or "").rsplit(".", 1)[0].strip().lower()
        cleaned = re.sub(
            r"\b(vid|img|mov|mp4|reel|video|whatsapp|clip|copy|final|export|screenrecording)\b",
            "",
            stem,
        )
        cleaned = re.sub(r"[\d_\-\.\s:]+", "", cleaned)
        return len(cleaned) < 3

    @classmethod
    def fallback_viral_copy(
        cls, file_name: str, drive_description: str = ""
    ) -> Dict[str, Any]:
        hint_raw = f"{file_name or ''} {drive_description or ''}".strip()
        lower = hint_raw.lower()

        if "fries" in lower or "amul" in lower or "hup" in lower:
            sku = "VEG-001"
            prod = "2.5 KG Jumbo French Fries (Amul & Hup Hup)"
            title = "Crispy 2.5 KG Jumbo French Fries Stock 🔥 Rayachoty Cafe Wholesale | RAIS Agencies"
            hook = "🔥 Cafe & Fast-Food Owners in Rayachoty! Crispy Golden French Fries Jumbo Packs Now Ready at Our Cold-Chain Hub!"
            extra_tags = "#FrenchFriesWholesale #AmulFrenchFries #HupHupFries #BurgerCafe"
        elif "mozzarella" in lower or "milky" in lower or "cheese" in lower:
            sku = "DAIRY-004"
            prod = "Milky Mist Diced Mozzarella Cheese (1kg & 2kg)"
            title = "🍕 Maximum Pizza Pull! Milky Mist Diced Mozzarella Wholesale | RAIS Rayachoty"
            hook = "🍕 Non-stop cheese pull for your Pizzeria & Cafe! Fresh -18°C Milky Mist Mozzarella stock ready for dispatch!"
            extra_tags = "#MozzarellaCheese #MilkyMist #PizzaSuppliesRayachoty"
        elif "momo" in lower or "triken" in lower:
            sku = "NONVEG-001"
            prod = "Triken Frozen Momos & Crispy Nuggets"
            title = "🥟 Hot-Selling Triken Momos Bulk Stock! High-Margin Cafe Supply | RAIS Agencies"
            hook = "🥟 Steam or fry in minutes — zero prep waste! Triken Chicken & Veg Momos bulk cartons ready in Rayachoty!"
            extra_tags = "#TrikenMomos #MomosWholesale #StreetFoodRayachoty"
        elif "butter" in lower or "ogr" in lower or "box" in lower or "pack" in lower:
            sku = "PACKAGING-001"
            prod = "Commercial Food Packaging, OGR Butter Paper & Pizza Boxes"
            title = "📦 Zero-Leak Takeaway Packaging & OGR Butter Paper | RAIS Agencies Rayachoty"
            hook = "📦 Upgrade your parcel game! Heavy-duty greaseproof wraps, burger boxes & pizza boxes at wholesale rates!"
            extra_tags = "#FoodPackaging #OGRButterPaper #PizzaBoxesWholesale"
        else:
            sku = "RAIS-B2B"
            prod = "Commercial Frozen Foods & QSR Supplies"
            title = "🔥 Rayachoty Cafe & QSR Wholesale Alert! Fresh Frozen Stock Ready | RAIS Agencies"
            hook = (
                "🔥 రాయచోటి కేఫ్స్, పిజ్జా సెంటర్లు & ఫాస్ట్ ఫుడ్ ఓనర్స్ కోసం హోల్‌సేల్ అప్‌డేట్!\n"
                "Fresh -18°C Frozen Fries, Mozzarella Cheese, Momos & Packaging now ready at RAIS Agencies!"
            )
            extra_tags = "#RayachotyCafes #B2BFoodSupply #FrozenFoodDepot"

        caption = (
            f"{hook}\n\n"
            f"Serving cafes, bakeries & fast-food kitchens across Rayachoty & Annamayya District with -18°C cold-chain stock.\n"
            f"Wholesale Orders & Dispatch: +91 {DEPOT_PHONE} · Link & price list in pinned comment.\n\n"
            f"{DEFAULT_HASHTAGS} {extra_tags}"
        )
        first_comment = build_default_first_comment(prod, extra_tags)
        tags = "RAISAgencies,Rayachoty,AnnamayyaDistrict,Kadapa,Madanapalle,Kadiri,FrozenFoodWholesale,CafeSupplies,RestaurantSupplies,Shorts"
        return {
            "product_sku": sku,
            "product_name": prod,
            "video_title": title[:98],
            "description": caption,
            "first_comment": first_comment,
            "tags": tags,
            "ai_analyzed": False,
        }

    @classmethod
    def _scrub_b2c_home_copy(cls, text: str) -> str:
        """Prevents home-cook phrasing and strips angle brackets disallowed in YouTube metadata."""
        cleaned = text.replace("->", "—").replace("<", "").replace(">", "")
        cleaned = re.sub(r"\bat\s+home!?", "for Cafes & Fast Food!", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\bhome\s+part(?:y|ies)\b", "cafe & catering bulk orders", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\bfor\s+(?:your\s+)?home\b", "for commercial kitchens", cleaned, flags=re.IGNORECASE)
        return re.sub(r"\s{2,}", " ", cleaned).strip() if "\n" not in cleaned else cleaned

    @classmethod
    def _sanitize_ai_result(cls, parsed: Dict[str, Any], file_name: str, drive_desc: str) -> Dict[str, Any]:
        fb = cls.fallback_viral_copy(file_name, drive_desc)
        title = cls._scrub_b2c_home_copy(str(parsed.get("video_title") or fb["video_title"]).strip())
        title = re.sub(r"\s+", " ", title)[:98]

        desc = cls._scrub_b2c_home_copy(str(parsed.get("description") or fb["description"]).strip())
        # Keep main video description free of external URLs & comment-bait (placed in pinned first comment instead)
        desc = re.sub(r"https?://\S+", "", desc)
        desc = re.sub(r"[^\n]*\bComment\s*['\"]RATES['\"][^\n]*\n?", "", desc, flags=re.IGNORECASE)
        desc = re.sub(r"\n{3,}", "\n\n", desc).strip()
        if DEPOT_PHONE not in desc:
            desc += f"\nWholesale Orders: +91 {DEPOT_PHONE} · Rayachoty Depot"
        if "rayachoty" not in desc.lower():
            desc += " · Annamayya District"
        raw_desc_tags = re.findall(r"#[A-Za-z0-9_]+", desc)
        if len(raw_desc_tags) > 6:
            body_clean = re.sub(r"#[A-Za-z0-9_]+", "", desc)
            body_clean = re.sub(r"\n{3,}", "\n\n", body_clean).strip()
            kept_tags: List[str] = []
            for t in raw_desc_tags:
                if all(t.lower() != x.lower() for x in kept_tags):
                    kept_tags.append(t)
            if all(t.lower() != "#shorts" for t in kept_tags):
                kept_tags = kept_tags[:4] + ["#Shorts"]
            else:
                kept_tags = kept_tags[:5]
            desc = f"{body_clean}\n\n{' '.join(kept_tags)}"
        elif "#shorts" not in desc.lower():
            desc += f"\n\n{DEFAULT_HASHTAGS}" if "#" not in desc else " #Shorts"

        first_comment = cls._scrub_b2c_home_copy(str(parsed.get("first_comment") or "").strip())
        if not first_comment:
            first_comment = build_default_first_comment(str(parsed.get("product_name") or fb["product_name"]))
        else:
            if CONNECT_HUB_URL not in first_comment:
                first_comment += f"\n📍 Maps Location & Price Sheet Hub: {CONNECT_HUB_URL}"
            if DEPOT_PHONE not in first_comment:
                first_comment += f"\n📲 Comment 'RATES' or WhatsApp: +91 {DEPOT_PHONE} | 📍 Rayachoty"

        raw_tags = str(parsed.get("tags") or fb["tags"])
        tag_items = [t.strip() for t in raw_tags.split(",") if t.strip()]
        for required_tag in ("Shorts", "Rayachoty", "FrozenFoodWholesale"):
            if all(t.lower() != required_tag.lower() for t in tag_items):
                tag_items.append(required_tag)

        return {
            "product_sku": str(parsed.get("product_sku") or fb["product_sku"])[:45],
            "product_name": str(parsed.get("product_name") or fb["product_name"])[:190],
            "video_title": title,
            "description": desc[:2150],
            "first_comment": first_comment[:1900],
            "tags": ",".join(tag_items)[:480],
            "ai_analyzed": True,
        }

    @classmethod
    def _parse_json_text(cls, raw_text: str) -> Any:
        cleaned = (raw_text or "{}").strip()
        if cleaned.startswith("```"):
            cleaned = re.sub(r"^```[a-zA-Z]*\s*", "", cleaned)
            cleaned = re.sub(r"\s*```$", "", cleaned)
        return json.loads(cleaned)

    @classmethod
    async def _upload_via_files_api(
        cls,
        http: httpx.AsyncClient,
        gemini_api_key: str,
        video_bytes: bytes,
        file_name: str,
    ) -> tuple[str, str]:
        """Uploads MP4 >12MB via Gemini Files API so large clips avoid the 20MB inline JSON ceiling."""
        upload_resp = await http.post(
            cls.files_upload_url(),
            params={"key": gemini_api_key},
            headers={
                "X-Goog-Upload-Protocol": "raw",
                "X-Goog-Upload-Command": "start, upload, finalize",
                "X-Goog-Upload-File-Name": file_name or "promo.mp4",
                "Content-Type": "video/mp4",
            },
            content=video_bytes,
        )
        if upload_resp.status_code != 200:
            raise ValueError(f"Gemini Files upload ({upload_resp.status_code}): {upload_resp.text[:200]}")

        file_info = upload_resp.json().get("file") or {}
        resource_name = str(file_info.get("name") or "")
        file_uri = str(file_info.get("uri") or "")
        state = str(file_info.get("state") or "ACTIVE")

        polls = 0
        while state == "PROCESSING" and resource_name and polls < 15:
            polls += 1
            await asyncio.sleep(1.0)
            poll_resp = await http.get(
                f"{cls.files_base_url()}/{resource_name}",
                params={"key": gemini_api_key},
            )
            if poll_resp.status_code == 200:
                poll_info = poll_resp.json()
                file_uri = str(poll_info.get("uri") or file_uri)
                state = str(poll_info.get("state") or state)
            else:
                break

        if not file_uri or state == "FAILED":
            raise ValueError(f"Gemini Files processing state={state} uri={file_uri}")
        return resource_name, file_uri

    @classmethod
    async def _delete_uploaded_file(
        cls, http: httpx.AsyncClient, gemini_api_key: str, resource_name: str
    ) -> None:
        if not resource_name:
            return
        try:
            await http.delete(
                f"{cls.files_base_url()}/{resource_name}",
                params={"key": gemini_api_key},
            )
        except Exception:
            pass

    @classmethod
    async def _generate_with_parts(
        cls,
        http: httpx.AsyncClient,
        gemini_api_key: str,
        parts: List[Dict[str, Any]],
        file_name: str,
        drive_description: str,
    ) -> Dict[str, Any]:
        body = {
            "contents": [{"parts": parts}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "temperature": 0.4,
            },
        }
        last_err = ""
        for model in cls.GEMINI_MODELS:
            url = cls.endpoint_url(model)
            resp = await http.post(url, params={"key": gemini_api_key}, json=body)
            if resp.status_code == 200:
                data = resp.json()
                text = (
                    data.get("candidates", [{}])[0]
                    .get("content", {})
                    .get("parts", [{}])[0]
                    .get("text", "{}")
                )
                parsed = cls._parse_json_text(text)
                if isinstance(parsed, list) and parsed:
                    parsed = parsed[0]
                return cls._sanitize_ai_result(
                    parsed if isinstance(parsed, dict) else {},
                    file_name,
                    drive_description,
                )
            last_err = f"{model} ({resp.status_code}): {resp.text[:160]}"
            logger.warning("Gemini model %s returned %s for %s: %s", model, resp.status_code, file_name, resp.text[:160])
            if resp.status_code not in (404, 429, 500, 502, 503, 504):
                break
        raise ValueError(f"All Gemini Video Vision models unavailable: {last_err}")

    @classmethod
    async def analyze_drive_video(
        cls,
        file_name: str,
        drive_description: str = "",
        video_bytes: Optional[bytes] = None,
        gemini_api_key: Optional[str] = None,
        client: Optional[httpx.AsyncClient] = None,
    ) -> Dict[str, Any]:
        """
        Inspects real MP4 video bytes via Gemini Flash Vision (inline <=12MB or Files API <=50MB)
        so numeric phone filenames still get rich product-specific viral hooks, bilingual captions,
        hashtags, and an automatic first comment.
        """
        if not gemini_api_key or not video_bytes:
            return cls.fallback_viral_copy(file_name, drive_description)
        if len(video_bytes) > cls.MAX_FILES_API_BYTES:
            logger.warning(
                "Skipping Gemini Vision for %s (%d bytes exceeds %d limit)",
                file_name,
                len(video_bytes),
                cls.MAX_FILES_API_BYTES,
            )
            return cls.fallback_viral_copy(file_name, drive_description)

        prompt = (
            "Watch this B2B wholesale promotional video uploaded for RAIS Agencies (Rayachoty, Annamayya District, Andhra Pradesh) "
            "and write high-retention organic metadata for YouTube Shorts, Instagram Reels, and Facebook Reels.\n\n"
            "STRICT TARGET AUDIENCE: Cafe owners, fast-food centers, pizzerias, bakeries, shawarma counters, and caterers across "
            f"{CORRIDORS}.\n"
            "CRITICAL ORGANIC REACH RULES:\n"
            "1. NEVER write household/consumer phrases like 'at Home', 'home party', or 'family dinner'. Always speak to commercial kitchens.\n"
            "2. Avoid generic banner-ad phrasing like 'Up to 60% Off MRP' in the opening words — lead with visual crunch/cheese pull/kitchen yield or specific wholesale pack price/profit when genuinely shown in the video.\n"
            "3. Keep 'video_title' concise and natural (<=75 chars) without stuffing '#Shorts' unless needed naturally.\n"
            "4. Keep 'description' SHORT (2-4 punchy lines matching the video language + Wholesale Desk +91 9347453135 Rayachoty + ONLY 4-5 relevant hashtags). DO NOT include URLs (no github.io/wa.me links) and DO NOT write 'Comment RATES' inside description — put those links and CTAs inside 'first_comment' so platforms don't suppress reach.\n"
            "5. Never include the raw numeric filename.\n\n"
            "Verified business facts to include cleanly inside first_comment:\n"
            f"- Business: RAIS Agencies\n"
            f"- Address: {DEPOT_ADDRESS}\n"
            f"- Verified WhatsApp Order Phone: {DEPOT_PHONE} (ALWAYS use {DEPOT_PHONE})\n"
            f"- 1-Tap Location, Catalogue & Rate Hub URL: {CONNECT_HUB_URL}\n"
            f"- Supply Corridors: {CORRIDORS}\n\n"
            "Return STRICT JSON with exactly these keys:\n"
            "{\n"
            '  "product_sku": "short code like VEG-001, DAIRY-004, NONVEG-001, PACKAGING-001, or RAIS-B2B",\n'
            '  "product_name": "exact product, pack weight & brand seen/heard in the video",\n'
            '  "video_title": "natural high-retention B2B hook under 75 chars (no URLs, no generic Up-to-X%-Off ad spam)",\n'
            '  "description": "2-4 punchy lines matching video speech (Telugu or English) + Wholesale Desk: +91 9347453135 (Rayachoty) + max 5 hashtags (#RAISAgencies #Rayachoty ... #Shorts). NO URLs and NO Comment RATES inside description.",\n'
            '  "first_comment": "Comment \'RATES\' CTA + 1-Tap Google Maps Location & Catalogue link ' + CONNECT_HUB_URL + ' + WhatsApp https://wa.me/919347453135 + Rayachoty depot pin + local hashtags",\n'
            '  "tags": "comma,separated,youtube,tags,including,Shorts,Rayachoty"\n'
            "}"
        )

        async def _call(http: httpx.AsyncClient) -> Dict[str, Any]:
            if len(video_bytes) <= cls.MAX_INLINE_BYTES:
                inline_parts = [
                    {
                        "inline_data": {
                            "mime_type": "video/mp4",
                            "data": base64.b64encode(video_bytes).decode("ascii"),
                        }
                    },
                    {"text": prompt},
                ]
                try:
                    return await cls._generate_with_parts(
                        http, gemini_api_key, inline_parts, file_name, drive_description
                    )
                except ValueError as inline_exc:
                    if "(400)" not in str(inline_exc):
                        raise

            resource_name, file_uri = await cls._upload_via_files_api(
                http, gemini_api_key, video_bytes, file_name
            )
            try:
                file_parts = [
                    {"file_data": {"mime_type": "video/mp4", "file_uri": file_uri}},
                    {"text": prompt},
                ]
                return await cls._generate_with_parts(
                    http, gemini_api_key, file_parts, file_name, drive_description
                )
            finally:
                await cls._delete_uploaded_file(http, gemini_api_key, resource_name)

        try:
            if client is not None:
                return await _call(client)
            timeout = httpx.Timeout(120.0, connect=15.0)
            async with httpx.AsyncClient(timeout=timeout) as local_http:
                return await _call(local_http)
        except Exception as exc:
            logger.warning(
                "Gemini Video Vision fell back to template copy for %s (%d bytes): %s",
                file_name,
                len(video_bytes),
                exc,
            )
            return cls.fallback_viral_copy(file_name, drive_description)
