from flask import Flask
import threading
import time
from datetime import datetime
import firebase_admin
from firebase_admin import credentials, db

# ====================================================
# 🚍 BUS KALMAN FILTER PREDICTOR (Railway Version)
# ====================================================

# ---- Kalman Filter Class ----
class KalmanFilter:
    def __init__(self, process_noise=2.0, measurement_noise=10.0, estimation_error=10.0, initial_estimate=120.0):
        self.Q = process_noise
        self.R = measurement_noise
        self.P = estimation_error
        self.x = initial_estimate
        self.measurement_count = 0

    def update(self, measurement):
        if abs(measurement - self.x) > 60:
            print(f" ⚠️ Ignoring outlier: {measurement:.1f} min (estimate: {self.x:.1f})")
            return self.x
        self.P += self.Q
        K = self.P / (self.P + self.R)
        self.x += K * (measurement - self.x)
        self.P *= (1 - K)
        self.measurement_count += 1
        return self.x


# ---- Firebase Initialization ----
try:
    cred = credentials.Certificate("serviceAccountKey.json")
    firebase_admin.initialize_app(cred, {
        "databaseURL": "https://buswisee-default-rtdb.asia-southeast1.firebasedatabase.app/"
    })
    print("✅ Firebase connected\n")
except Exception as e:
    print(f"❌ Firebase init error: {e}")
    exit(1)


# ---- Global States ----
bus_states = {}
last_seen_timestamp = {}
DESTINATIONS = ["Gensan", "Kidapawan", "Cotabato"]


# ---- Helper Functions ----
def parse_time(ts_str):
    if not ts_str:
        return None
    for fmt in ["%Y-%m-%d %I:%M:%S.%f %p", "%Y-%m-%d %I:%M:%S %p"]:
        try:
            return datetime.strptime(ts_str, fmt)
        except:
            continue
    return None


def get_destination(status):
    for dest in DESTINATIONS:
        if f"Departed from {dest}" in status or f"Arrived at {dest}" in status:
            return dest.lower()
    return None


def load_kalman_state(bus_name, route):
    try:
        path = f"/buses/{bus_name}/kalman_state/{route}"
        saved = db.reference(path).get()
        if saved and isinstance(saved, dict) and "x" in saved:
            x_val = float(saved["x"])
            kalman = KalmanFilter(initial_estimate=x_val)
            kalman.P = float(saved.get("P", 10.0))
            kalman.measurement_count = int(saved.get("measurement_count", 0))
            print(f" 📂 [{bus_name}] Loaded {route}: est={kalman.x:.1f}min, trips={kalman.measurement_count}")
            return kalman
        else:
            print(f" 🆕 [{bus_name}] New {route} route → starting at 120 min")
            return KalmanFilter(initial_estimate=120)
    except Exception as e:
        print(f" ⚠️ [{bus_name}] Load {route} error: {e}")
        return KalmanFilter(initial_estimate=120)


def save_kalman_state(bus_name, route, kalman):
    try:
        path = f"/buses/{bus_name}/kalman_state/{route}"
        db.reference(path).update({
            "x": kalman.x,
            "P": kalman.P,
            "est_time": kalman.x,
            "measurement_count": kalman.measurement_count,
            "last_updated": datetime.now().isoformat()
        })
    except Exception as e:
        print(f" ⚠️ [{bus_name}] Save {route} error: {e}")


def ensure_bus_state(bus_name):
    if bus_name not in bus_states:
        bus_states[bus_name] = {"routes": {}}
        for dest in ["gensan", "kidapawan", "cotabato"]:
            bus_states[bus_name]["routes"][dest] = {
                "kalman": load_kalman_state(bus_name, dest),
                "last_departure": None,
                "departure_time": None
            }


def process_status(bus_name, status, timestamp):
    ensure_bus_state(bus_name)
    ts = parse_time(timestamp)
    if not ts:
        return

    dest = get_destination(status)
    if not dest:
        return

    route_state = bus_states[bus_name]["routes"][dest]

    # Departures
    if f"Departed from Davao" in status:
        route_state["last_departure"] = "Davao"
        route_state["departure_time"] = ts
        print(f"[{bus_name}] 🚌 Departed Davao → {dest.capitalize()} at {ts.strftime('%H:%M:%S')}")

    elif f"Departed from {dest.capitalize()}" in status:
        route_state["last_departure"] = dest.capitalize()
        route_state["departure_time"] = ts
        print(f"[{bus_name}] 🚌 Departed {dest.capitalize()} → Davao at {ts.strftime('%H:%M:%S')}")

    # Arrivals
    elif f"Arrived at {dest.capitalize()}" in status and route_state["last_departure"] == "Davao":
        travel = (ts - route_state["departure_time"]).total_seconds() / 60
        if travel < 10 or travel > 600:
            print(f" ⚠️ [{bus_name}] Invalid trip time: {travel:.1f} min")
            return
        new_est = route_state["kalman"].update(travel)
        print(f"[{bus_name}] ✅ Davao→{dest.capitalize()}: {travel:.1f}min | Est: {new_est:.1f}min | Trips: {route_state['kalman'].measurement_count}")
        save_kalman_state(bus_name, dest, route_state["kalman"])
        route_state["last_departure"] = None

    elif "Arrived at Davao" in status and route_state["last_departure"] == dest.capitalize():
        travel = (ts - route_state["departure_time"]).total_seconds() / 60
        if travel < 10 or travel > 600:
            print(f" ⚠️ [{bus_name}] Invalid return time: {travel:.1f} min")
            return
        new_est = route_state["kalman"].update(travel)
        print(f"[{bus_name}] ✅ {dest.capitalize()}→Davao: {travel:.1f}min | Est: {new_est:.1f}min | Trips: {route_state['kalman'].measurement_count}")
        save_kalman_state(bus_name, dest, route_state["kalman"])
        route_state["last_departure"] = None


# ---- Polling Loop ----
def poll_firebase():
    print("📡 Polling Firebase every 3 seconds...\n")
    first_run = True
    while True:
        try:
            for bus_name in ["BUS_A", "BUS_B", "BUS_C"]:
                bus_data = db.reference(f"/buses/{bus_name}/current_status").get()
                if first_run and bus_data:
                    print(f"[{bus_name}] Status: {bus_data.get('status')} | Timestamp: {bus_data.get('received_timestamp')}")
                if bus_data and isinstance(bus_data, dict):
                    status = bus_data.get("status")
                    ts = bus_data.get("received_timestamp") or bus_data.get("scan_timestamp")
                    if ts and ts != last_seen_timestamp.get(bus_name):
                        last_seen_timestamp[bus_name] = ts
                        process_status(bus_name, status, ts)
            first_run = False
            time.sleep(3)
        except Exception as e:
            print(f"❌ Polling error: {e}")
            time.sleep(5)


# ---- Flask Web Server (keeps Railway alive) ----
app = Flask(__name__)

@app.route("/")
def home():
    return "🚍 Kalman filter worker is running on Railway!"

# Start background thread automatically
threading.Thread(target=poll_firebase, daemon=True).start()

# ---- Run Flask server ----
if __name__ == "__main__":
    print("=" * 60)
    print("🚀 KALMAN FILTER RUNNING ON RAILWAY")
    print("=" * 60 + "\n")
    app.run(host="0.0.0.0", port=5000)
