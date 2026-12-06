from .models import LocationPing, ShipmentMode, ShipmentStatus


def _f(value):
    return float(value) if value is not None else None


def point(lat, lng):
    return {"lat": _f(lat), "lng": _f(lng)} if lat is not None and lng is not None else None


def partner_row(partner, active_count=None):
    row = {
        "id": partner.id,
        "user_id": partner.user_id,
        "name": partner.user.name,
        "email": partner.user.email,
        "phone": partner.phone,
        "vehicle_type": partner.vehicle_type,
        "vehicle_number": partner.vehicle_number,
        "is_available": partner.is_available,
        "is_active": partner.user.is_active,
        "approval": partner.approval,
        "approval_note": partner.approval_note,
        "must_change_password": partner.must_change_password,
        "avatar_url": partner.user.avatar_url,
        "base_lat": _f(partner.base_lat),
        "base_lng": _f(partner.base_lng),
        "base_label": partner.base_label,
        "radius_km": partner.radius_km,
        "area_set": partner.base_lat is not None,
        "created_at": partner.created_at,
    }
    if active_count is not None:
        row["active_shipments"] = active_count
    return row


def shipment_core(s):
    """Fields every audience may see."""
    items = list(s.items.all())
    return {
        "id": s.id,
        "code": s.code,
        "order_id": s.order_id,
        "order_code": s.order.code,
        "status": s.status,
        "items": [{"id": i.id, "name": i.name, "quantity": i.quantity, "status": i.status} for i in items],
        "pickup": point(s.pickup_lat, s.pickup_lng),
        "pickup_address": s.pickup_address,
        "destination": point(s.dest_lat, s.dest_lng),
        "destination_address": s.dest_address,
        "eta": s.eta,
        "location": point(s.last_lat, s.last_lng),
        "last_ping_at": s.last_ping_at,
        "is_demo": s.last_ping_simulated,
        "assigned_at": s.assigned_at,
        "started_at": s.started_at,
        "delivered_at": s.delivered_at,
        "mode": s.mode,
        "distance_km": _f(s.distance_km),
        "location_source": {"pickup": s.pickup_source, "destination": s.dest_source},
        "courier": ({"name": s.courier_name, "tracking_number": s.tracking_number, "tracking_url": s.tracking_url,
                     "expected_delivery": s.expected_delivery, "shipped_at": s.courier_shipped_at} if s.mode == ShipmentMode.COURIER and s.courier_name else None),
    }


def customer_payload(s, trail_limit=60):
    """What the customer sees. The OTP is revealed only while the parcel is out for delivery."""
    out = shipment_core(s)
    partner = s.partner
    out["partner"] = (
        {"name": partner.user.name, "phone": partner.phone, "vehicle": partner.get_vehicle_type_display(),
         "vehicle_number": partner.vehicle_number}
        if partner else None
    )
    out["delivery_otp"] = s.delivery_otp if s.status == ShipmentStatus.OUT_FOR_DELIVERY else None
    pings = list(LocationPing.objects.filter(shipment=s).order_by("-created_at")[:trail_limit])
    out["trail"] = [point(p.lat, p.lng) for p in reversed(pings)]
    return out


def partner_payload(s):
    out = shipment_core(s)
    order = s.order
    out["customer"] = {"name": order.shipping_name, "phone": order.phone, "instructions": order.delivery_instructions}
    out["payment"] = {
        "method": order.payment_method,
        # Cash the partner must collect at the door.
        "collect_cash": str(order.total) if order.payment_method == "cod" and order.payment_status == "cod_pending" else None,
    }
    out["otp_attempts"] = s.otp_attempts
    return out


def staff_payload(s):
    """Seller and admin view: assignment details, no OTP."""
    out = shipment_core(s)
    out["partner"] = (
        {"id": s.partner_id, "name": s.partner.user.name, "phone": s.partner.phone} if s.partner else None
    )
    out["seller_name"] = s.seller.name if s.seller else None
    out["otp_attempts"] = s.otp_attempts
    out["customer_name"] = s.order.shipping_name
    out["eligible_partners"] = []
    if s.mode == ShipmentMode.LOCAL and s.status in (ShipmentStatus.AWAITING_PARTNER, ShipmentStatus.ASSIGNED):
        from .services import eligible_partners  # imported here: services imports this module's siblings
        out["eligible_partners"] = [{**partner_row(p, p.active_count), "distance_km": round(km, 1) if km is not None else None} for p, km in eligible_partners(s)]
    return out
