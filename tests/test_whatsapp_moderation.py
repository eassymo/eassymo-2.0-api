"""Tests for transcript cache, moderation repositories, and moderation service."""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from app.repositories import WhatsappAudioTranscriptCacheRepository as cache_repo
from app.repositories import WhatsappModerationRepository as mod_repo
from app.repositories import WhatsappUsageRepository as usage_repo
from app.services.WhatsappModerationService import (
    ModerationDecision,
    WhatsappModerationService,
    has_commercial_signal,
    mask_terms_in_text,
    normalize_for_moderation,
)


def _match_filter(doc: dict, flt: dict) -> bool:
    for key, cond in flt.items():
        if key == "$or":
            if not any(_match_filter(doc, branch) for branch in cond):
                return False
            continue
        val = doc.get(key)
        if isinstance(cond, dict):
            for op, target in cond.items():
                if op == "$exists":
                    if bool(key in doc) != bool(target):
                        return False
                elif op == "$lt":
                    if val is None or not (val < target):
                        return False
                elif op == "$lte":
                    if val is None or not (val <= target):
                        return False
                elif op == "$gt":
                    if val is None or not (val > target):
                        return False
                elif op == "$ne":
                    if val == target:
                        return False
                else:
                    raise AssertionError(f"Unsupported operator: {op}")
        else:
            if val != cond:
                return False
    return True


class _FakeUpdateResult:
    def __init__(self, modified_count=0, upserted_id=None):
        self.modified_count = modified_count
        self.upserted_id = upserted_id


class _FakeCursor(list):
    def sort(self, field, direction):
        reverse = direction < 0
        return _FakeCursor(
            sorted(
                self,
                key=lambda d: (d.get(field) is not None, d.get(field)),
                reverse=reverse,
            )
        )

    def skip(self, n):
        return _FakeCursor(self[n:])

    def limit(self, n):
        return _FakeCursor(self[:n])


class _FakeCollection:
    def __init__(self, key_fields=None):
        self.docs = []
        self.indexes = []
        self.key_fields = key_fields

    def create_index(self, keys, **kwargs):
        self.indexes.append((keys, kwargs))

    def find_one(self, flt):
        for doc in self.docs:
            if _match_filter(doc, flt):
                return dict(doc)
        return None

    def find(self, flt=None):
        flt = flt or {}
        return _FakeCursor([dict(d) for d in self.docs if _match_filter(d, flt)])

    def count_documents(self, flt=None):
        flt = flt or {}
        return sum(1 for d in self.docs if _match_filter(d, flt))

    def insert_one(self, doc):
        entry = dict(doc)
        entry.setdefault("_id", f"id_{len(self.docs) + 1}")
        self.docs.append(entry)
        return MagicMock(inserted_id=entry["_id"])

    def update_one(self, flt, update, upsert=False):
        target = None
        for doc in self.docs:
            if _match_filter(doc, flt):
                target = doc
                break
        if target is None:
            if not upsert:
                return _FakeUpdateResult(modified_count=0)
            target = {}
            for k, v in flt.items():
                if not k.startswith("$") and not isinstance(v, dict):
                    target[k] = v
            target.setdefault("_id", target.get("phone_e164") or f"id_{len(self.docs) + 1}")
            for k, v in (update.get("$setOnInsert") or {}).items():
                target.setdefault(k, v)
            for k, v in (update.get("$set") or {}).items():
                target[k] = v
            for k, v in (update.get("$push") or {}).items():
                arr = list(target.get(k) or [])
                if isinstance(v, dict) and "$each" in v:
                    arr.extend(v["$each"])
                    if "$slice" in v and v["$slice"] < 0:
                        arr = arr[v["$slice"]:]
                else:
                    arr.append(v)
                target[k] = arr
            for k in (update.get("$unset") or {}):
                target.pop(k, None)
            self.docs.append(target)
            return _FakeUpdateResult(modified_count=0, upserted_id=target["_id"])

        for k, v in (update.get("$set") or {}).items():
            target[k] = v
        for k, v in (update.get("$push") or {}).items():
            arr = list(target.get(k) or [])
            if isinstance(v, dict) and "$each" in v:
                arr.extend(v["$each"])
                if "$slice" in v and v["$slice"] < 0:
                    arr = arr[v["$slice"]:]
            else:
                arr.append(v)
            target[k] = arr
        for k in (update.get("$unset") or {}):
            target.pop(k, None)
        return _FakeUpdateResult(modified_count=1)


class _FakeDb:
    def __init__(self):
        self.cols = {}

    def __getitem__(self, name):
        if name not in self.cols:
            self.cols[name] = _FakeCollection()
        return self.cols[name]


@pytest.fixture
def fake_db():
    db = _FakeDb()
    cache_repo._indexes_ready = False
    mod_repo._indexes_ready = False
    yield db
    cache_repo._indexes_ready = False
    mod_repo._indexes_ready = False


# --- Transcript cache repository -------------------------------------------

def test_transcript_cache_get_put_and_indexes(fake_db):
    with patch.object(cache_repo, "database") as mock_db:
        mock_db.db = fake_db
        assert cache_repo.get("g1", "sha1") is None

        cache_repo.put(
            "g1",
            "sha1",
            {
                "text": "balatas delanteras para Jetta 2015",
                "seconds": 4.2,
                "cut": False,
                "provider": "openai",
                "model": "whisper-large-v3-turbo",
                "extra_ignored": "nope",
            },
        )
        got = cache_repo.get("g1", "sha1")
        assert got == {
            "text": "balatas delanteras para Jetta 2015",
            "seconds": 4.2,
            "cut": False,
            "provider": "openai",
            "model": "whisper-large-v3-turbo",
        }
        # Tenant isolation: another group does not see g1's cached transcript.
        assert cache_repo.get("g2", "sha1") is None

        # Empty keys are safe no-ops.
        cache_repo.put("", "sha2", {"text": "x"})
        cache_repo.put("g1", "", {"text": "x"})
        assert cache_repo.get("", "sha1") is None
        assert cache_repo.get("g1", "") is None

        col = fake_db[cache_repo.COLLECTION]
        assert len(col.indexes) == 2
        unique_idx = next(idx for idx in col.indexes if idx[1].get("unique"))
        ttl_idx = next(idx for idx in col.indexes if "expireAfterSeconds" in idx[1])
        assert unique_idx[0] == [("group_id", 1), ("audio_sha256", 1)]
        assert ttl_idx[0] == [("created_at", 1)]
        assert ttl_idx[1]["expireAfterSeconds"] == 7 * 86400


def test_transcript_cache_fails_open_on_db_error(caplog):
    bad_col = MagicMock()
    bad_col.find_one.side_effect = RuntimeError("mongo down")
    bad_col.update_one.side_effect = RuntimeError("mongo down")
    with patch.object(cache_repo, "_col", return_value=bad_col), \
         patch.object(cache_repo, "ensure_indexes"), \
         caplog.at_level("WARNING"):
        assert cache_repo.get("g1", "sha1") is None
        cache_repo.put("g1", "sha1", {"text": "ok", "seconds": 1.0})
    assert len(caplog.records) >= 2


# --- Moderation rules repository -------------------------------------------

def test_moderation_rules_defaults_set_and_audit(fake_db):
    with patch.object(mod_repo, "database") as mock_db, \
         patch.object(usage_repo, "write_audit") as audit:
        mock_db.db = fake_db
        defaults = mod_repo.get_rules()
        assert "puto" in defaults["severe_terms"]
        assert "pendejo" in defaults["casual_terms"]
        assert "madre" not in defaults["casual_terms"]
        assert "ah" in defaults["non_lexical_tokens"]

        updated = mod_repo.set_rules(
            {
                "severe_terms": ["  Puto ", "puto", "", "amenaza nueva"],
                "casual_terms": ["PENDEJO", "chafa", "  "],
                "non_lexical_tokens": ["Ah", "uhh", ""],
            },
            actor_uid="admin_1",
        )
        assert updated["severe_terms"] == ["puto", "amenaza nueva"]
        assert updated["casual_terms"] == ["pendejo", "chafa"]
        assert updated["non_lexical_tokens"] == ["ah", "uhh"]

        audit.assert_called_once()
        actor, action, target, before, after = audit.call_args[0]
        assert actor == "admin_1"
        assert action == "moderation_rules.update"
        assert target == "global"
        assert before["severe_terms"] == defaults["severe_terms"]
        assert after == updated


def test_moderation_events_indexes_truncation_and_pagination(fake_db):
    now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    with patch.object(mod_repo, "database") as mock_db:
        mock_db.db = fake_db
        long_snippet = "x" * 240
        mod_repo.log_event(
            {
                "phone_e164": "+5215512345678",
                "phone_masked": "***5678",
                "group_id": "g1",
                "category": "abuse_severe",
                "action": "rejected",
                "snippet": long_snippet,
                "created_at": now,
            }
        )
        mod_repo.log_event(
            {
                "phone_e164": "+5215599998888",
                "phone_masked": "***8888",
                "group_id": "g2",
                "category": "profanity_masked",
                "action": "masked",
                "snippet": "no mames balatas",
                "created_at": now + timedelta(seconds=10),
            }
        )
        res = mod_repo.list_events(page=1, page_size=10)
        assert res["total"] == 2
        assert len(res["items"]) == 2
        assert res["items"][0]["category"] == "profanity_masked"
        assert len(res["items"][1]["snippet"]) == 160

        filtered = mod_repo.list_events(page=1, page_size=10, group_id="g1", category="abuse_severe")
        assert filtered["total"] == 1
        assert filtered["items"][0]["group_id"] == "g1"

        events_col = fake_db[mod_repo.EVENTS_COLLECTION]
        ttl_idx = next(idx for idx in events_col.indexes if "expireAfterSeconds" in idx[1])
        assert ttl_idx[0] == [("created_at", 1)]
        assert ttl_idx[1]["expireAfterSeconds"] == 30 * 86400


# --- Phone state, rolling audio counts, strike/mute escalation -------------

def test_rolling_audio_hits_and_window_counts(fake_db):
    base = datetime(2026, 12, 28, 15, 0, tzinfo=timezone.utc)
    phone = "+5215511112222"
    with patch.object(mod_repo, "database") as mock_db:
        mock_db.db = fake_db
        mod_repo.record_audio_hit(phone, base - timedelta(hours=25))  # pruned (> 24h)
        mod_repo.record_audio_hit(phone, base - timedelta(minutes=30))
        mod_repo.record_audio_hit(phone, base - timedelta(minutes=5))
        mod_repo.record_audio_hit(phone, base - timedelta(minutes=1))

        assert mod_repo.count_audio_in_window(phone, 600, base) == 2
        assert mod_repo.count_audio_in_window(phone, 86400, base) == 3

        state = mod_repo.get_phone_state(phone)
        assert len(state["audio_hits"]) == 4


def test_strike_escalation_30m_then_24h_and_notify_once(fake_db):
    base = datetime(2026, 12, 28, 16, 0, tzinfo=timezone.utc)
    phone = "+5215533334444"
    with patch.object(mod_repo, "database") as mock_db:
        mock_db.db = fake_db
        # Stale strike older than 15 min must be pruned.
        s0 = mod_repo.record_strike(
            phone,
            group_id="g1",
            uid="u1",
            reason="non_speech",
            threshold=3,
            mute_first_seconds=1800,
            mute_repeat_seconds=86400,
            now=base - timedelta(minutes=20),
        )
        assert s0["action"] == "strike"
        assert s0["should_notify"] is False

        s1 = mod_repo.record_strike(
            phone, group_id="g1", uid="u1", reason="non_speech",
            threshold=3, mute_first_seconds=1800, mute_repeat_seconds=86400, now=base,
        )
        assert s1["action"] == "strike"
        s2 = mod_repo.record_strike(
            phone, group_id="g1", uid="u1", reason="abuse_only",
            threshold=3, mute_first_seconds=1800, mute_repeat_seconds=86400,
            now=base + timedelta(minutes=2),
        )
        assert s2["action"] == "strike"
        s3 = mod_repo.record_strike(
            phone, group_id="g1", uid="u1", reason="abuse_severe",
            threshold=3, mute_first_seconds=1800, mute_repeat_seconds=86400,
            now=base + timedelta(minutes=4),
        )
        assert s3["action"] == "muted_30m"
        assert s3["should_notify"] is True
        first_until = base + timedelta(minutes=4, seconds=1800)
        assert s3["muted_until"] == first_until
        assert s3["state"]["audio_muted_until"] == first_until
        assert s3["state"]["strikes"] == []

        # Notify once atomically for the mute window.
        assert mod_repo.mark_mute_notified(phone, first_until) is True
        assert mod_repo.mark_mute_notified(phone, first_until) is False

        # Second cycle within 24h escalates to 24h mute.
        after_first = base + timedelta(minutes=40)
        for offset in (0, 1, 2):
            res = mod_repo.record_strike(
                phone, group_id="g1", uid="u1", reason="non_speech",
                threshold=3, mute_first_seconds=1800, mute_repeat_seconds=86400,
                now=after_first + timedelta(minutes=offset),
            )
        assert res["action"] == "muted_24h"
        assert res["should_notify"] is True
        second_until = after_first + timedelta(minutes=2, seconds=86400)
        assert res["muted_until"] == second_until
        assert mod_repo.mark_mute_notified(phone, second_until) is True
        assert mod_repo.mark_mute_notified(phone, second_until) is False


def test_set_phone_mute_unmute_block_and_list_active(fake_db):
    now = datetime(2026, 12, 28, 17, 0, tzinfo=timezone.utc)
    phone = "+5215544445555"
    with patch.object(mod_repo, "database") as mock_db, \
         patch.object(usage_repo, "write_audit") as audit:
        mock_db.db = fake_db
        mod_repo.record_strike(
            phone, group_id="g1", uid="u1", reason="non_speech",
            threshold=3, mute_first_seconds=1800, mute_repeat_seconds=86400, now=now,
        )
        muted_until = now + timedelta(hours=1)
        state = mod_repo.set_phone_mute(
            phone, muted_until=muted_until, bot_blocked=None, group_id="g1", actor_uid="admin_1",
        )
        assert state["audio_muted_until"] == muted_until
        assert mod_repo.mark_mute_notified(phone, muted_until) is True

        active = mod_repo.list_active_mutes(group_id="g1", now=now)
        assert len(active) == 1
        assert active[0]["phone_e164"] == phone
        assert mod_repo.list_active_mutes(group_id="g2", now=now) == []

        # Explicit clear_mute wipes mute, mute_notified_until, and strikes.
        unmuted = mod_repo.set_phone_mute(
            phone,
            muted_until=None,
            bot_blocked=None,
            group_id="g1",
            actor_uid="admin_1",
            clear_mute=True,
        )
        assert unmuted["audio_muted_until"] is None
        assert unmuted["mute_notified_until"] is None
        assert unmuted["strikes"] == []
        assert mod_repo.list_active_mutes(now=now) == []

        # Bot block appears in list_active_mutes even with no audio mute.
        mod_repo.set_phone_mute(
            phone, muted_until=None, bot_blocked=True, group_id="g1", actor_uid="admin_1",
        )
        assert len(mod_repo.list_active_mutes(now=now)) == 1
        assert audit.call_count == 3
        assert audit.call_args[0][1] == "moderation.phone_update"


def test_get_phone_state_normalizes_naive_utc_datetimes(fake_db):
    naive_ts = datetime(2026, 12, 28, 18, 0)
    with patch.object(mod_repo, "database") as mock_db:
        mock_db.db = fake_db
        fake_db[mod_repo.PHONES_COLLECTION].insert_one(
            {
                "phone_e164": "+5215555556666",
                "audio_muted_until": naive_ts,
                "mute_notified_until": naive_ts,
                "audio_hits": [naive_ts],
                "mute_history": [naive_ts],
                "strikes": [{"at": naive_ts, "reason": "non_speech"}],
            }
        )
        state = mod_repo.get_phone_state("+5215555556666")
        assert state["audio_muted_until"].tzinfo == timezone.utc
        assert state["mute_notified_until"].tzinfo == timezone.utc
        assert state["audio_hits"][0].tzinfo == timezone.utc
        assert state["mute_history"][0].tzinfo == timezone.utc
        assert state["strikes"][0]["at"].tzinfo == timezone.utc


# --- Moderation service ----------------------------------------------------

def test_normalize_for_moderation_handles_accents_leetspeak_and_elongation():
    assert normalize_for_moderation("¡P3nd3jooo!") == "¡pendejo!"
    assert normalize_for_moderation("péndéjoooo") == "pendejo"
    assert normalize_for_moderation("put0 maric0n") == "puto maricon"
    # Pure numeric years are NOT rewritten as leetspeak.
    assert normalize_for_moderation("Jetta 2015") == "jetta 2015"


def test_has_commercial_signal_detects_years_and_parts():
    assert has_commercial_signal("necesito unas balatas delanteras para un Jetta 2015") is True
    assert has_commercial_signal("tienes filtro de aceite?") is True
    assert has_commercial_signal("np300 espejo derecho") is True
    assert has_commercial_signal("no mames pendejo") is False
    assert has_commercial_signal("pinche cabron") is False


def test_check_text_masks_casual_profanity_inside_real_request():
    svc = WhatsappModerationService()
    text = "No mames necesito unas balatas delanteras para un Jetta 2015"
    decision = svc.check_text(text, rules=mod_repo.DEFAULT_MODERATION_RULES)
    assert isinstance(decision, ModerationDecision)
    assert decision.action == "mask"
    assert decision.category == "profanity_masked"
    assert decision.matched_term == "no mames"
    assert "***" in decision.cleaned_text
    assert "no mames" not in decision.cleaned_text.lower()
    assert "balatas delanteras para un Jetta 2015" in decision.cleaned_text


def test_check_text_masks_accented_and_elongated_casual_variants():
    masked = mask_terms_in_text(
        "Pincheee cabrón necesito un amortiguador para Tsuru 2010",
        mod_repo.DEFAULT_MODERATION_RULES["casual_terms"],
    )
    assert masked == "*** *** necesito un amortiguador para Tsuru 2010"


def test_check_text_blocks_casual_profanity_without_commercial_signal():
    svc = WhatsappModerationService()
    decision = svc.check_text("no mames p3nd3jooo", rules=mod_repo.DEFAULT_MODERATION_RULES)
    assert decision.action == "block_abuse_only"
    assert decision.cleaned_text == ""
    assert decision.category == "abuse_only"


def test_check_text_blocks_severe_even_with_commercial_signal():
    svc = WhatsappModerationService()
    for text in [
        "eres un puto mandame balatas para Jetta 2015",
        "te voy a matar si no me das precio del filtro 2018",
        "chupamela necesito un alternador para Nissan",
        "eres un put0 dame un disco de freno 2020",
    ]:
        decision = svc.check_text(text, rules=mod_repo.DEFAULT_MODERATION_RULES)
        assert decision.action == "block_severe", f"Expected block_severe for: {text}"
        assert decision.cleaned_text == ""
        assert decision.category == "abuse_severe"


def test_check_text_avoids_false_positives():
    svc = WhatsappModerationService()
    for clean in [
        "necesito una computadora para Jetta 2015",
        "me cotizas la tarjeta madre del tablero?",
        "tengo una disputa con un envio de balatas",
        "buenos dias tienes amortiguadores delanteros para Versa 2020?",
    ]:
        decision = svc.check_text(clean, rules=mod_repo.DEFAULT_MODERATION_RULES)
        assert decision.action == "allow", f"False positive on: {clean} -> {decision}"
        assert decision.cleaned_text == clean


def test_bot_block_notified_is_separate_from_mute_notified_and_cleared_on_unblock(fake_db):
    now = datetime.now(timezone.utc)
    phone = "+5215577778888"
    with patch.object(mod_repo, "database") as mock_db, \
         patch.object(usage_repo, "write_audit"):
        mock_db.db = fake_db
        mod_repo.set_phone_mute(phone, bot_blocked=True, group_id="g1", actor_uid="admin_1")
        assert mod_repo.mark_bot_block_notified(phone, now + timedelta(seconds=3600)) is True
        assert mod_repo.mark_bot_block_notified(phone, now + timedelta(seconds=3600)) is False

        unblocked = mod_repo.set_phone_mute(phone, bot_blocked=False, group_id="g1", actor_uid="admin_1")
        assert "bot_block_notified_until" not in unblocked

        # Subsequent 30-min mute notice is NOT suppressed by prior bot_block notice.
        muted_until = now + timedelta(minutes=30)
        assert mod_repo.mark_mute_notified(phone, muted_until) is True
        assert mod_repo.mark_mute_notified(phone, muted_until) is False


def test_circuit_breaker_mark_mute_notified_upserts_and_respects_cooldown(fake_db):
    now = datetime.now(timezone.utc)
    with patch.object(mod_repo, "database") as mock_db:
        mock_db.db = fake_db
        assert mod_repo.mark_mute_notified("system:circuit_breaker", now + timedelta(seconds=3600)) is True
        assert mod_repo.mark_mute_notified("system:circuit_breaker", now + timedelta(seconds=3605)) is False


def test_check_text_catches_elongated_double_letter_terms():
    svc = WhatsappModerationService()
    severe = svc.check_text("pinche perrro", rules=mod_repo.DEFAULT_MODERATION_RULES)
    assert severe.action == "block_severe"
    assert severe.category == "abuse_severe"

    masked = svc.check_text(
        "nmmms necesito balatas para Jetta 2015",
        rules=mod_repo.DEFAULT_MODERATION_RULES,
    )
    assert masked.action == "mask"
    assert masked.matched_term == "nmms"
    assert masked.cleaned_text == "*** necesito balatas para Jetta 2015"

    mixed = svc.check_text("pincheee perrro", rules=mod_repo.DEFAULT_MODERATION_RULES)
    assert mixed.action == "block_severe"


def test_record_strike_retries_on_optimistic_concurrency_conflict(fake_db):
    now = datetime(2026, 12, 28, 19, 0, tzinfo=timezone.utc)
    phone = "+5215588889999"
    with patch.object(mod_repo, "database") as mock_db:
        mock_db.db = fake_db
        col = fake_db[mod_repo.PHONES_COLLECTION]
        col.insert_one({"phone_e164": phone, "strikes": [], "updated_at": now - timedelta(seconds=10)})
        real_update_one = col.update_one
        calls = {"n": 0}

        def flaky_update(flt, update, upsert=False):
            calls["n"] += 1
            if calls["n"] == 1:
                # Simulate another worker bumping updated_at before our write lands.
                real_update_one(
                    {"phone_e164": phone},
                    {"$set": {"updated_at": now - timedelta(seconds=5), "strikes": [{"at": now, "reason": "non_speech"}]}},
                )
            return real_update_one(flt, update, upsert=upsert)

        with patch.object(col, "update_one", side_effect=flaky_update):
            res = mod_repo.record_strike(
                phone,
                group_id="g1",
                uid="u1",
                reason="abuse_only",
                threshold=3,
                mute_first_seconds=1800,
                mute_repeat_seconds=86400,
                now=now,
            )
        assert calls["n"] == 2
        assert len(res["state"]["strikes"]) == 2
