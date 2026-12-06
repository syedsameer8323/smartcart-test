import { useEffect, useState } from "react";
import MapPicker from "../../components/MapPicker.jsx";
import { useToast } from "../../components/Toast.jsx";
import { EmptyState, PageHeader, Skeleton, StatusBadge } from "../../components/ui.jsx";
import { parseApiError } from "../../services/api.js";
import { sellerApi } from "../../services/shop.js";
import { useAsync } from "../../utils/hooks.js";
import "../../styles/delivery.css";

function PickupCard() {
  const toast = useToast();
  const [pin, setPin] = useState(null);
  const [address, setAddress] = useState("");
  const [loaded, setLoaded] = useState(false);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    sellerApi.pickup().then(({ data }) => {
      setAddress(data.pickup_address || "");
      if (data.pickup_lat != null) setPin({ lat: data.pickup_lat, lng: data.pickup_lng });
    }).finally(() => setLoaded(true));
  }, []);

  const save = async () => {
    if (!pin) return toast.error("Tap the map to drop a pin on your shop first.");
    setBusy(true);
    try {
      await sellerApi.savePickup({ pickup_lat: pin.lat, pickup_lng: pin.lng, pickup_address: address });
      toast.success("Pickup location saved.");
    } catch (e) {
      toast.error(parseApiError(e).message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <section className="panel pad">
      <h3>Pickup location</h3>
      <p className="muted small">Delivery partners collect your parcels here, and customers see it on the tracking map. Used for new shipments.</p>
      {loaded && <MapPicker value={pin} onChange={setPin} height={240} />}
      <div className="adm-field">
        <label htmlFor="pk-address">Pickup address</label>
        <input id="pk-address" className="ctl" maxLength={300} value={address} onChange={(e) => setAddress(e.target.value)} placeholder="Shop name, street, area" />
      </div>
      <button className="btn btn-primary" onClick={save} disabled={busy}>{busy ? "Saving…" : "Save pickup location"}</button>
    </section>
  );
}

const COURIERS = ["India Post", "Delhivery", "DTDC", "Blue Dart", "Ecom Express", "XpressBees", "Shadowfax"];
const EMPTY_FORM = { courier_name: "", tracking_number: "", tracking_url: "", expected_delivery: "" };

export default function Deliveries() {
  const toast = useToast();
  const res = useAsync(() => sellerApi.shipments(), []);
  const rows = res.data?.results || [];
  const [busyId, setBusyId] = useState(null);
  const [choice, setChoice] = useState({});
  const [courierFor, setCourierFor] = useState(null);
  const [form, setForm] = useState(EMPTY_FORM);

  // Keep statuses fresh while the page is open.
  useEffect(() => {
    const t = window.setInterval(() => !document.hidden && res.reload(), 20000);
    return () => window.clearInterval(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const run = async (id, fn, ok) => {
    setBusyId(id);
    try { await fn(); toast.success(ok); res.reload(); return true; } catch (e) { toast.error(parseApiError(e).message); return false; } finally { setBusyId(null); }
  };
  const assign = (s) => {
    const pid = choice[s.id] || s.partner?.id;
    if (!pid) return toast.error("Choose a delivery partner first.");
    return run(s.id, () => sellerApi.assignShipment(s.id, Number(pid)), "Delivery partner assigned.");
  };
  const openCourier = (s) => { setForm(EMPTY_FORM); setCourierFor(s.id); };
  const sendCourier = async (s) => {
    const body = { ...form }; Object.keys(body).forEach((k) => !body[k] && delete body[k]);
    if (await run(s.id, () => sellerApi.shipViaCourier(s.id, body), "Marked as shipped by courier. The customer can see the tracking number.")) setCourierFor(null);
  };

  return (
    <>
      <PageHeader title="Deliveries" subtitle="Nearby parcels go with a local rider. Far-away parcels ship by courier." />
      <section className="panel flush">
        {res.error ? (
          <EmptyState icon="alert" title="Couldn't load deliveries" text={res.error} action={<button className="btn btn-primary" onClick={res.reload}>Try again</button>} />
        ) : res.loading && !res.data ? (
          <div className="pad"><Skeleton className="sk-hero" /></div>
        ) : rows.length === 0 ? (
          <EmptyState icon="truck" title="No shipments yet" text="When you mark an order item as shipped, a shipment appears here: assign a rider or ship it by courier." />
        ) : (
          <div className="table-wrap">
            <table className="table">
              <thead><tr><th>Order</th><th>Items</th><th>Status</th><th>How it ships</th><th /></tr></thead>
              <tbody>
                {rows.map((s) => {
                  const open = ["awaiting_partner", "assigned"].includes(s.status);
                  const courier = s.mode === "courier";
                  const eligible = s.eligible_partners || [];
                  return [
                    <tr key={s.id}>
                      <td><b>{s.order_code}</b><small className="muted block">{s.customer_name}</small></td>
                      <td className="wrap">{s.items.map((i) => `${i.name} ×${i.quantity}`).join(", ")}</td>
                      <td>
                        <StatusBadge status={s.status} />
                        {s.status === "out_for_delivery" && s.eta && <small className="muted block">ETA {new Date(s.eta).toLocaleTimeString("en-IN", { hour: "numeric", minute: "2-digit" })}</small>}
                      </td>
                      <td>
                        <span className={`mode-chip ${courier ? "courier" : ""}`} style={{ marginLeft: 0 }}>{courier ? "Courier" : "Local rider"}{s.distance_km != null ? ` · ${Math.round(s.distance_km)} km` : ""}</span>
                        {courier && s.courier && (
                          <small className="block" style={{ marginTop: ".3rem" }}>{s.courier.name} · {s.courier.tracking_number}
                            {s.courier.tracking_url && <> · <a href={s.courier.tracking_url} target="_blank" rel="noreferrer">track</a></>}
                            {s.courier.expected_delivery && <span className="muted"> · by {new Date(`${s.courier.expected_delivery}T00:00:00`).toLocaleDateString("en-IN", { day: "numeric", month: "short" })}</span>}</small>
                        )}
                        {open && courier && <small className="muted block" style={{ marginTop: ".3rem" }}>Too far for a local rider. Hand it to a courier and add the tracking number.</small>}
                        {open && !courier && (
                          eligible.length === 0 ? <small className="muted block" style={{ marginTop: ".3rem" }}>No rider on duty works near your pickup point. Ship it by courier instead.</small> : (
                            <select className="ctl" style={{ marginTop: ".3rem" }} aria-label={`Partner for ${s.order_code}`} value={choice[s.id] ?? s.partner?.id ?? ""} onChange={(e) => setChoice({ ...choice, [s.id]: e.target.value })}>
                              <option value="">Select a rider…</option>
                              {eligible.map((p) => <option key={p.id} value={p.id}>{p.name}{p.distance_km != null ? ` · ${p.distance_km} km away` : ""} · {p.active_shipments} active</option>)}
                            </select>
                          )
                        )}
                        {!open && !courier && <small className="block">{s.partner?.name || "—"}</small>}
                        {s.location_source?.pickup === "geocoded" && open && <small className="muted block">Pickup location was found from your address. Pin it on the map below for accuracy.</small>}
                      </td>
                      <td className="right nowrap">
                        {open && !courier && eligible.length > 0 && <button className="btn btn-primary btn-sm" disabled={busyId === s.id} onClick={() => assign(s)}>{s.partner ? "Reassign" : "Assign"}</button>}
                        {open && <button className={`btn ${courier ? "btn-primary" : "btn-outline"} btn-sm`} style={{ marginLeft: ".4rem" }} disabled={busyId === s.id} onClick={() => openCourier(s)}>Ship by courier</button>}
                        {s.status === "in_transit" && <button className="btn btn-primary btn-sm" disabled={busyId === s.id} onClick={() => run(s.id, () => sellerApi.courierDelivered(s.id), "Marked as delivered.")}>Mark delivered</button>}
                      </td>
                    </tr>,
                    courierFor === s.id && (
                      <tr key={`${s.id}-c`}><td colSpan={5} style={{ padding: 0 }}>
                        <div className="courier-form">
                          <div className="adm-field"><label htmlFor={`cn-${s.id}`}>Courier company</label>
                            <input id={`cn-${s.id}`} className="ctl" list="courier-list" value={form.courier_name} onChange={(e) => setForm({ ...form, courier_name: e.target.value })} placeholder="e.g. Delhivery" />
                            <datalist id="courier-list">{COURIERS.map((c) => <option key={c} value={c} />)}</datalist></div>
                          <div className="adm-field"><label htmlFor={`tn-${s.id}`}>Tracking number</label>
                            <input id={`tn-${s.id}`} className="ctl" value={form.tracking_number} onChange={(e) => setForm({ ...form, tracking_number: e.target.value })} /></div>
                          <div className="adm-field"><label htmlFor={`tu-${s.id}`}>Tracking link (optional)</label>
                            <input id={`tu-${s.id}`} className="ctl" inputMode="url" value={form.tracking_url} onChange={(e) => setForm({ ...form, tracking_url: e.target.value })} placeholder="https://" /></div>
                          <div className="adm-field"><label htmlFor={`ed-${s.id}`}>Expected delivery (optional)</label>
                            <input id={`ed-${s.id}`} className="ctl" type="date" value={form.expected_delivery} onChange={(e) => setForm({ ...form, expected_delivery: e.target.value })} /></div>
                          <div style={{ display: "flex", gap: ".5rem", alignItems: "end" }}>
                            <button className="btn btn-primary" disabled={busyId === s.id || !form.courier_name || !form.tracking_number} onClick={() => sendCourier(s)}>Save and ship</button>
                            <button className="btn btn-ghost" onClick={() => setCourierFor(null)}>Cancel</button>
                          </div>
                        </div>
                      </td></tr>
                    ),
                  ];
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>
      <PickupCard />
    </>
  );
}
