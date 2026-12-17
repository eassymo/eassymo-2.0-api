"""Schemas, constants, outcome definitions, and DTOs for the Actividad module."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

CLASSIFIER_VERSION = 1

ActivitySide = Literal["sell", "buy", "commission", "callcenter"]
ActivityView = Literal["compra", "venta", "comision", "callcenter"]
ActivitySource = Literal["marketplace", "mostrador"]

ACTIVITY_SIDES: tuple[str, ...] = ("sell", "buy", "commission", "callcenter")
ACTIVITY_VIEWS: tuple[str, ...] = ("compra", "venta", "comision", "callcenter")

VIEW_TO_SIDE: Dict[str, str] = {
    "compra": "buy",
    "venta": "sell",
    "comision": "commission",
    "callcenter": "callcenter",
}
SIDE_TO_VIEW: Dict[str, str] = {v: k for k, v in VIEW_TO_SIDE.items()}

SELL_OUTCOMES: Dict[str, str] = {
    "won": "Ganada",
    "canceled_by_you": "Cancelada por ti",
    "canceled_by_buyer": "Cancelada por el taller",
    "cannot_supply": "No pudiste surtir",
    "lost_price": "Perdida por precio",
    "lost_other": "Perdida, eligió otra",
    "lost_late": "Llegaste tarde",
    "buyer_no_order": "El taller no pidió",
    "withdrawn": "Retirada",
    "no_quote": "Sin responder",
    "open": "En curso",
    "fulfilled_by_other": "Surtida por otra tienda",
}

BUY_OUTCOMES: Dict[str, str] = {
    "bought": "Pedida / Recibida",
    "canceled_by_you": "La cancelaste",
    "canceled_by_store": "Cancelada por la tienda",
    "no_offers": "Sin ofertas",
    "not_ordered": "Sin pedir",
    "removed": "Quitada",
    "open": "En curso",
}

COMMISSION_OUTCOMES: Dict[str, str] = {
    "closed": "Cerrada",
    "canceled": "Cancelada",
    "lost_waiting_price": "Se perdió esperando tu precio",
    "discarded": "Descartada por ti",
    "not_validated": "El taller no validó",
    "no_offers": "Sin ofertas",
    "open": "En curso",
}

CALLCENTER_OUTCOMES: Dict[str, str] = {
    "sold": "Vendida",
    "approved_not_sold": "Aprobada, no vendida",
    "expired_waiting_approval": "Venció sin aprobar",
    "discarded_by_store": "Descartada por la tienda",
    "canceled": "Cancelada",
    "withdrawn": "Retirada",
    "pending_approval": "Esperando aprobación",
    "open": "En curso",
}

OUTCOME_LABELS_BY_SIDE: Dict[str, Dict[str, str]] = {
    "sell": SELL_OUTCOMES,
    "buy": BUY_OUTCOMES,
    "commission": COMMISSION_OUTCOMES,
    "callcenter": CALLCENTER_OUTCOMES,
}


def outcome_label(side: str, outcome: str) -> str:
    return OUTCOME_LABELS_BY_SIDE.get(side, {}).get(outcome, outcome)


DEFAULT_INSIGHT_WEIGHTS: Dict[str, float] = {
    "lost_price": 1.0,
    "slow_response": 1.2,
    "cannot_supply": 0.9,
    "lost_late": 0.8,
    "canceled_by_you": 1.1,
    "no_offers": 1.1,
    "canceled_by_store": 1.3,
    "late_deliveries": 1.0,
    "paying_above_zone": 1.0,
    "response_speed": 0.3,
    "lost_waiting_price": 1.3,
    "margin_drop": 1.0,
    "client_drop": 1.1,
    "expired_waiting_approval": 1.3,
    "discarded_by_store": 1.0,
    "approved_conversion": 0.8,
}


class ActivityPart(BaseModel):
    tipo_parte_id: Optional[str] = None
    name: str = "Pieza"
    categoria_id: int = 0
    categoria_name: str = "Otras"
    quantity: int = Field(default=1, ge=1)


class ActivityVehicle(BaseModel):
    maker: str = ""
    model: str = ""
    year: str = ""


class ActivityDelivery(BaseModel):
    promised_at: Optional[datetime] = None
    received_at: Optional[datetime] = None
    late_minutes: Optional[float] = None
    failures: int = Field(default=0, ge=0)
    last_failure_reason: Optional[str] = None


class ActivityRecord(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str = Field(..., alias="_id")
    side: ActivitySide
    group_id: str
    counterpart_group_id: Optional[str] = None
    counterpart_name: str = ""
    store_group_id: Optional[str] = None
    store_name: Optional[str] = None
    supplier_group_id: Optional[str] = None
    supplier_name: Optional[str] = None
    source: ActivitySource = "marketplace"
    request_id: Optional[str] = None
    specific_order_uid: Optional[str] = None
    folio_id: Optional[str] = None
    folio_code: Optional[str] = None
    piece_id: Optional[str] = None
    offer_id: Optional[str] = None
    order_id: Optional[str] = None
    vehicle_id: Optional[str] = None
    outcome: str
    outcome_at: Optional[datetime] = None
    decided_by: Optional[Literal["buyer", "commissioner"]] = None
    part: ActivityPart = Field(default_factory=ActivityPart)
    vehicle: ActivityVehicle = Field(default_factory=ActivityVehicle)
    your_unit_price: Optional[float] = None
    has_price: bool = False
    winning_unit_price: Optional[float] = None
    winning_brand: Optional[str] = None
    winning_delivery: Optional[str] = None
    other_prices: List[float] = Field(default_factory=list)
    other_offers_count: int = 0
    quotes_count: int = 0
    your_rank: Optional[int] = None
    amount: Optional[float] = None
    saved_amount: Optional[float] = None
    taller_paid: Optional[float] = None
    supplier_cost: Optional[float] = None
    commission_amount: Optional[float] = None
    commission_pct: Optional[float] = None
    price_index: Optional[float] = None
    response_minutes: Optional[float] = None
    first_offer_minutes: Optional[float] = None
    wait_minutes: Optional[float] = None
    wait_estimated: bool = False
    approval_wait_minutes: Optional[float] = None
    approval_wait_estimated: bool = False
    sent_at: Optional[datetime] = None
    sent_at_estimated: bool = False
    reach_count: int = 0
    last_widened_at: Optional[datetime] = None
    actor_uid: Optional[str] = None
    actor_name: str = ""
    delivery: ActivityDelivery = Field(default_factory=ActivityDelivery)
    removed: bool = False
    search_text: str = ""
    created_at: datetime
    updated_at: datetime
    projected_at: datetime
    run_id: str = ""
    classifier_version: int = CLASSIFIER_VERSION


class ActivityDailyAmounts(BaseModel):
    sold: float = 0.0
    spent: float = 0.0
    saved: float = 0.0
    savings_eligible_count: int = 0
    bought_count: int = 0
    commission: float = 0.0
    taller_paid: float = 0.0
    supplier_cost: float = 0.0
    cc_sales: float = 0.0


class ActivityDailyCategory(BaseModel):
    name: str = "Otras"
    count: int = 0
    won: int = 0
    lost_price: int = 0
    cannot_supply: int = 0
    discarded: int = 0
    price_index_samples: List[float] = Field(default_factory=list)
    spend: float = 0.0
    commission: float = 0.0
    supplier_cost: float = 0.0


class ActivityDaily(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str = Field(..., alias="_id")
    group_id: str
    side: ActivitySide
    day: str  # YYYY-MM-DD in America/Mexico_City
    outcomes: Dict[str, int] = Field(default_factory=dict)
    total_count: int = 0
    mostrador_count: int = 0
    amounts: ActivityDailyAmounts = Field(default_factory=ActivityDailyAmounts)
    lost_price_gap_sum: float = 0.0
    lost_price_count: int = 0
    response_minutes_samples: List[float] = Field(default_factory=list)
    first_offer_minutes_samples: List[float] = Field(default_factory=list)
    approval_wait_minutes_samples: List[float] = Field(default_factory=list)
    wait_closed_samples: List[float] = Field(default_factory=list)
    wait_lost_samples: List[float] = Field(default_factory=list)
    by_categoria: Dict[str, ActivityDailyCategory] = Field(default_factory=dict)
    updated_at: datetime


class ActivityMarketCategory(BaseModel):
    categoria_id: int
    categoria_name: str
    sample_count: int = 0
    status: Literal["ok", "insufficient"] = "insufficient"
    peer_stores_count: int = 0
    your_median_index: Optional[float] = None
    zone_p25: Optional[float] = None
    zone_median: Optional[float] = None
    zone_p75: Optional[float] = None
    delta_pct: Optional[float] = None


class ActivityMarketSpeed(BaseModel):
    your_median_min: Optional[float] = None
    zone_p25_min: Optional[float] = None
    zone_median_min: Optional[float] = None
    zone_p75_min: Optional[float] = None
    status: Literal["ok", "insufficient"] = "insufficient"


class ActivityMarketWinRate(BaseModel):
    your_rate_pct: Optional[float] = None
    zone_p25_pct: Optional[float] = None
    zone_median_pct: Optional[float] = None
    zone_p75_pct: Optional[float] = None
    status: Literal["ok", "insufficient"] = "insufficient"


class ActivityMarketOffersPerPart(BaseModel):
    your_avg: Optional[float] = None
    zone_avg: Optional[float] = None
    status: Literal["ok", "insufficient"] = "insufficient"


class ActivityMarketFirstOfferMin(BaseModel):
    your_median_min: Optional[float] = None
    zone_median_min: Optional[float] = None
    status: Literal["ok", "insufficient"] = "insufficient"


class ActivityMarket(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str = Field(..., alias="_id")
    group_id: str
    side: Literal["sell", "buy"]
    days: Literal[7, 30, 90]
    status: Literal["ok", "no_location", "insufficient"] = "insufficient"
    zone_stores_count: int = 0
    radius_km: int = 15
    by_categoria: List[ActivityMarketCategory] = Field(default_factory=list)
    speed: Optional[ActivityMarketSpeed] = None
    win_rate: Optional[ActivityMarketWinRate] = None
    offers_per_part: Optional[ActivityMarketOffersPerPart] = None
    first_offer_min: Optional[ActivityMarketFirstOfferMin] = None
    computed_at: datetime


class ActivitySettings(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str = Field(default="global", alias="_id")
    enabled: bool = False
    market_enabled: bool = False
    min_stores: int = Field(default=5, ge=2, le=50)
    min_quotes_for_winning_price: int = Field(default=3, ge=1, le=20)
    radius_km: int = Field(default=15, ge=1, le=200)
    no_offers_hours: int = Field(default=48, ge=1, le=720)
    not_ordered_days: int = Field(default=7, ge=1, le=90)
    low_sample_records: int = Field(default=10, ge=1, le=100)
    incremental_interval_min: int = Field(default=10, ge=1, le=1440)
    insight_weights: Dict[str, float] = Field(
        default_factory=lambda: dict(DEFAULT_INSIGHT_WEIGHTS)
    )
    updated_at: Optional[datetime] = None
    updated_by: Optional[str] = None


class ActivitySettingsOverride(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str = Field(..., alias="_id")
    group_id: str
    enabled: Optional[bool] = None
    market_enabled: Optional[bool] = None
    updated_at: Optional[datetime] = None
    updated_by: Optional[str] = None


class ActivitySettingsPatch(BaseModel):
    enabled: Optional[bool] = None
    market_enabled: Optional[bool] = None
    min_stores: Optional[int] = Field(default=None, ge=2, le=50)
    min_quotes_for_winning_price: Optional[int] = Field(default=None, ge=1, le=20)
    radius_km: Optional[int] = Field(default=None, ge=1, le=200)
    no_offers_hours: Optional[int] = Field(default=None, ge=1, le=720)
    not_ordered_days: Optional[int] = Field(default=None, ge=1, le=90)
    low_sample_records: Optional[int] = Field(default=None, ge=1, le=100)
    incremental_interval_min: Optional[int] = Field(default=None, ge=1, le=1440)
    insight_weights: Optional[Dict[str, float]] = None

    @field_validator("insight_weights")
    @classmethod
    def _validate_weights(cls, weights: Optional[Dict[str, float]]) -> Optional[Dict[str, float]]:
        if weights is None:
            return None
        for key, value in weights.items():
            if key not in DEFAULT_INSIGHT_WEIGHTS:
                raise ValueError(f"Unknown insight weight key: {key}")
            if value < 0.0 or value > 100.0:
                raise ValueError(f"Insight weight for {key} must be between 0 and 100")
        return weights


class ActivityStoreOverridePatch(BaseModel):
    enabled: Optional[bool] = None
    market_enabled: Optional[bool] = None


class ActivityJobRun(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str = Field(..., alias="_id")
    kind: Literal["incremental", "full", "market", "group"]
    target_group_id: Optional[str] = None
    started_at: datetime
    finished_at: Optional[datetime] = None
    status: Literal["running", "ok", "error", "skipped"] = "running"
    sources: Dict[str, Any] = Field(default_factory=dict)
    records_upserted: int = 0
    records_deleted: int = 0
    errors: List[str] = Field(default_factory=list)
    classifier_version: int = CLASSIFIER_VERSION


class ActivityJobLease(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str = Field(default="projector", alias="_id")
    holder: str
    kind: str
    acquired_at: datetime
    lease_until: datetime


# ---------------------------------------------------------------------------
# API DTOs (consumed by M3 routers & services)
# ---------------------------------------------------------------------------


class ActivityScopeInfo(BaseModel):
    all_records: bool
    amounts: bool
    market: bool
    prices: bool


class ActivityViewInfo(BaseModel):
    key: ActivityView
    label: str
    tabs: List[str]
    summary_line: str = ""


class ActivityStatusResponse(BaseModel):
    enabled: bool
    market_enabled: bool
    views: List[ActivityViewInfo]
    default_view: ActivityView
    last_projected_at: Optional[datetime] = None
    ready: bool
    scope: ActivityScopeInfo
    store_name: str = ""
    owner_name: str = ""
    is_owner: bool = False


class ActivityRecordSummary(BaseModel):
    id: str
    side: ActivitySide
    source: ActivitySource
    outcome: str
    outcome_label: str
    outcome_at: Optional[datetime] = None
    decided_by: Optional[Literal["buyer", "commissioner"]] = None
    part_name: str
    categoria_id: int
    categoria_name: str
    quantity: int
    vehicle_label: str
    vehicle_id: Optional[str] = None
    counterpart_group_id: Optional[str] = None
    counterpart_name: str = ""
    store_group_id: Optional[str] = None
    store_name: Optional[str] = None
    supplier_group_id: Optional[str] = None
    supplier_name: Optional[str] = None
    folio_id: Optional[str] = None
    folio_code: Optional[str] = None
    request_id: Optional[str] = None
    order_id: Optional[str] = None
    your_unit_price: Optional[float] = None
    has_price: bool = False
    winning_unit_price: Optional[float] = None
    winning_brand: Optional[str] = None
    winning_delivery: Optional[str] = None
    quotes_count: int = 0
    your_rank: Optional[int] = None
    amount: Optional[float] = None
    saved_amount: Optional[float] = None
    taller_paid: Optional[float] = None
    supplier_cost: Optional[float] = None
    commission_amount: Optional[float] = None
    commission_pct: Optional[float] = None
    response_minutes: Optional[float] = None
    wait_minutes: Optional[float] = None
    approval_wait_minutes: Optional[float] = None
    reach_count: int = 0
    last_widened_at: Optional[datetime] = None
    actor_uid: Optional[str] = None
    actor_name: str = ""
    removed: bool = False
    created_at: datetime


class ActivityBarSegment(BaseModel):
    key: str
    label: str
    count: int
    tone: str


class ActivityWeeklyBucket(BaseModel):
    week_start: str
    label: str
    primary: int
    secondary: int
    amount: Optional[float] = None


class ActivityInsightItem(BaseModel):
    type: str
    filter_outcome: Optional[str] = None
    filter_categoria: Optional[int] = None
    params: Dict[str, Any] = Field(default_factory=dict)
    strip: Optional[Dict[str, Any]] = None


class ActivityResumenResponse(BaseModel):
    vista: ActivityView
    days: Literal[7, 30, 90]
    ready: bool
    is_owner: bool
    total_count: int
    low_sample: bool
    low_sample_records: List[ActivityRecordSummary] = Field(default_factory=list)
    headline_counts: Dict[str, Any] = Field(default_factory=dict)
    previous_counts: Dict[str, Any] = Field(default_factory=dict)
    amounts: Optional[Dict[str, Any]] = None
    savings_measurable: bool = False
    single_offer_bought_count: int = 0
    bar_segments: List[ActivityBarSegment] = Field(default_factory=list)
    weekly_buckets: List[ActivityWeeklyBucket] = Field(default_factory=list)
    insights: List[ActivityInsightItem] = Field(default_factory=list)
    market_preview: Optional[List[Dict[str, Any]]] = None
    counterparts_preview: Optional[List[Dict[str, Any]]] = None
    stores_preview: Optional[List[Dict[str, Any]]] = None
    needs_decision_count: Optional[int] = None
    needs_decision_summary: Optional[str] = None
    waiting_price_count: Optional[int] = None
    has_network_counterparts: bool = False
    has_linked_stores: bool = False
    last_activity_at: Optional[datetime] = None
    wider_days_available: Optional[int] = None
    last_projected_at: Optional[datetime] = None


class ActivityHistorialResponse(BaseModel):
    items: List[ActivityRecordSummary] = Field(default_factory=list)
    next_cursor: Optional[str] = None
    total_matching: int = 0
    outcome_counts: Dict[str, int] = Field(default_factory=dict)
    focus_insight: Optional[ActivityInsightItem] = None


class ActivityTimelineEvent(BaseModel):
    kind: str
    title: str
    subtitle: str = ""
    at: Optional[datetime] = None
    tone: Literal["neutral", "positive", "warning", "negative"] = "neutral"


class ActivityPrimaryAction(BaseModel):
    kind: str
    label: str
    href: str


class ActivityRecordDetailResponse(BaseModel):
    record: ActivityRecordSummary
    comparison: Optional[Dict[str, Any]] = None
    commission_breakdown: Optional[Dict[str, Any]] = None
    timeline: List[ActivityTimelineEvent] = Field(default_factory=list)
    primary_action: Optional[ActivityPrimaryAction] = None
