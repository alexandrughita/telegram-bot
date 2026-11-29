"""Seven daily profile spotlights from approape.ro, including profile service and contact details.

The bot cannot wake itself on Render Free, so an external cron calls /tick every few
minutes; each call keeps the service awake and asks `due` whether it is time to post.
"""
import html
import logging
import random
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx

SITE = "https://www.approape.ro"
log = logging.getLogger("telegram-bot.posts")
LOCAL_TZ = ZoneInfo("Europe/Bucharest")
# Seven profile spotlights per Bucharest calendar day; quiet hours remain 01:00–10:00.
DAY_START_HOUR = 10
DAY_END_HOUR = 1
POSTS_PER_DAY = 7
POST_HOURS = (11, 13, 15, 17, 19, 21, 23)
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


# ------------------------------------------------------------
# When to post
# ------------------------------------------------------------
def _in_day_window(moment):
    hour = moment.astimezone(LOCAL_TZ).hour
    if DAY_START_HOUR < DAY_END_HOUR:
        return DAY_START_HOUR <= hour < DAY_END_HOUR
    return hour >= DAY_START_HOUR or hour < DAY_END_HOUR


def next_post_time(now, posts_today=0, rng=random):
    """Return the next fixed daily slot in Bucharest time.

    A 20-minute grace period lets a frequent external /tick catch a slot even if
    its saved timestamp came from an older schedule or the tick arrives slightly late.
    The post count is used only for the daily cap, not to infer the clock slot.
    """
    local = now.astimezone(LOCAL_TZ)
    if posts_today >= POSTS_PER_DAY:
        target = (local + timedelta(days=1)).replace(
            hour=POST_HOURS[0], minute=0, second=0, microsecond=0
        )
    else:
        grace_start = local - timedelta(minutes=20)
        target = None
        for hour in POST_HOURS:
            candidate = local.replace(hour=hour, minute=0, second=0, microsecond=0)
            if candidate >= grace_start:
                target = candidate
                break

        if target is None:
            target = (local + timedelta(days=1)).replace(
                hour=POST_HOURS[0], minute=0, second=0, microsecond=0
            )

    # Keep a small randomized offset after each scheduled slot to spread
    # automated posts naturally instead of publishing at an exact minute.
    target += timedelta(minutes=int(rng.random() * 21))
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


def profile_url(profile):
    return f"{SITE}{profile.path}?{TRACKING}"


def profile_caption(kind, profile):
    name, city = html.escape(profile.name), html.escape(profile.city)
    where = f", {city}" if city else ""
    heading = {
        "new": "❤️ Profil nou pe approape.ro",
        "top": "🏆 Profil popular săptămâna trecută",
        "recommended": "❤️ Profil recomandat approape.ro",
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
    """(new, top, recommended) using the same public-profile eligibility rules as the site.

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

        new = usable(await _query_all_escorts(client, order_field="createdAt"))
        # Recommended: profiles their owners keep up to date, never imported ones.
        # Filtered here rather than in the query, which would need a composite index.
        recommended = usable(await _query_all_escorts(client, order_field="updatedAt"), claimed_only=True)
        # Contact-confirmed profiles are an independent candidate pool: do not let the
        # claimed-only recommendation filter make the daily confirmed-contact slot impossible.
        confirmed = usable(await _query_all_escorts(client, whatsapp_confirmed=True))
        known_paths = {profile.path for profile in recommended}
        recommended.extend(profile for profile in confirmed if profile.path not in known_paths)

        top = None
        try:
            resp = await client.get(f"{SITE}/api/top-weekly")
            resp.raise_for_status()
            path = ((resp.json().get("currentWeek") or {}).get("top") or {}).get("profilePath") or ""
            if path:
                rows = await _query_escorts(client, 1, slug=path.rsplit("/", 1)[-1])
                top = next((p for p in usable(rows) if p.path == path), None)
        except Exception:
            top = None  # the ranking is optional; other profile pools still work
        return new, top, recommended
