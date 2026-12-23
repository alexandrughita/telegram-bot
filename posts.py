"""Fifteen daily promotional posts from approape.ro, including profile service and contact details.

The bot cannot wake itself on Render Free, so an external cron calls /tick every few
minutes; each call keeps the service awake and asks `due` whether it is time to post.
"""
import html
import logging
import random
import urllib.parse
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx

SITE = "https://www.approape.ro"
log = logging.getLogger("telegram-bot.posts")
LOCAL_TZ = ZoneInfo("Europe/Bucharest")
# Seven daily posts in Bucharest time. Six profile spotlights and one city/service page.
# The final profile slot is just after midnight; it belongs to the new Bucharest calendar day.
POSTS_PER_DAY = 7
PROFILE_POSTS_PER_DAY = 6
PROMO_POSTS_PER_DAY = 1
POST_SLOTS = (
    (0, 3, "profile"),
    (12, 3, "profile"),
    (14, 2, "profile"),
    (16, 9, "profile"),
    (18, 11, "profile"),
    (20, 1, "profile"),
    (22, 5, "promo"),
)
POST_SLOT_TIMES = {(hour, minute) for hour, minute, _ in POST_SLOTS}
POST_HOURS = tuple(hour for hour, _, _ in POST_SLOTS)
PROMO_POST_HOURS = tuple(hour for hour, _, kind in POST_SLOTS if kind == "promo")
NEW_PROFILE_DAYS = 30
PROFILE_REPEAT_DAYS = 30
TRACKING = "utm_source=telegram&utm_medium=bot&utm_campaign=grup"

PHOTO_KEYS = ("url", "src", "photoUrl", "downloadURL")
MIN_INDEXABLE_BIO_LENGTH = 60
BLOCKED_PROFILE_VALUES = {"hidden", "deleted", "banned", "blocked", "disabled", "suspended", "inactive", "private", "draft"}
REMOVED_PROFILE_SLUGS = {"adela-alba-iulia", "amanda-satu-mare", "elly-moldova-noua", "simona-moldova-veche"}


@dataclass
class Profile:
    path: str      # /escorte/<slug> or /creatoare/<slug>
    name: str
    city: str
    photo: str
    created_at: datetime | None = None
    whatsapp_confirmed: bool = False
    non_stop: bool = False
    services: list[str] | None = None
    face_deplasari: bool = False
    city_slug: str = ""
    all_services: list[str] | None = None


# ------------------------------------------------------------
# When to post
# ------------------------------------------------------------
def _in_day_window(moment):
    local = moment.astimezone(LOCAL_TZ)
    return (local.hour, local.minute) in POST_SLOT_TIMES or local.hour in POST_HOURS


def is_post_slot(moment):
    local = moment.astimezone(LOCAL_TZ)
    return (local.hour, local.minute) in POST_SLOT_TIMES


def next_post_time(now, posts_today=0, rng=None):
    """Return the next configured Bucharest-local posting slot."""
    local = now.astimezone(LOCAL_TZ)
    if posts_today >= POSTS_PER_DAY:
        target = (local + timedelta(days=1)).replace(
            hour=POST_SLOTS[0][0], minute=POST_SLOTS[0][1], second=0, microsecond=0
        )
    else:
        grace_start = local - timedelta(minutes=2)
        target = None
        for hour, minute, _kind in POST_SLOTS:
            candidate = local.replace(
                hour=hour, minute=minute, second=0, microsecond=0
            )
            if candidate >= grace_start:
                target = candidate
                break

        if target is None:
            target = (local + timedelta(days=1)).replace(
                hour=POST_SLOTS[0][0], minute=POST_SLOTS[0][1], second=0, microsecond=0
            )
    return target.astimezone(timezone.utc)

def due(now, next_at, last_post_at, last_human_at=None):
    """Post at the scheduled slot regardless of chat activity: the profile feed is a daily product surface."""
    return next_at is not None and now >= next_at and _in_day_window(now)


# ------------------------------------------------------------
# What to post
# ------------------------------------------------------------
def pick_profile(new, top, recommended, recently_posted, now, rng=random, require_whatsapp=False):
    """Pick a fresh profile, optionally requiring its WhatsApp contact to be confirmed."""
    def fresh(profiles):
        return [p for p in profiles if p.path not in recently_posted and p.photo
                and (not require_whatsapp or p.whatsapp_confirmed)]

    cutoff = now - timedelta(days=NEW_PROFILE_DAYS)
    new = [p for p in fresh(new) if p.created_at and p.created_at >= cutoff]
    if new:
        return "new", new[0]
    if top and fresh([top]):
        return "top", top
    candidates = fresh(recommended)[:10]
    if candidates:
        return "recommended", rng.choice(candidates)
    return None, None




@dataclass
class PromoPage:
    kind: str  # "city" or "service"
    path: str
    label: str
    count: int
    photo: str = ""  # representative profile photo for city promotions


SERVICE_PAGE_SLUGS = {
    "deplasari": ("Deplasări", "deplasari"),
    "showweb": ("Show Web", "show-web"),
    "dominare": ("Dominare", "dominare"),
    "duo": ("Duo", "duo"),
    "sexting": ("Sexting", "sexting"),
    "party": ("Party", "party"),
    "fantezii": ("Fantezii", "fantezii"),
    "masaj": ("Masaj", "masaj"),
    "gfe": ("GfE", "gfe"),
    "toys": ("Toys", "toys"),
    "content": ("Content", "content"),
}


def _slug(value):
    value = str(value or "").strip().lower().translate(str.maketrans({
        "ă": "a", "â": "a", "î": "i", "ș": "s", "ş": "s", "ț": "t", "ţ": "t",
    }))
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", value)).strip("-")


def build_promo_pages(profiles, minimum=11):
    """Build live city/service landing-page candidates from eligible public profiles."""
    cities = {}
    services = {}
    seen = set()
    for profile in profiles:
        if profile.path in seen:
            continue
        seen.add(profile.path)
        city_slug = _slug(profile.city_slug) or _slug(profile.city)
        city_name = profile.city.strip()
        if re.fullmatch(r"sector-?\d+", city_slug):
            city_slug, city_name = "bucuresti", "București"
        if city_slug in {"rosiori", "rosiori-de-vede"}:
            city_slug = "rosiorii-de-vede"
        if city_slug and city_name:
            entry = cities.setdefault(city_slug, {"label": city_name, "count": 0, "photos": []})
            entry["count"] += 1
            if profile.photo:
                entry["photos"].append(profile.photo)
        profile_services_seen = set()
        for raw in profile.all_services or []:
            service_key = _service_key(raw)
            service = SERVICE_PAGE_SLUGS.get(service_key)
            if service:
                label, slug = service
                profile_services_seen.add(slug)
        for slug in profile_services_seen:
            services[slug] = services.get(slug, 0) + 1

    pages = [
        PromoPage(
            "city", f"/{slug}", data["label"], data["count"],
            photo=random.choice(data["photos"]) if data["photos"] else "",
        )
        for slug, data in cities.items() if data["count"] >= minimum
    ]
    pages.extend(
        PromoPage("service", f"/escorte-{slug}", label, count)
        for slug, count in services.items() if count >= minimum
        for label in [next((value[0] for value in SERVICE_PAGE_SLUGS.values() if value[1] == slug), slug)]
    )
    return sorted(pages, key=lambda page: (-page.count, page.kind, page.label.casefold()))


def pick_promo_page(pages, recently_posted, rng=random):
    candidates = [page for page in pages if page.path not in recently_posted]
    if not candidates:
        candidates = list(pages)
    return rng.choice(candidates) if candidates else None


def promo_caption(page, rng=random):
    count = page.count
    if page.kind == "city":
        city = html.escape(page.label)
        variants = [
            f"📍 <b>Escorte în {city}</b>\nDescoperă {count} anunțuri active din {city} pe approape.ro. Vezi fotografiile, informațiile și detaliile publicate în fiecare profil.",
            f"❤️ <b>{city}: anunțuri și profile</b>\nCauți în {city}? Ai {count} anunțuri active într-un singur loc. Explorează profilele și alege ce ți se potrivește.",
            f"🔎 <b>Descoperă fetele din {city}</b>\nPe approape.ro găsești {count} anunțuri active pentru {city}. Intră pe pagină și consultă detaliile fiecărui profil.",
        ]
    else:
        label = html.escape(page.label)
        variants = [
            f"💋 <b>Escorte – {label}</b>\nDescoperă {count} anunțuri active în care este menționat serviciul {label}. Consultă fotografiile și detaliile publicate în fiecare profil.",
            f"✨ <b>Cauți {label}?</b>\nAm găsit {count} profile active pe approape.ro în care apare serviciul {label}. Vezi opțiunile și informațiile direct în anunțuri.",
            f"🔎 <b>Profile cu serviciul {label}</b>\nExplorează {count} anunțuri active asociate cu {label}. Toate detaliile și modalitățile de contact sunt în profile.",
        ]
    return rng.choice(variants)

def profile_url(profile):
    return f"{SITE}{profile.path}?{TRACKING}"


def profile_og_image_url(profile):
    source = urllib.parse.quote(profile.photo, safe="")
    return f"{SITE}/api/og-image?src={source}&v=2"


def profile_caption(kind, profile):
    name, city = html.escape(profile.name), html.escape(profile.city)
    where = f", {city}" if city else ""
    heading = {
        "new": "❤️ Profil nou pe approape.ro",
        "top": "🏆 Profil popular săptămâna trecută",
        "recommended": "❤️ Profil recomandat",
    }[kind]
    services = profile.services or []
    service_line = f"\n💋 {html.escape(services[0])}" if services else ""
    travel_line = "\n🚗 Face deplasări" if profile.face_deplasari else ""
    nonstop_line = "\n⏰ Non-stop" if profile.non_stop else ""
    contact = "\n📲 Confirmare WhatsApp" if profile.whatsapp_confirmed else ""
    return (
        f"{heading}\n<b>{name}{where}</b>"
        f"{travel_line}{nonstop_line}{service_line}{contact}"
    )


# ------------------------------------------------------------
# Reading the site (public data only)
# ------------------------------------------------------------
def _value(field):
    """A Firestore REST value as plain Python."""
    if not field:
        return None
    kind, value = next(iter(field.items()))
    if kind == "arrayValue":
        return [_value(v) for v in value.get("values", [])]
    if kind == "mapValue":
        return {k: _value(v) for k, v in value.get("fields", {}).items()}
    if kind == "timestampValue":
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    if kind == "nullValue":
        return None
    return value


def first_photo(fields):
    for item in fields.get("photos") or []:
        if isinstance(item, str) and item.startswith("http"):
            return item
        if isinstance(item, dict):
            for key in PHOTO_KEYS:
                if str(item.get(key, "")).startswith("http"):
                    return item[key]
    for key in ("photoURL", "profilePhotoUrl", "photoUrl"):
        if str(fields.get(key) or "").startswith("http"):
            return fields[key]
    return ""


def _service_key(value):
    normalized = str(value or "").lower().translate(str.maketrans({
        "ă": "a", "â": "a", "î": "i", "ș": "s", "ş": "s", "ț": "t", "ţ": "t",
    }))
    return re.sub(r"[^a-z0-9]+", "", normalized)


def profile_services(raw_services):
    """Return selected public services with Telegram-specific display labels."""
    if not isinstance(raw_services, list):
        return []
    labels = {"duo": "3some", "threesome": "3some", "3some": "3some", "anal": "Full"}
    output, seen = [], set()
    for raw in raw_services:
        if not isinstance(raw, str):
            continue
        value = re.sub(r"[-_]+", " ", raw).strip()
        if not value:
            continue
        key = _service_key(value)
        if key in {"deplasare", "deplasari"}:
            continue
        label = labels.get(key, value)
        if label.casefold() not in seen:
            seen.add(label.casefold())
            output.append(label)
            break
    return output


def has_travel_option(raw_services):
    """Travel is represented by the Deplasări service in the public profile."""
    if not isinstance(raw_services, list):
        return False
    return any(_service_key(value) in {"deplasare", "deplasari"}
               for value in raw_services if isinstance(value, str))

def profile_from_fields(fields):
    slug = str(fields.get("slug") or "").strip()
    if not slug:
        return None
    prefix = "creatoare" if fields.get("role") == "creatoare" else "escorte"
    return Profile(
        path=f"/{prefix}/{slug}",
        name=str(fields.get("displayName") or "").strip(),
        city=str(fields.get("currentCity") or fields.get("creatorCity") or fields.get("address") or "").strip(),
        photo=first_photo(fields),
        created_at=fields.get("createdAt"),
        whatsapp_confirmed=fields.get("whatsappConfirmed") is True,
        non_stop=(fields.get("ownerIsNonStop") if fields.get("ownerIsNonStop") is not None else fields.get("isNonStop")) is True,
        services=profile_services(fields.get("services")),
        face_deplasari=has_travel_option(fields.get("services")),
        city_slug=str(fields.get("citySlug") or "").strip(),
        all_services=[v.strip() for v in (fields.get("services") if isinstance(fields.get("services"), list) else []) if isinstance(v, str) and v.strip()],
    )


def is_indexable_profile(fields):
    """Mirror the public-profile quality gate used by Nearby's sitemap generator."""
    slug = str(fields.get("slug") or "").strip().lower()
    role = str(fields.get("role") or "").strip().lower()
    bio = re.sub(r"\s+", " ", str(fields.get("bio") or "")).strip()
    city = str(fields.get("citySlug") or fields.get("currentCity") or
               fields.get("creatorCity") or fields.get("address") or "").strip()
    if not slug or slug in REMOVED_PROFILE_SLUGS:
        return False
    if role in {"client", "admin"}:
        return False
    if any(str(fields.get(k) or "").strip().lower() in BLOCKED_PROFILE_VALUES
           for k in ("status", "profileStatus", "visibility")):
        return False
    if not str(fields.get("displayName") or "").strip():
        return False
    if not first_photo(fields):
        return False
    if len(bio) < MIN_INDEXABLE_BIO_LENGTH or not city:
        return False
    return True


def is_listed_now(fields, now):
    """Mirror sitemap visibility rules plus live flags that can change after a build."""
    if not is_indexable_profile(fields):
        return False
    if fields.get("isActive") is False:
        return False
    if any(fields.get(k) for k in ("isHidden", "isDeleted", "banned", "suspended", "disabled", "deletedAt")):
        return False
    if any(str(fields.get(k) or "").strip().lower() in BLOCKED_PROFILE_VALUES
           for k in ("status", "profileStatus", "visibility")):
        return False
    if fields.get("awayMode"):
        until = fields.get("awayUntil")
        if not isinstance(until, datetime) or until > now:
            return False  # she is away: her contacts answer with a holiday note
    return True


def sitemap_paths(xml):
    return {m.group(1) for m in re.finditer(r"<loc>https://www\.approape\.ro(/[^<]+)</loc>", xml)}


QUERY_FIELDS = ["slug", "displayName", "role", "photos", "photoURL", "profilePhotoUrl", "photoUrl",
                "bio", "citySlug", "address", "currentCity", "creatorCity", "createdAt", "isActive",
                "isHidden", "isDeleted", "banned", "suspended", "disabled", "deletedAt", "status",
                "profileStatus", "visibility", "awayMode", "awayUntil", "source", "whatsappConfirmed", "isNonStop", "ownerIsNonStop", "services", "updatedAt"]


FIRESTORE_COLLECTION = (
    "https://firestore.googleapis.com/v1/projects/approape-bed86"
    "/databases/(default)/documents/escorts"
)


async def _query_all_escorts(client, order_field=None, whatsapp_confirmed=None, page_size=1000):
    """Read public escort documents using Firestore listDocuments pagination.

    listDocuments avoids the StructuredQuery validation/index errors returned by
    runQuery here. Filtering and ordering are applied locally to the bounded result.
    """
    rows = []
    page_token = None
    for _ in range(50):  # safety ceiling: 50,000 documents
        params = {"pageSize": min(max(int(page_size), 1), 1000)}
        if page_token:
            params["pageToken"] = page_token
        resp = await client.get(FIRESTORE_COLLECTION, params=params)
        if resp.is_error:
            log.error("Firestore listDocuments failed (%s): %s",
                      resp.status_code, resp.text[:1500])
        resp.raise_for_status()
        payload = resp.json()
        for document in payload.get("documents", []):
            fields = document.get("fields", {})
            rows.append({k: _value(v) for k, v in fields.items()})
        page_token = payload.get("nextPageToken")
        if not page_token:
            break
    else:
        log.warning("Firestore profile scan reached its 50,000-document safety ceiling")

    if whatsapp_confirmed is True:
        rows = [row for row in rows if row.get("whatsappConfirmed") is True]
    if order_field:
        rows.sort(key=lambda row: (
            row.get(order_field) is not None,
            row.get(order_field) or datetime.min.replace(tzinfo=timezone.utc),
        ), reverse=True)
    return rows


async def _query_escorts(client, limit, order_field=None, slug=None, whatsapp_confirmed=None, offset=0):
    """Compatibility helper for one filtered/sorted slice of public escort documents."""
    rows = await _query_all_escorts(
        client, order_field=order_field, whatsapp_confirmed=whatsapp_confirmed
    )
    if slug:
        rows = [row for row in rows if row.get("slug") == slug]
    return rows[offset:offset + limit]


async def fetch_site_profiles(now):
    """(new, top, recommended, promo_pages) using the site public-profile eligibility rules.

    The public Firestore collection is the source of profile data. We deliberately do
    not fetch Cloudflare-protected sitemap files; their quality/visibility gate is
    mirrored by is_indexable_profile() and is_listed_now().
    """
    async with httpx.AsyncClient(timeout=15) as client:
        def usable(rows, claimed_only=False):
            profiles = []
            for fields in rows:
                if claimed_only and fields.get("source") != "claimed":
                    continue
                if not is_listed_now(fields, now):
                    continue
                profile = profile_from_fields(fields)
                if profile:
                    profiles.append(profile)
            return profiles

        # One Firestore scan supplies all pools. Re-reading the full collection for
        # createdAt, updatedAt, WhatsApp and the weekly top would multiply reads on
        # every hourly profile post.
        rows = await _query_all_escorts(client, order_field="createdAt")
        new = usable(rows)
        updated_rows = sorted(
            rows,
            key=lambda row: (
                row.get("updatedAt") is not None,
                row.get("updatedAt") or datetime.min.replace(tzinfo=timezone.utc),
            ),
            reverse=True,
        )
        # Recommended: profiles their owners keep up to date, never imported ones.
        recommended = usable(updated_rows, claimed_only=True)
        # Contact-confirmed profiles are an independent candidate pool.
        confirmed = [profile for profile in new if profile.whatsapp_confirmed]
        known_paths = {profile.path for profile in recommended}
        recommended.extend(profile for profile in confirmed if profile.path not in known_paths)

        top = None
        try:
            resp = await client.get(f"{SITE}/api/top-weekly")
            resp.raise_for_status()
            path = ((resp.json().get("currentWeek") or {}).get("top") or {}).get("profilePath") or ""
            if path:
                top = next((profile for profile in new if profile.path == path), None)
        except Exception:
            top = None  # the ranking is optional; other profile pools still work
        promo_pages = build_promo_pages(new)
        return new, top, recommended, promo_pages
