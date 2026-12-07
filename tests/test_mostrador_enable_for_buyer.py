from unittest.mock import patch

import pytest
from fastapi import HTTPException

from app.services import WhatsappClarificationService as clarify


def _q(qid, severity, path="vehicle.engine", **extra):
    return {
        "id": qid,
        "path": path,
        "prompt": f"prompt {qid}",
        "copy_text": f"copy {qid}",
        "severity": severity,
        "status": "open",
        **extra,
    }


def _draft(folio_id, questions=None, **extra):
    return {
        "_id": folio_id,
        "origin_group_id": "shop-1",
        "status": "draft",
        "whatsapp_pending_questions": questions or [],
        **extra,
    }


# ---- share readiness -------------------------------------------------------

FULL_CAR = {"maker": "VW", "model": "Jetta", "year": "2015"}


def test_share_ready_ignores_warnings_and_info():
    folio = {
        "vehicle": FULL_CAR,
        "whatsapp_pending_questions": [
            _q("w", "warning", path="piece:p1.position"),
            _q("i", "info"),
        ],
    }
    assert clarify.folio_share_ready(folio) is True


def test_share_ready_needs_year_maker_and_model():
    assert clarify.folio_share_ready({"vehicle": FULL_CAR}) is True
    assert clarify.folio_share_ready({"vehicle": {"maker": "VW", "model": "Jetta"}}) is False
    assert clarify.folio_share_ready({}) is False


def test_car_identity_missing_keeps_year_maker_model_order():
    assert clarify.car_identity_missing({"vehicle": {}}) == ["year", "maker", "model"]
    assert clarify.car_identity_missing({"vehicle": {"maker": " ", "model": "Jetta", "year": 2015}}) == ["maker"]
    assert clarify.car_identity_missing({"vehicle": FULL_CAR}) == []


def test_car_identity_line_joins_fields():
    assert clarify.car_identity_line(["year", "model"]) == "Para enviar u ordenar, falta el año y el modelo del auto."
    assert (
        clarify.car_identity_line(["year", "maker", "model"])
        == "Para enviar u ordenar, falta el año, la marca y el modelo del auto."
    )


def test_car_identity_line_names_the_car_when_given():
    assert (
        clarify.car_identity_line(["year"], verb="enviar", car="Nissan Tsuru")
        == "Para enviar, falta el año del Nissan Tsuru."
    )


# ---- enable_for_buyer ------------------------------------------------------


@pytest.fixture
def svc():
    with patch("app.dependencies.group_auth.assert_group_membership") as member, patch(
        "app.services.MostradorFolioService.folioRepository"
    ) as repo, patch("app.services.MostradorFolioService.mark_customer_ready") as ready:
        from app.services import MostradorFolioService as service

        yield service, repo, ready, member


def test_clean_draft_enables_without_acknowledgment(svc):
    service, repo, ready, member = svc
    repo.find_by_id.return_value = _draft("a", vehicle=FULL_CAR)

    out = service.enable_for_buyer(["a"], acknowledged=False, caller_uid="seller")

    assert out == {"results": [{"folio_id": "a", "status": "enabled"}]}
    member.assert_called_once_with("seller", "shop-1")
    ready.assert_called_once_with("a")
    repo.edit.assert_not_called()


def test_warning_without_ack_enables(svc):
    service, repo, ready, _ = svc
    repo.find_by_id.return_value = _draft(
        "f1", [_q("w", "warning", path="piece:p1.position"), _q("i", "info")], vehicle=FULL_CAR
    )

    result = service.enable_for_buyer(["f1"], False, "uid-1")

    assert result["results"] == [{"folio_id": "f1", "status": "enabled"}]
    ready.assert_called_once_with("f1")
    repo.edit.assert_not_called()


def test_missing_year_blocks_with_line(svc):
    service, repo, ready, _ = svc
    repo.find_by_id.return_value = _draft("f1", vehicle={"maker": "Volkswagen", "model": "Jetta"})

    result = service.enable_for_buyer(["f1"], True, "uid-1")

    assert result["results"][0]["status"] == "blocked"
    assert result["results"][0]["blocked_by"] == ["Para enviar u ordenar, falta el año del auto."]
    ready.assert_not_called()


def test_blocked_draft_is_skipped_while_the_rest_enable(svc):
    service, repo, ready, _ = svc
    repo.find_by_id.side_effect = lambda fid: {
        "ok": _draft("ok", vehicle=FULL_CAR),
        "bad": _draft("bad", vehicle={"maker": "VW", "year": "2015"}),
    }[fid]

    out = service.enable_for_buyer(["ok", "bad"], acknowledged=False, caller_uid="seller")

    assert out["results"] == [
        {"folio_id": "ok", "status": "enabled"},
        {
            "folio_id": "bad",
            "status": "blocked",
            "blocked_by": ["Para enviar u ordenar, falta el modelo del auto."],
        },
    ]
    ready.assert_called_once_with("ok")


def test_already_enabled_draft_is_left_alone(svc):
    service, repo, ready, _ = svc
    repo.find_by_id.return_value = _draft("a", [_q("w", "warning")], customer_ready=True)
    out = service.enable_for_buyer(["a"], acknowledged=False, caller_uid="seller")
    assert out["results"] == [{"folio_id": "a", "status": "already_enabled"}]
    ready.assert_not_called()
    repo.edit.assert_not_called()


def test_other_shop_cannot_enable_a_draft(svc):
    service, repo, ready, member = svc
    repo.find_by_id.return_value = _draft("a", vehicle=FULL_CAR)
    member.side_effect = HTTPException(status_code=403, detail="nope")
    with pytest.raises(HTTPException) as err:
        service.enable_for_buyer(["a"], acknowledged=True, caller_uid="intruder")
    assert err.value.status_code == 403
    ready.assert_not_called()


def test_missing_folio_and_empty_selection_are_rejected(svc):
    service, repo, ready, _ = svc
    repo.find_by_id.return_value = None
    with pytest.raises(HTTPException) as missing:
        service.enable_for_buyer(["nope"], acknowledged=True, caller_uid="seller")
    assert missing.value.status_code == 404
    with pytest.raises(HTTPException) as empty:
        service.enable_for_buyer([], acknowledged=True, caller_uid="seller")
    assert empty.value.status_code == 400


def test_duplicate_ids_are_enabled_once(svc):
    service, repo, ready, _ = svc
    repo.find_by_id.return_value = _draft("a", vehicle=FULL_CAR)
    service.enable_for_buyer(["a", "a", " a "], acknowledged=False, caller_uid="seller")
    ready.assert_called_once_with("a")


def test_sibling_summary_exposes_acknowledged_and_ready_flags():
    from app.services import MostradorFolioService as service

    doc = _draft("a", [_q("w", "warning", acknowledged_at="2026-10-26T12:00:00Z")])
    alerts = service._alert_payloads(doc)
    assert alerts == [
        {"id": "w", "severity": "warning", "copy_text": "copy w", "acknowledged": True}
    ]
