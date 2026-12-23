import random
from datetime import datetime, timedelta, timezone

import posts
from posts import Profile

UTC = timezone.utc


def local(hour, minute=0, day=5):
    return datetime(2026, 10, day, hour, minute, tzinfo=posts.LOCAL_TZ).astimezone(UTC)


class FixedRandom:
    def __init__(self, value):
        self.value = value

    def random(self):
        return self.value

    def choice(self, items):
        return items[0]


def test_seven_daily_slots_are_bucharest_local_time():
    slots = ((0, 3), (12, 3), (14, 2), (16, 9), (18, 11), (20, 1), (22, 5))
    for hour, minute in slots:
        assert posts.next_post_time(local(hour, 0), rng=FixedRandom(0)) == local(hour, minute)
    assert posts.next_post_time(local(8, 59), rng=FixedRandom(0)) == local(12, 3)
    assert posts.next_post_time(local(11, 0), rng=FixedRandom(0)) == local(12, 3)
    assert posts.next_post_time(local(14, 3), rng=FixedRandom(0)) == local(14, 2)
    assert posts.next_post_time(local(20, 22), rng=FixedRandom(0)) == local(22, 5)
    assert posts.next_post_time(local(23, 0), rng=FixedRandom(0)) == local(0, 3, day=6)
    assert posts.next_post_time(local(0, 4), rng=FixedRandom(0)) == local(0, 3)
    assert posts.next_post_time(local(22, 6), 7, FixedRandom(0)) == local(0, 3, day=6)


def test_slots_keep_their_configured_minutes_and_two_minute_grace():
    assert posts.next_post_time(local(14, 0), rng=FixedRandom(0)) == local(14, 2)
    assert posts.next_post_time(local(14, 3), rng=FixedRandom(0)) == local(14, 2)
    assert posts.next_post_time(local(14, 5), rng=FixedRandom(0)) == local(16, 9)
    assert posts.next_post_time(local(16, 9), rng=FixedRandom(0.999)) == local(16, 9)
    assert posts.is_post_slot(local(22, 5))
    assert not posts.is_post_slot(local(22, 3))


def test_due_needs_only_the_scheduled_time_and_active_hours():
    now = local(14)
    earlier = now - timedelta(hours=1)
    assert posts.due(now, earlier, last_post_at=earlier, last_human_at=None)
    assert not posts.due(now, now + timedelta(minutes=1), None, earlier)
    assert not posts.due(local(2), local(1), None, local(1))
    assert posts.due(local(12, 3), local(11), None, local(11))
    assert posts.due(local(0, 30), local(0), None, None)


def profile(path, created=None, photo="https://x/p.webp", confirmed=False):
    return Profile(path=path, name="Ana", city="Cluj", photo=photo,
                   created_at=created, whatsapp_confirmed=confirmed)



def test_city_and_service_promo_pages_require_more_than_ten_listings():
    profiles = []
    for i in range(11):
        p = profile(f"/escorte/city-{i}", photo=f"https://x/city-{i}.webp")
        p.city = "Timișoara"
        p.city_slug = "timisoara"
        p.all_services = ["Masaj", "GfE", "Duo"]
        profiles.append(p)
    p = profile("/escorte/other-city")
    p.city = "Arad"
    p.city_slug = "arad"
    p.all_services = ["Dominare"]
    profiles.append(p)

    pages = posts.build_promo_pages(profiles)
    by_path = {page.path: page.count for page in pages}
    assert by_path["/timisoara"] == 11
    city_page = next(page for page in pages if page.path == "/timisoara")
    assert city_page.photo.startswith("https://x/city-")
    assert city_page.photo.endswith(".webp")
    assert by_path["/escorte-masaj"] == 11
    assert by_path["/escorte-gfe"] == 11
    assert by_path["/escorte-duo"] == 11
    assert "/arad" not in by_path
    assert "/escorte-dominare" not in by_path


def test_city_and_service_promo_posts_have_different_copy():
    city = posts.PromoPage("city", "/timisoara", "Timișoara", 18)
    service = posts.PromoPage("service", "/escorte-masaj", "Masaj", 14)
    assert "Timișoara" in posts.promo_caption(city, FixedRandom(0))
    assert "18 anunțuri active" in posts.promo_caption(city, FixedRandom(0))
    assert "Masaj" in posts.promo_caption(service, FixedRandom(0))
    assert "14 anunțuri active" in posts.promo_caption(service, FixedRandom(0))

def test_profile_posts_use_branded_og_image_url():
    p = profile("/escorte/ana", photo="https://firebasestorage.googleapis.com/v0/b/example/o/a%20b.jpg?alt=media&token=abc")
    assert posts.profile_og_image_url(p) == (
        "https://www.approape.ro/api/og-image?src="
        "https%3A%2F%2Ffirebasestorage.googleapis.com%2Fv0%2Fb%2Fexample%2Fo%2Fa%2520b.jpg%3Falt%3Dmedia%26token%3Dabc&v=2"
    )


def test_profile_order_new_then_top_then_recommended():
    now = local(12)
    new = [profile("/escorte/nou", created=now - timedelta(days=3))]
    top = profile("/escorte/top")
    rec = [profile("/escorte/rec")]
    assert posts.pick_profile(new, top, rec, set(), now, FixedRandom(0)) == ("new", new[0])
    assert posts.pick_profile(new, top, rec, {"/escorte/nou"}, now, FixedRandom(0)) == ("top", top)
    assert posts.pick_profile(new, top, rec, {"/escorte/nou", "/escorte/top"}, now, FixedRandom(0)) == ("recommended", rec[0])
    assert posts.pick_profile(new, top, rec, {"/escorte/nou", "/escorte/top", "/escorte/rec"}, now) == (None, None)


def test_contact_confirmation_is_required_when_requested():
    now = local(12)
    unconfirmed = profile("/escorte/fara", created=now - timedelta(days=1))
    confirmed = profile("/escorte/confirmat", created=now - timedelta(days=1), confirmed=True)
    assert posts.pick_profile([unconfirmed, confirmed], None, [], set(), now,
                              FixedRandom(0), require_whatsapp=True) == ("new", confirmed)
    assert posts.pick_profile([unconfirmed], None, [], set(), now,
                              require_whatsapp=True) == (None, None)


def test_old_or_photoless_profiles_are_not_new():
    now = local(12)
    old = profile("/escorte/vechi", created=now - timedelta(days=40))
    no_photo = profile("/escorte/fara-poza", created=now, photo="")
    assert posts.pick_profile([old, no_photo], None, [], set(), now) == (None, None)


def test_caption_marks_confirmed_contact_and_tracks_the_link():
    caption = posts.profile_caption("new", profile("/creatoare/ana", confirmed=True))
    assert "Confirmare WhatsApp" in caption
    assert "Ia legătura cu ea" not in caption
    assert "<a href=" not in caption
    assert "❤️ Profil nou" in caption


def test_caption_includes_service_travel_nonstop_and_confirmation_only_when_present():
    p = profile("/escorte/alina", confirmed=True)
    p.services = ["3some"]
    p.face_deplasari = True
    p.non_stop = True
    caption = posts.profile_caption("recommended", p)
    assert "🚗 Face deplasări" in caption
    assert "⏰ Non-stop" in caption
    assert "💋 3some" in caption
    assert "📲 Confirmare WhatsApp" in caption

    p.services = []
    p.face_deplasari = False
    p.non_stop = False
    p.whatsapp_confirmed = False
    caption = posts.profile_caption("recommended", p)
    assert "Face deplasări" not in caption
    assert "Non-stop" not in caption
    assert "💋" not in caption
    assert "Confirmare WhatsApp" not in caption
    assert caption.startswith("❤️ Profil recomandat\n")
    assert "Profil recomandat approape.ro" not in caption


def test_service_labels_map_duo_to_3some_and_anal_to_full_and_keep_first_only():
    assert posts.profile_services(["Duo", "Masaj", "Anal"]) == ["3some"]
    assert posts.profile_services(["Anal", "Duo"]) == ["Full"]
    assert posts.profile_services(["Deplasări", "Masaj", "Anal"]) == ["Masaj"]
    assert posts.has_travel_option(["Masaj", "Deplasări"])
    assert not posts.has_travel_option(["Masaj", "Anal"])
    assert posts.profile_services(None) == []

def test_firestore_fields_become_a_profile():
    fields = {"slug": "ana", "role": "creatoare", "displayName": " Ana ", "currentCity": "Iași",
              "photos": [{"url": "https://x/1.webp"}, "https://x/2.webp"], "whatsappConfirmed": True,
              "isNonStop": False, "ownerIsNonStop": True, "services": ["Duo", "Masaj", "Anal", "Deplasări"]}
    p = posts.profile_from_fields(fields)
    assert (p.path, p.name, p.city, p.photo, p.whatsapp_confirmed) == (
        "/creatoare/ana", "Ana", "Iași", "https://x/1.webp", True)
    assert p.non_stop is True
    assert p.services == ["3some"]
    assert p.face_deplasari is True


def eligible_fields(**overrides):
    fields = {
        "slug": "ana", "role": "escorte", "displayName": "Ana",
        "photoURL": "https://x/p.webp", "bio": "Descriere suficient de lunga " * 3,
        "citySlug": "cluj", "isActive": True,
    }
    fields.update(overrides)
    return fields


def test_sitemap_eligibility_requires_public_quality_profile():
    now = local(12)
    assert posts.is_indexable_profile(eligible_fields())
    assert not posts.is_indexable_profile(eligible_fields(bio="prea scurt"))
    assert not posts.is_indexable_profile(eligible_fields(photoURL=""))
    assert not posts.is_indexable_profile(eligible_fields(citySlug=""))
    assert not posts.is_indexable_profile(eligible_fields(role="client"))
    assert not posts.is_indexable_profile(eligible_fields(slug="adela-alba-iulia"))
    assert not posts.is_indexable_profile(eligible_fields(status="private"))
    assert posts.is_listed_now(eligible_fields(), now)


def test_away_hidden_or_inactive_profiles_are_skipped():
    now = local(12)
    base = eligible_fields()
    assert not posts.is_listed_now({**base, "isHidden": True}, now)
    assert not posts.is_listed_now({**base, "isActive": False}, now)
    assert not posts.is_listed_now({**base, "awayMode": True}, now)
    assert not posts.is_listed_now({**base, "awayMode": True, "awayUntil": now + timedelta(days=1)}, now)
    assert posts.is_listed_now({**base, "awayMode": True, "awayUntil": now - timedelta(days=1)}, now)




def test_firestore_candidate_scan_reads_multiple_pages(monkeypatch):
    calls = []

    class FakeResponse:
        is_error = False
        status_code = 200
        text = ""

        def __init__(self, payload):
            self.payload = payload

        def raise_for_status(self):
            pass

        def json(self):
            return self.payload

    class DummyClient:
        async def get(self, url, params):
            calls.append(params.copy())
            if len(calls) == 1:
                return FakeResponse({
                    "documents": [
                        {"fields": {"slug": {"stringValue": f"profile-{i}"}}}
                        for i in range(2)
                    ],
                    "nextPageToken": "next-page",
                })
            return FakeResponse({
                "documents": [
                    {"fields": {"slug": {"stringValue": "last-profile"}}}
                ]
            })

    import asyncio
    rows = asyncio.run(posts._query_all_escorts(DummyClient(), page_size=2))
    assert calls == [{"pageSize": 2}, {"pageSize": 2, "pageToken": "next-page"}]
    assert [row["slug"] for row in rows] == ["profile-0", "profile-1", "last-profile"]


def test_firestore_candidate_scan_filters_and_sorts_locally(monkeypatch):
    import asyncio

    class FakeResponse:
        is_error = False
        status_code = 200
        text = ""

        def raise_for_status(self):
            pass

        def json(self):
            return {
                "documents": [
                    {"fields": {"slug": {"stringValue": "older"},
                                "createdAt": {"timestampValue": "2026-01-01T00:00:00Z"},
                                "whatsappConfirmed": {"booleanValue": True}}},
                    {"fields": {"slug": {"stringValue": "newer"},
                                "createdAt": {"timestampValue": "2026-02-01T00:00:00Z"},
                                "whatsappConfirmed": {"booleanValue": False}}},
                ]
            }

    class DummyClient:
        async def get(self, url, params):
            return FakeResponse()

    rows = asyncio.run(posts._query_all_escorts(
        DummyClient(), order_field="createdAt", whatsapp_confirmed=True
    ))
    assert [row["slug"] for row in rows] == ["older"]
