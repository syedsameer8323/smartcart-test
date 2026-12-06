"""All shipment state changes live here so views stay thin and the rules stay in one place."""
import secrets
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import F
from decimal import Decimal

from django.utils import timezone

from shop.models import Order, OrderItem, SellerNotification
from shop.notifications import notify_safely
from shop.serializers import BusinessError
from shop.status import move_items
from users.models import SellerProfile

from .geo import estimate_eta, haversine_km
from .geocode import geocode_address
from .models import ACTIVE_STATUSES, DeliveryPartner, LocationPing, Shipment, ShipmentMode, ShipmentStatus

OTP_MAX_ATTEMPTS = getattr(settings, "DELIVERY_OTP_MAX_ATTEMPTS", 5)
MIN_PING_GAP = timedelta(seconds=2)
GEO_RETRY = timedelta(minutes=10)


def new_otp():
    return f"{secrets.randbelow(10**6):06d}"


def _address_line(order):
    parts = [order.house_building, order.street, order.locality, order.city, order.state, order.postal_code]
    return ", ".join(p for p in parts if p) or order.address


@transaction.atomic
def ensure_shipment(order, seller, items):
    """Called when a seller marks items shipped. Reuses a shipment that has not left yet."""
    items = [i for i in items if i.status != "cancelled"]
    if not items:
        return None
    shipment = (
        Shipment.objects.select_for_update()
        .filter(order=order, seller=seller, status__in=(ShipmentStatus.AWAITING_PARTNER, ShipmentStatus.ASSIGNED))
        .first()
    )
    if shipment is None:
        profile = SellerProfile.objects.filter(user=seller).first() if seller else None
        shipment = Shipment.objects.create(
            order=order,
            seller=seller,
            pickup_address=getattr(profile, "pickup_address", "") or "",
            pickup_lat=getattr(profile, "pickup_lat", None),
            pickup_lng=getattr(profile, "pickup_lng", None),
            dest_address=_address_line(order),
            dest_lat=order.latitude,
            dest_lng=order.longitude,
            delivery_otp=new_otp(),
        )
        transaction.on_commit(lambda pk=shipment.pk: prepare_shipment(pk))
    shipment.items.add(*items)
    return shipment


def item_is_in_shipment(item):
    return item.shipments.exclude(status=ShipmentStatus.CANCELLED).exists()


def _live_items(shipment):
    return list(shipment.items.exclude(status="cancelled").select_for_update())


@transaction.atomic
def assign_partner(shipment_id, partner_id, *, seller=None, override=False):
    """Assign (or reassign, before departure) a partner. `seller` limits the shipment to that seller's own."""
    qs = Shipment.objects.select_for_update()
    if seller is not None:
        qs = qs.filter(seller=seller)
    shipment = qs.filter(pk=shipment_id).first()
    if shipment is None:
        raise BusinessError("Shipment not found.")
    if shipment.status not in (ShipmentStatus.AWAITING_PARTNER, ShipmentStatus.ASSIGNED):
        raise BusinessError("This shipment has already left; it can no longer be reassigned.")
    prepare_shipment(shipment.pk)
    shipment.refresh_from_db()
    if shipment.mode == ShipmentMode.COURIER:
        raise BusinessError(f"This parcel is going about {shipment.distance_km or '?'} km, too far for a local rider. Ship it with a courier instead.")
    partner = DeliveryPartner.objects.select_related("user").filter(pk=partner_id).first()
    if partner is None or not partner.user.is_active:
        raise BusinessError("Choose an active delivery partner.")
    if partner.approval != "approved":
        raise BusinessError(f"{partner.user.name} has not been approved as a delivery partner yet.")
    if not partner.is_available:
        raise BusinessError(f"{partner.user.name} is off duty right now.")
    if not override and shipment.pickup_lat is not None:
        if partner.base_lat is None:
            raise BusinessError(f"{partner.user.name} has not set a working area yet, so we can't tell if the pickup is nearby.")
        km = partner_km(partner, shipment)
        if km is not None and km > partner.radius_km:
            raise BusinessError(f"{partner.user.name} works within {partner.radius_km} km of {partner.base_label or 'their base'}, but this pickup is {km:.0f} km away.")
    if not _live_items(shipment):
        shipment.status = ShipmentStatus.CANCELLED
        shipment.save(update_fields=["status", "updated_at"])
        raise BusinessError("Every item in this shipment was cancelled.")
    shipment.partner = partner
    shipment.status = ShipmentStatus.ASSIGNED
    shipment.assigned_at = timezone.now()
    shipment.save(update_fields=["partner", "status", "assigned_at", "updated_at"])
    notify_safely(partner.user, "delivery", "New delivery assigned", f"Order {shipment.order.code} is ready for pickup.", "/delivery")
    return shipment


def _locked_for_partner(shipment_id, user):
    shipment = (
        Shipment.objects.select_for_update()
        .filter(pk=shipment_id, partner__user=user)
        .first()
    )
    if shipment is None:
        raise BusinessError("Shipment not found.")
    return shipment


@transaction.atomic
def start_delivery(shipment_id, user):
    shipment = _locked_for_partner(shipment_id, user)
    if shipment.status != ShipmentStatus.ASSIGNED:
        raise BusinessError("Only an assigned shipment can be started.")
    items = _live_items(shipment)
    if not items:
        shipment.status = ShipmentStatus.CANCELLED
        shipment.save(update_fields=["status", "updated_at"])
        raise BusinessError("Every item in this shipment was cancelled.")
    order = Order.objects.select_for_update().get(pk=shipment.order_id)
    move_items(order, items, "out_for_delivery")
    now = timezone.now()
    shipment.status = ShipmentStatus.OUT_FOR_DELIVERY
    shipment.started_at = now
    # Until the first real ping, estimate from the pickup point.
    shipment.eta = estimate_eta(shipment.pickup_lat, shipment.pickup_lng, shipment.dest_lat, shipment.dest_lng, now=now)
    shipment.save(update_fields=["status", "started_at", "eta", "updated_at"])
    return shipment


def _validate_coords(lat, lng):
    try:
        lat, lng = round(float(lat), 6), round(float(lng), 6)
    except (TypeError, ValueError):
        raise BusinessError("Latitude and longitude must be numbers.")
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        raise BusinessError("Location is out of range.")
    return lat, lng


@transaction.atomic
def record_ping(shipment_id, user, lat, lng, *, accuracy=None, simulated=False):
    """Store a GPS ping. Returns (shipment, stored). Pings arriving faster than every 2s are ignored."""
    lat, lng = _validate_coords(lat, lng)
    if simulated and not getattr(settings, "DELIVERY_ALLOW_SIMULATION", False):
        raise BusinessError("Demo route simulation is turned off on this server.")
    shipment = _locked_for_partner(shipment_id, user)
    if shipment.status != ShipmentStatus.OUT_FOR_DELIVERY:
        raise BusinessError("Start the delivery before sharing your location.")
    now = timezone.now()
    if shipment.last_ping_at and now - shipment.last_ping_at < MIN_PING_GAP:
        return shipment, False

    speed = None
    if shipment.last_lat is not None and shipment.last_ping_at:
        seconds = (now - shipment.last_ping_at).total_seconds()
        if seconds >= MIN_PING_GAP.total_seconds():
            speed = haversine_km(shipment.last_lat, shipment.last_lng, lat, lng) / (seconds / 3600)

    try:
        accuracy = float(accuracy) if accuracy is not None else None
    except (TypeError, ValueError):
        accuracy = None
    LocationPing.objects.create(shipment=shipment, lat=lat, lng=lng, accuracy_m=accuracy, is_simulated=simulated)
    shipment.last_lat, shipment.last_lng = lat, lng
    shipment.last_ping_at = now
    shipment.last_ping_simulated = simulated
    shipment.eta = estimate_eta(lat, lng, shipment.dest_lat, shipment.dest_lng, speed_kmh=speed, now=now)
    shipment.save(update_fields=["last_lat", "last_lng", "last_ping_at", "last_ping_simulated", "eta", "updated_at"])
    return shipment, True


class _WrongOtp(Exception):
    pass


@transaction.atomic
def _complete(shipment_id, user, otp):
    shipment = _locked_for_partner(shipment_id, user)
    if shipment.status != ShipmentStatus.OUT_FOR_DELIVERY:
        raise BusinessError("This shipment is not out for delivery.")
    if shipment.otp_attempts >= OTP_MAX_ATTEMPTS:
        raise BusinessError("Too many wrong codes. Contact SmartCart support to reset the delivery code.")
    if not secrets.compare_digest(str(otp or "").strip(), shipment.delivery_otp):
        raise _WrongOtp()
    items = _live_items(shipment)
    order = Order.objects.select_for_update().get(pk=shipment.order_id)
    move_items(order, items, "delivered")
    shipment.status = ShipmentStatus.DELIVERED
    shipment.delivered_at = timezone.now()
    from adminpanel.models import PlatformSetting
    shipment.partner_fee = PlatformSetting.load().delivery_partner_fee if shipment.partner_id else 0
    shipment.eta = None
    shipment.save(update_fields=["status", "delivered_at", "partner_fee", "eta", "updated_at"])
    if shipment.seller_id:
        SellerNotification.objects.create(
            seller_id=shipment.seller_id,
            order=order,
            title="Delivered",
            message=f"Order {order.code} was delivered to the customer.",
        )
    return shipment


def complete_delivery(shipment_id, user, otp):
    """Verify the customer's OTP and close the delivery.

    The wrong-code counter is saved outside the transaction that gets rolled back by the error,
    otherwise the lockout would never take effect.
    """
    try:
        return _complete(shipment_id, user, otp)
    except _WrongOtp:
        Shipment.objects.filter(pk=shipment_id).update(otp_attempts=F("otp_attempts") + 1)
        used = Shipment.objects.values_list("otp_attempts", flat=True).get(pk=shipment_id)
        left = OTP_MAX_ATTEMPTS - used
        raise BusinessError(
            "That code is not correct." + (f" {left} attempt(s) left." if left > 0 else " The code is now locked.")
        )


@transaction.atomic
def reset_otp(shipment_id):
    shipment = Shipment.objects.select_for_update().filter(pk=shipment_id).first()
    if shipment is None:
        raise BusinessError("Shipment not found.")
    if shipment.status not in ACTIVE_STATUSES:
        raise BusinessError("This shipment is already closed.")
    shipment.delivery_otp = new_otp()
    shipment.otp_attempts = 0
    shipment.save(update_fields=["delivery_otp", "otp_attempts", "updated_at"])
    return shipment


# ------------------------------------------------------------------ distance, zones and courier shipping


def prepare_shipment(shipment_id, *, force=False):
    """Fill in missing map coordinates from the addresses (free geocoder), then work out the distance.

    A parcel going further than the "local delivery distance" setting becomes a courier shipment: our riders only
    do local trips, so nobody is ever asked to drive to another state. Safe to call repeatedly; never raises.
    """
    try:
        s = Shipment.objects.select_related("order").filter(pk=shipment_id).first()
        if s is None:
            return None
        now = timezone.now()
        changed = []
        if (s.dest_lat is None or s.pickup_lat is None) and (force or s.geo_tried_at is None or now - s.geo_tried_at > GEO_RETRY):
            s.geo_tried_at = now
            changed.append("geo_tried_at")
            if s.dest_lat is None:
                found = geocode_address(s.dest_address, s.order.postal_code)
                if found:
                    s.dest_lat, s.dest_lng, s.dest_source = found[0], found[1], "geocoded"
                    changed += ["dest_lat", "dest_lng", "dest_source"]
            if s.pickup_lat is None and s.pickup_address:
                found = geocode_address(s.pickup_address, "")
                if found:
                    s.pickup_lat, s.pickup_lng, s.pickup_source = found[0], found[1], "geocoded"
                    changed += ["pickup_lat", "pickup_lng", "pickup_source"]
        if None not in (s.dest_lat, s.pickup_lat):
            km = Decimal(str(haversine_km(float(s.pickup_lat), float(s.pickup_lng), float(s.dest_lat), float(s.dest_lng)))).quantize(Decimal("0.1"))
            if km != s.distance_km:
                s.distance_km = km
                changed.append("distance_km")
            from adminpanel.models import PlatformSetting
            if s.mode == ShipmentMode.LOCAL and s.status in (ShipmentStatus.AWAITING_PARTNER, ShipmentStatus.ASSIGNED) and km > PlatformSetting.load().local_delivery_km:
                s.mode = ShipmentMode.COURIER
                changed.append("mode")
                if s.partner_id:  # it was assigned before we knew how far it goes
                    s.partner, s.assigned_at, s.status = None, None, ShipmentStatus.AWAITING_PARTNER
                    changed += ["partner", "assigned_at", "status"]
        if changed:
            s.save(update_fields=changed + ["updated_at"])
        return s
    except Exception:  # noqa: BLE001 - location look-ups are a convenience, never a reason to fail an order
        import logging
        logging.getLogger(__name__).exception("prepare_shipment failed for %s", shipment_id)
        return None


def partner_km(partner, shipment):
    """Straight-line km between the partner's base and the pickup point, or None if either is unknown."""
    if None in (partner.base_lat, partner.base_lng, shipment.pickup_lat, shipment.pickup_lng):
        return None
    return haversine_km(float(partner.base_lat), float(partner.base_lng), float(shipment.pickup_lat), float(shipment.pickup_lng))


def eligible_partners(shipment):
    """[(partner, km)] on duty, approved and working near this pickup, nearest first. Empty for courier parcels."""
    if shipment.mode == ShipmentMode.COURIER:
        return []
    from django.db.models import Count, Q
    partners = (DeliveryPartner.objects.select_related("user")
                .filter(user__is_active=True, is_available=True, approval="approved")
                .annotate(active_count=Count("shipments", filter=Q(shipments__status__in=ACTIVE_STATUSES))))
    out = []
    for p in partners:
        km = partner_km(p, shipment)
        if shipment.pickup_lat is None:      # we cannot tell where the pickup is: show everyone rather than hide all riders
            out.append((p, None))
        elif km is not None and km <= p.radius_km:
            out.append((p, km))
    out.sort(key=lambda pair: (pair[1] is None, pair[1] or 0))
    return out


def _clean_courier(courier_name, tracking_number, tracking_url, expected_delivery):
    name, number, url = str(courier_name or "").strip(), str(tracking_number or "").strip(), str(tracking_url or "").strip()
    if not (2 <= len(name) <= 60):
        raise BusinessError("Enter the courier company's name.")
    if not (4 <= len(number) <= 60):
        raise BusinessError("Enter the courier's tracking number.")
    if url and not (url.lower().startswith(("http://", "https://")) and len(url) <= 300):
        raise BusinessError("The tracking link must start with http:// or https://.")
    expected = None
    if expected_delivery:
        try:
            from datetime import date
            expected = date.fromisoformat(str(expected_delivery))
        except ValueError:
            raise BusinessError("Enter the expected delivery date as YYYY-MM-DD.")
        if expected < timezone.localdate() or expected > timezone.localdate() + timedelta(days=60):
            raise BusinessError("The expected delivery date must be within the next 60 days.")
    return name, number, url, expected


@transaction.atomic
def ship_via_courier(shipment_id, *, seller=None, courier_name="", tracking_number="", tracking_url="", expected_delivery=None):
    """Hand a parcel to a courier (any distance). Frees any local rider and tells the customer how to track it."""
    qs = Shipment.objects.select_for_update().select_related("order", "order__user")
    if seller is not None:
        qs = qs.filter(seller=seller)
    s = qs.filter(pk=shipment_id).first()
    if s is None:
        raise BusinessError("Shipment not found.")
    if s.status not in (ShipmentStatus.AWAITING_PARTNER, ShipmentStatus.ASSIGNED):
        raise BusinessError("This parcel has already left, so it can't be switched to a courier.")
    if not _live_items(s):
        raise BusinessError("Every item in this shipment was cancelled.")
    s.courier_name, s.tracking_number, s.tracking_url, s.expected_delivery = _clean_courier(courier_name, tracking_number, tracking_url, expected_delivery)
    s.mode, s.status, s.partner, s.assigned_at, s.courier_shipped_at = ShipmentMode.COURIER, ShipmentStatus.IN_TRANSIT, None, None, timezone.now()
    s.save()
    notify_safely(s.order.user, "order", "Your order is on its way by courier",
                  f"{s.courier_name}, tracking number {s.tracking_number}. Order {s.order.code}.", "/orders")
    return s


@transaction.atomic
def courier_mark_delivered(shipment_id, *, seller=None, by_admin=False):
    """The courier delivered it (confirmed by the seller or an admin). No OTP and no rider fee on this path."""
    qs = Shipment.objects.select_for_update().select_related("order", "order__user")
    if seller is not None:
        qs = qs.filter(seller=seller)
    s = qs.filter(pk=shipment_id).first()
    if s is None:
        raise BusinessError("Shipment not found.")
    if s.status != ShipmentStatus.IN_TRANSIT:
        raise BusinessError("Only a parcel that is in transit with a courier can be marked delivered.")
    order = Order.objects.select_for_update().get(pk=s.order_id)
    move_items(order, _live_items(s), "delivered")
    s.status, s.delivered_at, s.partner_fee = ShipmentStatus.DELIVERED, timezone.now(), 0
    s.save(update_fields=["status", "delivered_at", "partner_fee", "updated_at"])
    notify_safely(order.user, "order", "Your order was delivered", f"Order {order.code} has been delivered.", "/orders")
    if by_admin and s.seller_id:
        SellerNotification.objects.create(seller_id=s.seller_id, order=order, title="Delivered", message=f"Order {order.code} was marked delivered by SmartCart.")
    return s
