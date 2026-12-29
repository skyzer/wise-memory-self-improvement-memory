"""Stripe Billing Webhook handler (Codex P1-20, Round 2 P1-1/P1-2/P1-3).

Pure stdlib cryptographic verification matching Stripe's exact v1 spec:
- Reads bounded raw body (<= 1 MiB) BEFORE JSON parsing.
- Parses ``Stripe-Signature`` (``t=<unix_ts>,v1=<hex>``), enforces ``<= 300s``
  timestamp tolerance, and verifies ``HMAC-SHA256(secret, f"{t}.".encode() + raw_body)``
  via constant-time ``hmac.compare_digest``.
- Persists ``(provider="stripe", delivery_id=event.id)`` in ``webhook_deliveries``
  with an expiring lease and ownership-checked completion BEFORE mutating org billing state.
- Enforces strict ``STRIPE_PRICE_MAP`` price-ID allowlist, with authoritative Checkout
  line-item lookup via pluggable ``StripeAPIClient`` when webhook payloads omit inline
  ``line_items`` and ``metadata.price_id``.
- Verifies organization binding via ``stripe_customer_id`` and/or ``metadata.org_id``
  (rejecting cross-tenant mismatches with 403).
- Serializes per-organization billing updates with out-of-order ``event.created`` and
  superseded-subscription protection.
- Handles: ``checkout.session.completed`` (respecting ``payment_status``),
  ``checkout.session.async_payment_succeeded``, ``checkout.session.async_payment_failed``,
  ``customer.subscription.updated``, ``customer.subscription.deleted``,
  and ``invoice.payment_failed``.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import time
from typing import Any, Mapping, Protocol

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from .db import Database
from .http_utils import read_bounded_body
from .queries import strict_json_loads

router = APIRouter()

MAX_STRIPE_WEBHOOK_BYTES = 1024 * 1024
SIGNATURE_TOLERANCE_SECONDS = 300
_SESSION_ID_RE = re.compile(r"^cs_[A-Za-z0-9_]{1,200}$")
_HANDLED_EVENT_TYPES = frozenset({
    "checkout.session.completed",
    "checkout.session.async_payment_succeeded",
    "checkout.session.async_payment_failed",
    "customer.subscription.updated",
    "customer.subscription.deleted",
    "invoice.payment_failed",
})


class StripeLookupError(RuntimeError):
    """Transient or configuration failure querying Stripe API (retryable HTTP 502)."""


class UnallowlistedPriceError(ValueError):
    """Authoritative rejection when Stripe price ID is missing or not in STRIPE_PRICE_MAP."""


class StripeAPIClient(Protocol):
    def list_checkout_session_line_items(self, *, session_id: str) -> list[dict[str, Any]]: ...


class FixedOriginStripeAPIClient:
    """Authoritative Stripe REST API client pinned strictly to ``https://api.stripe.com``."""

    API_ORIGIN = "https://api.stripe.com"

    def __init__(self, api_key: str, *, timeout: float = 10.0) -> None:
        self._api_key = api_key
        self._timeout = timeout

    def list_checkout_session_line_items(self, *, session_id: str) -> list[dict[str, Any]]:
        clean_id = session_id.strip()
        if not _SESSION_ID_RE.fullmatch(clean_id):
            raise UnallowlistedPriceError(f"invalid Stripe Checkout session id {session_id!r}")
        if not self._api_key:
            raise StripeLookupError("STRIPE_API_KEY is not configured")
        url = f"{self.API_ORIGIN}/v1/checkout/sessions/{clean_id}/line_items?limit=100"
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "User-Agent": "wisemem-cloud-stripe/0.1",
        }
        try:
            with httpx.Client(follow_redirects=False, trust_env=False, timeout=self._timeout) as client:
                resp = client.get(url, headers=headers)
                resp.raise_for_status()
                payload = resp.json()
        except (httpx.HTTPError, OSError, TimeoutError, ValueError) as exc:
            raise StripeLookupError(f"Stripe Checkout line_items lookup failed: {exc}") from exc
        data = payload.get("data") if isinstance(payload, Mapping) else None
        if not isinstance(data, list) or not all(isinstance(item, Mapping) for item in data):
            raise StripeLookupError("Stripe line_items response missing valid 'data' array")
        return [dict(item) for item in data]


def parse_stripe_signature(header: str) -> tuple[int, list[str]]:
    """Parse ``Stripe-Signature`` header returning ``(timestamp, [v1_signatures])``."""

    ts: int | None = None
    v1_sigs: list[str] = []
    for part in header.split(","):
        item = part.strip()
        if not item or "=" not in item:
            continue
        key, val = item.split("=", 1)
        key = key.strip()
        val = val.strip()
        if key == "t":
            if ts is not None:
                raise ValueError("duplicate timestamp in Stripe-Signature")
            ts = int(val)
        elif key == "v1":
            if val:
                v1_sigs.append(val)
    if ts is None or not v1_sigs:
        raise ValueError("Stripe-Signature missing 't' or 'v1'")
    return ts, v1_sigs


def verify_stripe_signature(
    *,
    raw_body: bytes,
    sig_header: str,
    secret: str,
    now_ts: float | None = None,
    tolerance: int = SIGNATURE_TOLERANCE_SECONDS,
) -> None:
    """Verify Stripe v1 webhook signature and timestamp window, raising ``ValueError`` on failure."""

    ts, v1_sigs = parse_stripe_signature(sig_header)
    current = time.time() if now_ts is None else now_ts
    if abs(current - ts) > tolerance:
        raise ValueError("Stripe-Signature timestamp outside tolerance window")
    signed_payload = f"{ts}.".encode("utf-8") + raw_body
    expected = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(candidate, expected) for candidate in v1_sigs):
        raise ValueError("Stripe-Signature v1 digest mismatch")


def _extract_price_ids_from_items(entries: Any) -> list[str]:
    prices: list[str] = []
    if isinstance(entries, list):
        for entry in entries:
            if isinstance(entry, Mapping):
                price = entry.get("price")
                if isinstance(price, Mapping) and isinstance(price.get("id"), str) and price["id"].strip():
                    prices.append(price["id"].strip())
    return prices


def _extract_price_ids(obj: Mapping[str, Any]) -> list[str]:
    """Extract Stripe price IDs from subscription items or checkout metadata/line_items."""

    prices: list[str] = []
    items = obj.get("items")
    if isinstance(items, Mapping):
        prices.extend(_extract_price_ids_from_items(items.get("data")))
    line_items = obj.get("line_items")
    if isinstance(line_items, Mapping):
        prices.extend(_extract_price_ids_from_items(line_items.get("data")))
    meta = obj.get("metadata")
    if isinstance(meta, Mapping) and isinstance(meta.get("price_id"), str) and meta["price_id"].strip():
        prices.append(meta["price_id"].strip())
    return prices


def _resolve_checkout_price_ids(
    obj: Mapping[str, Any],
    stripe_client: StripeAPIClient | None,
) -> list[str]:
    prices = _extract_price_ids(obj)
    if prices:
        return prices
    session_id = obj.get("id")
    if not isinstance(session_id, str) or not session_id.strip():
        raise UnallowlistedPriceError("missing Stripe price ID and Checkout session id")
    if stripe_client is None:
        raise StripeLookupError("STRIPE_API_KEY is not configured; cannot look up Checkout session line_items")
    try:
        fetched = stripe_client.list_checkout_session_line_items(session_id=session_id.strip())
    except (StripeLookupError, UnallowlistedPriceError):
        raise
    except Exception as exc:
        raise StripeLookupError(f"Stripe Checkout line_items lookup failed: {exc}") from exc
    if not isinstance(fetched, list) or not all(isinstance(item, Mapping) for item in fetched):
        raise StripeLookupError("Stripe line_items lookup returned malformed payload")
    extracted: list[str] = []
    for entry in fetched:
        price = entry.get("price")
        if not isinstance(price, Mapping) or not isinstance(price.get("id"), str) or not price["id"].strip():
            raise StripeLookupError("Stripe line_items entry missing valid price.id")
        extracted.append(price["id"].strip())
    return extracted


def _extract_invoice_subscription_id(obj: Mapping[str, Any]) -> str | None:
    sub = obj.get("subscription")
    if isinstance(sub, str) and sub.strip():
        return sub.strip()
    parent = obj.get("parent")
    if isinstance(parent, Mapping):
        sub_details = parent.get("subscription_details")
        if isinstance(sub_details, Mapping):
            nested = sub_details.get("subscription")
            if isinstance(nested, str) and nested.strip():
                return nested.strip()
    return None


def _resolve_plan_from_allowlist(price_ids: list[str], price_map: Mapping[str, str]) -> str:
    if not price_ids:
        raise UnallowlistedPriceError("missing Stripe price ID on subscription/checkout object")
    resolved_plans: list[str] = []
    for pid in price_ids:
        if pid not in price_map:
            raise UnallowlistedPriceError(f"Stripe price ID {pid!r} is not in STRIPE_PRICE_MAP allowlist")
        resolved_plans.append(price_map[pid])
    return resolved_plans[0]


def _resolve_bound_org(db: Database, obj: Mapping[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    """Verify org binding via customer ID and/or metadata.org_id, blocking mismatches."""

    customer_id = obj.get("customer") if isinstance(obj.get("customer"), str) else None
    meta = obj.get("metadata") if isinstance(obj.get("metadata"), Mapping) else {}
    meta_org_id = meta.get("org_id") if isinstance(meta.get("org_id"), str) else None

    org_by_customer = db.get_org_by_stripe_customer(customer_id) if customer_id else None
    org_by_meta = db.get_org(meta_org_id) if meta_org_id else None

    if org_by_customer is not None and org_by_meta is not None and org_by_customer["id"] != org_by_meta["id"]:
        return None, "org_binding_mismatch"
    if org_by_customer is not None:
        return org_by_customer, None
    if org_by_meta is not None:
        # Ensure org is not already bound to a different Stripe customer.
        existing_cust = org_by_meta.get("stripe_customer_id")
        if existing_cust and customer_id and existing_cust != customer_id:
            return None, "customer_binding_mismatch"
        return org_by_meta, None
    return None, "org_not_found"


def _process_stripe_webhook(
    *,
    cfg: Any,
    db: Database,
    stripe_client: StripeAPIClient | None,
    raw: bytes,
    event_id: str,
    event_type: str,
    event_created: int,
    obj: Mapping[str, Any],
) -> tuple[int, dict[str, Any], dict[str, str]]:
    payload_sha = hashlib.sha256(raw).hexdigest()
    claim_outcome, lease_token = db.claim_webhook_delivery(
        provider="stripe",
        delivery_id=event_id,
        payload_sha256=payload_sha,
        status="processing",
        lease_seconds=cfg.webhook_lease_seconds,
    )
    if claim_outcome == "in_progress":
        return (
            503,
            {"error": "webhook delivery already in progress; retry shortly", "status": "in_progress", "event_id": event_id},
            {"Retry-After": "5"},
        )
    if claim_outcome != "claimed" or lease_token is None:
        return 200, {"status": "duplicate", "event_id": event_id}, {}

    try:
        if event_type not in _HANDLED_EVENT_TYPES:
            db.complete_webhook_delivery(
                provider="stripe", delivery_id=event_id, lease_token=lease_token, status="ignored_event"
            )
            return 200, {"status": "ignored", "event_type": event_type}, {}

        org, bind_err = _resolve_bound_org(db, obj)
        if bind_err in ("org_binding_mismatch", "customer_binding_mismatch"):
            db.complete_webhook_delivery(
                provider="stripe", delivery_id=event_id, lease_token=lease_token, status=f"rejected_{bind_err}"
            )
            return 403, {"error": f"Stripe organization binding conflict: {bind_err}"}, {}
        if org is None:
            db.complete_webhook_delivery(
                provider="stripe", delivery_id=event_id, lease_token=lease_token, status="rejected_org_not_found"
            )
            return 404, {"error": "no organization matches Stripe customer or metadata.org_id"}, {}

        customer_id = obj.get("customer") if isinstance(obj.get("customer"), str) else None

        if event_type == "checkout.session.completed":
            payment_status = obj.get("payment_status")
            if payment_status not in ("paid", "no_payment_required", "unpaid"):
                db.complete_webhook_delivery(
                    provider="stripe", delivery_id=event_id, lease_token=lease_token, status="rejected_payment_status"
                )
                return 400, {"error": f"missing or unsupported checkout payment_status: {payment_status!r}"}, {}

            raw_sub = obj.get("subscription")
            sess_id = obj.get("id")
            sub_id = (
                raw_sub.strip()
                if isinstance(raw_sub, str) and raw_sub.strip()
                else (f"checkout:{sess_id.strip()}" if isinstance(sess_id, str) and sess_id.strip() else None)
            )
            if sub_id is None:
                db.complete_webhook_delivery(
                    provider="stripe", delivery_id=event_id, lease_token=lease_token, status="rejected_missing_id"
                )
                return 400, {"error": "checkout session missing both subscription and session id"}, {}
            if payment_status in ("paid", "no_payment_required"):
                try:
                    price_ids = _resolve_checkout_price_ids(obj, stripe_client)
                    plan = _resolve_plan_from_allowlist(price_ids, cfg.stripe_price_map)
                except UnallowlistedPriceError as exc:
                    db.complete_webhook_delivery(
                        provider="stripe", delivery_id=event_id, lease_token=lease_token, status="rejected_price"
                    )
                    return 400, {"error": str(exc)}, {}
                except StripeLookupError as exc:
                    db.complete_webhook_delivery(
                        provider="stripe", delivery_id=event_id, lease_token=lease_token, status="failed"
                    )
                    return 502, {"error": f"Stripe upstream lookup failed; safe to retry: {exc}"}, {}
                res = db.apply_stripe_billing_event(
                    org["id"],
                    event_type=event_type,
                    event_created=event_created,
                    plan=plan,
                    stripe_customer_id=customer_id,
                    stripe_subscription_id=sub_id,
                    subscription_status="active",
                    replace_subscription=True,
                    payment_confirmed=True,
                    checkout_payment_state="paid",
                )
            else:
                # Async payment method (e.g. SEPA/ACH): do NOT activate plan yet!
                pending_plan: str | None = None
                try:
                    inline_or_fetched = _resolve_checkout_price_ids(obj, stripe_client)
                    if inline_or_fetched:
                        pending_plan = _resolve_plan_from_allowlist(inline_or_fetched, cfg.stripe_price_map)
                except UnallowlistedPriceError as exc:
                    db.complete_webhook_delivery(
                        provider="stripe", delivery_id=event_id, lease_token=lease_token, status="rejected_price"
                    )
                    return 400, {"error": str(exc)}, {}
                except StripeLookupError as exc:
                    db.complete_webhook_delivery(
                        provider="stripe", delivery_id=event_id, lease_token=lease_token, status="failed"
                    )
                    return 502, {"error": f"Stripe upstream lookup failed; safe to retry: {exc}"}, {}
                res = db.apply_stripe_billing_event(
                    org["id"],
                    event_type=event_type,
                    event_created=event_created,
                    plan=pending_plan,
                    stripe_customer_id=customer_id,
                    stripe_subscription_id=sub_id,
                    subscription_status="pending_payment",
                    replace_subscription=False,
                    payment_confirmed=False,
                    checkout_payment_state="unpaid",
                )

        elif event_type == "checkout.session.async_payment_succeeded":
            raw_sub = obj.get("subscription")
            sess_id = obj.get("id")
            sub_id = (
                raw_sub.strip()
                if isinstance(raw_sub, str) and raw_sub.strip()
                else (f"checkout:{sess_id.strip()}" if isinstance(sess_id, str) and sess_id.strip() else None)
            )
            if sub_id is None:
                db.complete_webhook_delivery(
                    provider="stripe", delivery_id=event_id, lease_token=lease_token, status="rejected_missing_id"
                )
                return 400, {"error": "checkout session missing both subscription and session id"}, {}
            try:
                price_ids = _resolve_checkout_price_ids(obj, stripe_client)
                plan = _resolve_plan_from_allowlist(price_ids, cfg.stripe_price_map)
            except UnallowlistedPriceError as exc:
                db.complete_webhook_delivery(
                    provider="stripe", delivery_id=event_id, lease_token=lease_token, status="rejected_price"
                )
                return 400, {"error": str(exc)}, {}
            except StripeLookupError as exc:
                db.complete_webhook_delivery(
                    provider="stripe", delivery_id=event_id, lease_token=lease_token, status="failed"
                )
                return 502, {"error": f"Stripe upstream lookup failed; safe to retry: {exc}"}, {}
            res = db.apply_stripe_billing_event(
                org["id"],
                event_type=event_type,
                event_created=event_created,
                plan=plan,
                stripe_customer_id=customer_id,
                stripe_subscription_id=sub_id,
                subscription_status="active",
                replace_subscription=True,
                payment_confirmed=True,
                checkout_payment_state="paid",
            )

        elif event_type == "checkout.session.async_payment_failed":
            raw_sub = obj.get("subscription")
            sess_id = obj.get("id")
            sub_id = (
                raw_sub.strip()
                if isinstance(raw_sub, str) and raw_sub.strip()
                else (f"checkout:{sess_id.strip()}" if isinstance(sess_id, str) and sess_id.strip() else None)
            )
            if sub_id is None:
                db.complete_webhook_delivery(
                    provider="stripe", delivery_id=event_id, lease_token=lease_token, status="rejected_missing_id"
                )
                return 400, {"error": "checkout session missing both subscription and session id"}, {}
            res = db.apply_stripe_billing_event(
                org["id"],
                event_type=event_type,
                event_created=event_created,
                plan=None,
                stripe_customer_id=customer_id,
                stripe_subscription_id=sub_id,
                subscription_status="payment_failed",
                replace_subscription=False,
                payment_confirmed=False,
                checkout_payment_state="failed",
            )

        elif event_type == "customer.subscription.updated":
            try:
                plan = _resolve_plan_from_allowlist(_extract_price_ids(obj), cfg.stripe_price_map)
            except UnallowlistedPriceError as exc:
                db.complete_webhook_delivery(
                    provider="stripe", delivery_id=event_id, lease_token=lease_token, status="rejected_price"
                )
                return 400, {"error": str(exc)}, {}
            sub_id = obj.get("id") if isinstance(obj.get("id"), str) else None
            sub_status = obj.get("status") if isinstance(obj.get("status"), str) else "active"
            res = db.apply_stripe_billing_event(
                org["id"],
                event_type=event_type,
                event_created=event_created,
                plan=plan,
                stripe_customer_id=customer_id,
                stripe_subscription_id=sub_id,
                subscription_status=sub_status,
                replace_subscription=False,
            )

        elif event_type == "customer.subscription.deleted":
            sub_id = obj.get("id") if isinstance(obj.get("id"), str) else None
            res = db.apply_stripe_billing_event(
                org["id"],
                event_type=event_type,
                event_created=event_created,
                plan=None,
                stripe_customer_id=customer_id,
                stripe_subscription_id=sub_id,
                subscription_status="canceled",
                replace_subscription=False,
                payment_confirmed=False,
            )

        else:
            # invoice.payment_failed
            sub_id = _extract_invoice_subscription_id(obj)
            res = db.apply_stripe_billing_event(
                org["id"],
                event_type=event_type,
                event_created=event_created,
                plan=None,
                stripe_customer_id=customer_id,
                stripe_subscription_id=sub_id,
                subscription_status="past_due",
                replace_subscription=False,
            )

        outcome = str(res["status"])
        if outcome == "customer_binding_mismatch":
            db.complete_webhook_delivery(
                provider="stripe",
                delivery_id=event_id,
                lease_token=lease_token,
                status="rejected_customer_binding_mismatch",
            )
            return 403, {"error": "Stripe organization binding conflict: customer_binding_mismatch"}, {}
        if outcome == "org_not_found":
            db.complete_webhook_delivery(
                provider="stripe",
                delivery_id=event_id,
                lease_token=lease_token,
                status="rejected_org_not_found",
            )
            return 404, {"error": "no organization matches Stripe customer or metadata.org_id"}, {}

        db.complete_webhook_delivery(
            provider="stripe",
            delivery_id=event_id,
            lease_token=lease_token,
            status=outcome,
        )
        return 200, {"status": outcome, "event_id": event_id, "org": res["org"]}, {}
    except Exception as exc:
        try:
            db.complete_webhook_delivery(
                provider="stripe",
                delivery_id=event_id,
                lease_token=lease_token,
                status="failed",
            )
        except Exception:
            pass
        return 500, {"error": f"Stripe webhook processing failed; safe to retry: {exc}"}, {}


@router.post("/webhooks/stripe")
async def stripe_webhook(request: Request) -> JSONResponse:
    cfg = request.app.state.config
    db: Database = request.app.state.db
    stripe_client: StripeAPIClient | None = getattr(request.app.state, "stripe_client", None)

    secret = cfg.stripe_webhook_secret
    if not secret:
        return JSONResponse(status_code=503, content={"error": "STRIPE_WEBHOOK_SECRET is not configured"})

    raw = await read_bounded_body(request, max_bytes=MAX_STRIPE_WEBHOOK_BYTES)
    sig_header = (request.headers.get("stripe-signature") or "").strip()
    if not sig_header:
        return JSONResponse(status_code=401, content={"error": "missing Stripe-Signature header"})

    try:
        verify_stripe_signature(raw_body=raw, sig_header=sig_header, secret=secret)
    except ValueError as exc:
        return JSONResponse(status_code=401, content={"error": str(exc)})

    try:
        event = strict_json_loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        return JSONResponse(status_code=400, content={"error": f"invalid JSON payload: {exc}"})

    if not isinstance(event, dict):
        return JSONResponse(status_code=400, content={"error": "Stripe event must be a JSON object"})

    event_id = event.get("id")
    event_type = event.get("type")
    data = event.get("data")
    obj = data.get("object") if isinstance(data, dict) else None
    raw_created = event.get("created")
    if raw_created is None:
        event_created = 0
    elif type(raw_created) is not int or raw_created < 0:
        return JSONResponse(status_code=400, content={"error": "malformed Stripe event 'created' timestamp"})
    else:
        event_created = raw_created

    if type(event_id) is not str or not event_id.strip() or type(event_type) is not str or not isinstance(obj, dict):
        return JSONResponse(status_code=400, content={"error": "malformed Stripe event envelope"})

    status_code, content, extra_headers = await run_in_threadpool(
        _process_stripe_webhook,
        cfg=cfg,
        db=db,
        stripe_client=stripe_client,
        raw=raw,
        event_id=event_id,
        event_type=event_type,
        event_created=event_created,
        obj=obj,
    )
    return JSONResponse(status_code=status_code, content=content, headers=extra_headers or None)
