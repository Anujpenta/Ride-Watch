from fastapi import FastAPI, Depends, WebSocket
from pydantic import BaseModel
from sqlalchemy.orm import Session
from database import SessionLocal, LocationRecord, Driver, Trip, init_db
import datetime
import asyncio
import time
from anomaly_detector import detect_anomalies
from lstm_model import train_model, predict_anomalies
from redis_client import publish_location
from ride_matching import sync_drivers_from_locations, find_nearest_idle_driver, haversine_distance
from fare_estimator import get_route_info, calculate_fare
from demand_forecasting import predict_demand, get_highest_demand_zone, train_demand_model

app = FastAPI()

from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse

@app.get("/dashboard", response_class=HTMLResponse)
def dashboard():
    with open("templates/index.html", encoding="utf-8") as f:
        return f.read()

from prometheus_fastapi_instrumentator import Instrumentator
Instrumentator().instrument(app).expose(app)

from prometheus_client import Counter, Histogram

anomalies_detected = Counter(
    "ridewatch_anomalies_detected_total",
    "Total anomalies detected",
    ["type"]
)

location_updates = Counter(
    "ridewatch_location_updates_total",
    "Total location updates received"
)

model_inference_time = Histogram(
    "ridewatch_model_inference_seconds",
    "Time taken for anomaly detection"
)

init_db()
train_demand_model()

class LocationUpdate(BaseModel):
    driver_id: str
    latitude: float
    longitude: float
    speed: float

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

@app.get("/")
def home():
    return {"message": "RideWatch API is running"}

@app.post("/location")
def update_location(location: LocationUpdate, db: Session = Depends(get_db)):
    record = LocationRecord(
        driver_id=location.driver_id,
        latitude=location.latitude,
        longitude=location.longitude,
        speed=location.speed
    )
    db.add(record)
    db.commit()
    location_updates.inc()
    publish_location(location.driver_id, {
        "driver_id": location.driver_id,
        "latitude": location.latitude,
        "longitude": location.longitude,
        "speed": location.speed
    })
    return {
        "status": "saved",
        "driver_id": location.driver_id,
        "coordinates": {
            "lat": location.latitude,
            "lng": location.longitude
        },
        "speed_kmh": location.speed
    }

@app.get("/locations")
def get_locations(db: Session = Depends(get_db)):
    records = db.query(LocationRecord).all()
    return records

@app.get("/locations/{driver_id}")
def get_driver_locations(driver_id: str, minutes: int = 10, db: Session = Depends(get_db)):
    cutoff = datetime.datetime.utcnow() - datetime.timedelta(minutes=minutes)
    records = db.query(LocationRecord).filter(
        LocationRecord.driver_id == driver_id,
        LocationRecord.timestamp >= cutoff
    ).all()
    return {
        "driver_id": driver_id,
        "last_minutes": minutes,
        "total_updates": len(records),
        "locations": records
    }

@app.get("/anomalies/{driver_id}")
def get_anomalies(driver_id: str, minutes: int = 10, db: Session = Depends(get_db)):
    cutoff = datetime.datetime.utcnow() - datetime.timedelta(minutes=minutes)
    records = db.query(LocationRecord).filter(
        LocationRecord.driver_id == driver_id,
        LocationRecord.timestamp >= cutoff
    ).order_by(LocationRecord.timestamp).all()

    locations = [
        {
            "id": r.id,
            "driver_id": r.driver_id,
            "latitude": r.latitude,
            "longitude": r.longitude,
            "speed": r.speed,
            "timestamp": r.timestamp
        }
        for r in records
    ]

    start = time.time()
    anomalies = detect_anomalies(locations)
    model_inference_time.observe(time.time() - start)

    for a in anomalies:
        anomalies_detected.labels(type="rule_based").inc()

    return {
        "driver_id": driver_id,
        "records_analyzed": len(locations),
        "anomalies_found": len(anomalies),
        "anomalies": anomalies
    }

active_connections: list[WebSocket] = []

@app.websocket("/ws/driver/{driver_id}")
async def driver_websocket(websocket: WebSocket, driver_id: str, db: Session = Depends(get_db)):
    await websocket.accept()
    active_connections.append(websocket)
    print(f"Driver {driver_id} connected via WebSocket")

    try:
        while True:
            record = db.query(LocationRecord).filter(
                LocationRecord.driver_id == driver_id
            ).order_by(LocationRecord.id.desc()).first()

            if record:
                await websocket.send_json({
                    "driver_id": record.driver_id,
                    "latitude": record.latitude,
                    "longitude": record.longitude,
                    "speed": record.speed,
                    "timestamp": str(record.timestamp)
                })

            await asyncio.sleep(2)

    except Exception as e:
        print(f"Driver {driver_id} disconnected: {e}")
        active_connections.remove(websocket)

@app.post("/train/{driver_id}")
def train_driver_model(driver_id: str, db: Session = Depends(get_db)):
    records = db.query(LocationRecord).filter(
        LocationRecord.driver_id == driver_id
    ).order_by(LocationRecord.timestamp).all()

    locations = [
        {
            "id": r.id,
            "driver_id": r.driver_id,
            "latitude": r.latitude,
            "longitude": r.longitude,
            "speed": r.speed,
            "timestamp": r.timestamp
        }
        for r in records
    ]

    model, scaler, message = train_model(locations)

    return {
        "driver_id": driver_id,
        "records_used": len(locations),
        "status": message
    }

@app.get("/anomalies/lstm/{driver_id}")
def get_lstm_anomalies(driver_id: str, minutes: int = 30, db: Session = Depends(get_db)):
    cutoff = datetime.datetime.utcnow() - datetime.timedelta(minutes=minutes)
    records = db.query(LocationRecord).filter(
        LocationRecord.driver_id == driver_id,
        LocationRecord.timestamp >= cutoff
    ).order_by(LocationRecord.timestamp).all()

    locations = [
        {
            "id": r.id,
            "driver_id": r.driver_id,
            "latitude": r.latitude,
            "longitude": r.longitude,
            "speed": r.speed,
            "timestamp": r.timestamp
        }
        for r in records
    ]

    anomalies, message = predict_anomalies(locations)

    return {
        "driver_id": driver_id,
        "records_analyzed": len(locations),
        "anomalies_found": len(anomalies),
        "message": message,
        "anomalies": anomalies
    }


class RideRequest(BaseModel):
    rider_id: str
    pickup_lat: float
    pickup_lng: float
    dropoff_lat: float
    dropoff_lng: float

@app.post("/ride/request")
def request_ride(ride: RideRequest, db: Session = Depends(get_db)):
    sync_drivers_from_locations(db)

    result = find_nearest_idle_driver(db, ride.pickup_lat, ride.pickup_lng)

    if result is None or result[0] is None:
        return {"status": "no_drivers_available"}

    driver, distance_to_driver = result

    distance_km, duration_min = get_route_info(
        ride.pickup_lat, ride.pickup_lng, ride.dropoff_lat, ride.dropoff_lng
    )

    fare = None
    if distance_km is not None:
        fare = calculate_fare(distance_km, duration_min)

    trip = Trip(
        rider_id=ride.rider_id,
        driver_id=driver.driver_id,
        pickup_lat=ride.pickup_lat,
        pickup_lng=ride.pickup_lng,
        dropoff_lat=ride.dropoff_lat,
        dropoff_lng=ride.dropoff_lng,
        distance_km=distance_km,
        duration_min=duration_min,
        fare=fare,
        status="matched"
    )
    db.add(trip)

    driver.status = "en_route_to_pickup"
    driver.dest_lat = ride.pickup_lat
    driver.dest_lng = ride.pickup_lng

    db.commit()
    db.refresh(trip)

    return {
        "status": "matched",
        "trip_id": trip.id,
        "driver_id": driver.driver_id,
        "driver_pickup_distance_km": round(distance_to_driver, 2),
        "driver_location": {
            "lat": driver.latitude,
            "lng": driver.longitude
        },
        "trip_distance_km": distance_km,
        "trip_duration_min": duration_min,
        "estimated_fare": fare
    }


@app.get("/driver/destination/{driver_id}")
def get_driver_destination(driver_id: str, db: Session = Depends(get_db)):
    driver = db.query(Driver).filter(Driver.driver_id == driver_id).first()

    if not driver or driver.dest_lat is None or driver.dest_lng is None:
        return {"has_destination": False}

    active_trip = db.query(Trip).filter(
        Trip.driver_id == driver_id,
        Trip.status.in_(["matched", "in_progress"])
    ).order_by(Trip.id.desc()).first()

    return {
        "has_destination": True,
        "status": driver.status,
        "dest_lat": driver.dest_lat,
        "dest_lng": driver.dest_lng,
        "trip_id": active_trip.id if active_trip else None
    }


@app.get("/trip/status/{trip_id}")
def get_trip_status(trip_id: int, db: Session = Depends(get_db)):
    sync_drivers_from_locations(db)

    trip = db.query(Trip).filter(Trip.id == trip_id).first()
    if not trip:
        return {"status": "not_found"}

    driver = db.query(Driver).filter(Driver.driver_id == trip.driver_id).first()
    if not driver or driver.latitude is None:
        return {"status": "driver_unavailable"}

    if driver.status == "en_route_to_pickup":
        target_lat, target_lng = trip.pickup_lat, trip.pickup_lng
    else:
        target_lat, target_lng = trip.dropoff_lat, trip.dropoff_lng

    current_distance = haversine_distance(
        driver.latitude, driver.longitude, target_lat, target_lng
    )

    return {
        "status": "ok",
        "trip_status": trip.status,
        "driver_status": driver.status,
        "driver_id": driver.driver_id,
        "driver_location": {"lat": driver.latitude, "lng": driver.longitude},
        "current_distance_km": round(current_distance, 2)
    }


@app.post("/trip/arrive/{trip_id}")
def arrive_at_destination(trip_id: int, db: Session = Depends(get_db)):
    trip = db.query(Trip).filter(Trip.id == trip_id).first()
    if not trip:
        return {"status": "not_found"}

    driver = db.query(Driver).filter(Driver.driver_id == trip.driver_id).first()
    if not driver:
        return {"status": "driver_not_found"}

    if trip.status == "matched":
        trip.status = "in_progress"
        driver.status = "on_trip"
        driver.dest_lat = trip.dropoff_lat
        driver.dest_lng = trip.dropoff_lng
        db.commit()
        print(f"[{driver.driver_id}] Arrived at pickup, heading to dropoff")
        return {"status": "in_progress", "next": "dropoff"}

    elif trip.status == "in_progress":
        trip.status = "completed"
        driver.status = "idle"
        driver.dest_lat = None
        driver.dest_lng = None
        db.commit()
        print(f"[{driver.driver_id}] Trip completed, back to idle")
        return {"status": "completed"}

    return {"status": "no_action"}


# ─── INNOVATION 1: DEMAND FORECAST + DRIVER POSITIONING ───

@app.get("/demand")
def get_demand_forecast(hour: int = None, day: int = None):
    from datetime import datetime
    now = datetime.now()
    if hour is None:
        hour = now.hour
    if day is None:
        day = now.weekday()
    predictions = predict_demand(hour, day)
    return {
        "hour": hour,
        "day_of_week": day,
        "forecast": predictions
    }

@app.get("/driver/suggestion/{driver_id}")
def get_driver_suggestion(driver_id: str, db: Session = Depends(get_db)):
    """Tell an idle driver where to move based on demand forecast."""
    from datetime import datetime
    driver = db.query(Driver).filter(Driver.driver_id == driver_id).first()
    if not driver:
        return {"status": "driver_not_found"}
    if driver.status != "idle":
        return {"status": "driver_busy", "current_status": driver.status}

    now = datetime.now()
    best_zone = get_highest_demand_zone(now.hour, now.weekday())

    if not best_zone:
        return {"status": "no_suggestion"}

    return {
        "status": "suggestion_available",
        "driver_id": driver_id,
        "move_to_zone": best_zone["zone"],
        "zone_lat": best_zone["lat"],
        "zone_lng": best_zone["lng"],
        "predicted_demand": best_zone["predicted_demand"],
        "demand_level": best_zone["level"],
        "reason": f"High ride demand predicted in {best_zone['zone']} right now"
    }


# ─── INNOVATION 2: LIVE TRIP SAFETY SCORE ───

@app.get("/trip/safety/{trip_id}")
def get_trip_safety(trip_id: int, db: Session = Depends(get_db)):
    """Live safety score during a trip based on recent driver behavior."""
    trip = db.query(Trip).filter(Trip.id == trip_id).first()
    if not trip:
        return {"status": "not_found"}

    if trip.status not in ["in_progress", "matched"]:
        return {"status": "trip_not_active", "trip_status": trip.status}

    records = db.query(LocationRecord).filter(
        LocationRecord.driver_id == trip.driver_id
    ).order_by(LocationRecord.id.desc()).limit(10).all()

    if len(records) < 2:
        return {"status": "ok", "safety_score": 100, "flags": [], "label": "SAFE", "color": "#4ade80"}

    locations = [
        {
            "id": r.id,
            "driver_id": r.driver_id,
            "latitude": r.latitude,
            "longitude": r.longitude,
            "speed": r.speed,
            "timestamp": r.timestamp
        }
        for r in reversed(records)
    ]

    anomalies = detect_anomalies(locations)

    score = 100
    deductions = []
    for anomaly in anomalies:
        for flag in anomaly["anomalies"]:
            if flag["type"] == "speed_spike":
                score -= 20
                deductions.append("⚡ Speed spike detected")
            elif flag["type"] == "erratic_speed":
                score -= 15
                deductions.append("⚠️ Erratic driving detected")
            elif flag["type"] == "gps_jump":
                score -= 10
                deductions.append("📍 GPS anomaly detected")

    score = max(0, score)

    if score >= 80:
        label = "SAFE"
        color = "#4ade80"
    elif score >= 50:
        label = "CAUTION"
        color = "#f97316"
    else:
        label = "UNSAFE"
        color = "#e94560"

    return {
        "status": "ok",
        "trip_id": trip_id,
        "driver_id": trip.driver_id,
        "safety_score": score,
        "label": label,
        "color": color,
        "flags": list(set(deductions))
    }


# ─── INNOVATION 3: PREDICTIVE ETA ───

@app.get("/trip/eta/{trip_id}")
def get_predictive_eta(trip_id: int, db: Session = Depends(get_db)):
    """Compare original promised ETA vs current predicted ETA."""
    sync_drivers_from_locations(db)

    trip = db.query(Trip).filter(Trip.id == trip_id).first()
    if not trip:
        return {"status": "not_found"}

    driver = db.query(Driver).filter(Driver.driver_id == trip.driver_id).first()
    if not driver or driver.latitude is None:
        return {"status": "driver_unavailable"}

    current_distance = haversine_distance(
        driver.latitude, driver.longitude,
        trip.dropoff_lat, trip.dropoff_lng
    )

    new_distance_km, new_duration_min = get_route_info(
        driver.latitude, driver.longitude,
        trip.dropoff_lat, trip.dropoff_lng
    )

    if new_duration_min is None:
        avg_speed_kmh = 25
        new_duration_min = round((current_distance / avg_speed_kmh) * 60, 1)

    original_eta = trip.duration_min or 0
    delay_min = round(new_duration_min - original_eta, 1)

    if delay_min > 5:
        status_label = f"⚠️ Running {delay_min} min late"
        on_time = False
    elif delay_min < -5:
        status_label = f"🚀 Arriving {abs(delay_min)} min early"
        on_time = True
    else:
        status_label = "✅ On time"
        on_time = True

    return {
        "status": "ok",
        "trip_id": trip_id,
        "original_eta_min": original_eta,
        "current_eta_min": round(new_duration_min, 1),
        "delay_min": delay_min,
        "on_time": on_time,
        "status_label": status_label,
        "current_distance_to_dropoff_km": round(current_distance, 2)
    }