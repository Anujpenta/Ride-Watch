import numpy as np
import pandas as pd
from sklearn.ensemble import GradientBoostingRegressor
from sklearn.preprocessing import LabelEncoder
from datetime import datetime

# Hyderabad zones with center coordinates
ZONES = {
    "Hitec City":     {"lat": 17.4435, "lng": 78.3772},
    "Banjara Hills":  {"lat": 17.4100, "lng": 78.4300},
    "Charminar":      {"lat": 17.3616, "lng": 78.4747},
    "Secunderabad":   {"lat": 17.4399, "lng": 78.4983},
    "Miyapur":        {"lat": 17.4950, "lng": 78.3560},
    "Uppal":          {"lat": 17.4050, "lng": 78.5590},
    "Dilsukhnagar":   {"lat": 17.3688, "lng": 78.5247},
    "Ameerpet":       {"lat": 17.4374, "lng": 78.4487},
}

# Global in-memory model cache
_model_cache = None
_encoder_cache = None


def generate_training_data():
    data = []
    for day in range(7):
        for hour in range(24):
            for zone in ZONES.keys():
                demand = 10

                if 8 <= hour <= 10:
                    if zone in ["Hitec City", "Ameerpet", "Secunderabad"]:
                        demand += 80
                    else:
                        demand += 30

                elif 17 <= hour <= 20:
                    if zone in ["Hitec City", "Banjara Hills", "Ameerpet"]:
                        demand += 90
                    elif zone in ["Charminar", "Dilsukhnagar"]:
                        demand += 60
                    else:
                        demand += 40

                elif 22 <= hour or hour <= 2:
                    if zone in ["Banjara Hills", "Hitec City"]:
                        demand += 50
                    else:
                        demand += 10

                elif 12 <= hour <= 14:
                    demand += 25

                if day >= 5:
                    if zone in ["Banjara Hills", "Charminar", "Hitec City"]:
                        demand += 40

                demand += np.random.randint(-5, 10)
                demand = max(5, demand)

                data.append({
                    "day_of_week": day,
                    "hour": hour,
                    "zone": zone,
                    "demand": demand
                })

    return pd.DataFrame(data)


def train_demand_model():
    global _model_cache, _encoder_cache
    print("Training demand forecasting model...")
    df = generate_training_data()

    le = LabelEncoder()
    df["zone_encoded"] = le.fit_transform(df["zone"])

    X = df[["day_of_week", "hour", "zone_encoded"]]
    y = df["demand"]

    model = GradientBoostingRegressor(
        n_estimators=200,
        learning_rate=0.1,
        max_depth=4,
        random_state=42
    )
    model.fit(X, y)

    _model_cache = model
    _encoder_cache = le
    print("Demand model ready!")
    return model, le


def predict_demand(hour: int, day_of_week: int):
    global _model_cache, _encoder_cache

    if _model_cache is None:
        train_demand_model()

    model = _model_cache
    le = _encoder_cache

    predictions = []
    for zone, coords in ZONES.items():
        zone_encoded = le.transform([zone])[0]
        input_df = pd.DataFrame(
            [[day_of_week, hour, zone_encoded]],
            columns=["day_of_week", "hour", "zone_encoded"]
        )
        demand = model.predict(input_df)[0]
        predictions.append({
            "zone": zone,
            "lat": coords["lat"],
            "lng": coords["lng"],
            "predicted_demand": round(max(0, demand)),
            "level": "HIGH" if demand > 70 else "MEDIUM" if demand > 30 else "LOW"
        })

    predictions.sort(key=lambda x: x["predicted_demand"], reverse=True)
    return predictions


def get_highest_demand_zone(hour: int, day_of_week: int):
    """Returns the single highest demand zone — used for driver positioning."""
    predictions = predict_demand(hour, day_of_week)
    return predictions[0] if predictions else None