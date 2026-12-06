# SmartCart - Local riders vs courier, working areas, missing map pins

Apply after the earlier zips, then:
```bash
cd backend
python manage.py migrate        # delivery 0004, adminpanel 0004
python manage.py test delivery  # old + new delivery tests
```
Optional env vars: `GEOCODER_BASE_URL`, `GEOCODER_USER_AGENT` (address lookup), `ROUTING_BASE_URL` (directions).

## The problem this solves
A Hyderabad rider could be assigned a parcel from a seller in Uttar Pradesh to a customer in Maharashtra. Now:
- Every shipment knows its pickup-to-drop distance. Beyond **Admin > Settings > Local delivery distance** (default 40 km) it becomes a **courier** shipment. Riders can never be assigned to it (not even by an admin).
- Riders set a **working area** (current location or PIN code, plus a 5-60 km radius) from Home/Profile. Sellers only see on-duty riders whose area covers the pickup point, with the distance shown. Admins can still override for local parcels.
- **Courier flow:** the seller clicks "Ship by courier" (Deliveries page), enters courier name, tracking number, optional link and expected date. The customer sees it on the tracking page and is notified. When the courier delivers, the seller (or an admin) clicks "Mark delivered". A seller can also choose courier for a nearby parcel (for example no rider available).
- Existing riders have no working area yet: sellers won't see them until they set one (admins can still assign them).

## Orders with no map pin
- The route screen no longer fails. We look the address up (free OpenStreetMap geocoder) and mark it "location found from the address, confirm with the customer". If even that fails, "Open in Google Maps" searches by the address text.
- The same lookup fills a seller's missing pickup pin and a rider's PIN-code area.

## Also fixed
The rider History tab referenced a status that does not exist and would have errored. It now works.
