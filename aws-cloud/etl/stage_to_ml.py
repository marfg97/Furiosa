"""
G2: furiosa-stage-to-ml-features
Lee todas las sesiones de stage y construye el dataset
de features para reentrenar los modelos de SageMaker.

Corre: diario (schedule) o manual
Salida: s3://furiosa-data/ml/training/*.csv
"""

import sys
import json
import boto3
import csv
import io
from datetime import datetime, timedelta
from awsglue.utils import getResolvedOptions

args   = getResolvedOptions(sys.argv, ["JOB_NAME"])
BUCKET = "furiosa-data"
REGION = "us-east-1"

print("🔧 G2 stage-to-ml-features iniciado")

s3_client     = boto3.client("s3",         region_name=REGION)
dynamodb      = boto3.resource("dynamodb", region_name=REGION)
lambda_client = boto3.client("lambda",     region_name=REGION)

TABLE_SESSIONS    = dynamodb.Table("Furiosa_Sessions")
TABLE_MAINTENANCE = dynamodb.Table("Furiosa_Maintenance")
TABLE_PREDICTIONS = dynamodb.Table("Furiosa_Predictions")

# Features en orden exacto para XGBoost
FEATURE_COLS = [
    "distance_km", "duration_min", "speed_avg_kmh", "speed_max_kmh",
    "rpm_avg", "rpm_max", "rpm_redzone_pct", "rpm_redzone_time_min",
    "engine_temp_avg_c", "engine_temp_max_c", "engine_temp_over90_min", "engine_temp_over95_min",
    "oil_temp_avg_c", "oil_temp_max_c",
    "brake_temp_front_max_c", "brake_temp_rear_max_c",
    "hard_brake_events", "hard_accel_events",
    "lean_over30_time_min", "lean_over40_time_min",
    "tire_temp_front_max_c", "tire_temp_rear_max_c",
    "tire_pressure_front_avg_psi", "tire_pressure_rear_avg_psi",
    "vibration_avg", "vibration_max",
    "voltage_drop", "current_avg_amp", "energy_consumed_wh",
    "fuel_consumed_pct", "throttle_avg_pct", "throttle_over80_time_min",
    "km_since_brake_front", "km_since_brake_rear", "km_since_oil",
    "km_since_chain", "km_since_tire_front", "km_since_tire_rear",
    "route_type_enc",
]

ROUTE_MAP   = {"urbana": 0, "carretera": 1, "montana": 2, "mixta": 3}
URGENCY_MAP = {"ok": 0, "watch": 1, "soon": 2, "critical": 3}


def safe_float(val, default=0.0):
    try:
        return float(val) if val is not None else default
    except (ValueError, TypeError):
        return default


# ─── 1. Leer sesiones de stage desde S3 ──────────────────────
print("📥 Leyendo sesiones de stage desde S3...")

paginator = s3_client.get_paginator("list_objects_v2")
pages     = paginator.paginate(Bucket=BUCKET, Prefix="stage/sessions/")

session_records = []
for page in pages:
    for obj in page.get("Contents", []):
        key = obj["Key"]
        if not key.endswith(".json"):
            continue
        try:
            response = s3_client.get_object(Bucket=BUCKET, Key=key)
            session  = json.loads(response["Body"].read().decode("utf-8"))
            session_records.append(session)
        except Exception as e:
            print(f"  ⚠️  Error leyendo {key}: {e}")

print(f"✅ {len(session_records)} sesiones leídas")

if len(session_records) < 10:
    print("⚠️  Menos de 10 sesiones, dataset insuficiente para reentrenar")
    sys.exit(0)


# ─── 2. Enriquecer con predicciones históricas (targets) ─────
print("📊 Enriqueciendo con targets de mantenimiento...")

# Obtener predicciones históricas para usar como targets reales
predictions_map = {}
try:
    response = TABLE_PREDICTIONS.scan()
    for item in response.get("Items", []):
        sid = item.get("session_id")
        if sid:
            predictions_map[sid] = item
    while "LastEvaluatedKey" in response:
        response = TABLE_PREDICTIONS.scan(
            ExclusiveStartKey=response["LastEvaluatedKey"]
        )
        for item in response.get("Items", []):
            sid = item.get("session_id")
            if sid:
                predictions_map[sid] = item
except Exception as e:
    print(f"⚠️  Error leyendo predicciones: {e}")


# ─── 3. Construir datasets por target ────────────────────────
print("🔨 Construyendo datasets por target...")

targets = {
    "remaining_km_oil":         [],
    "remaining_km_brake_front": [],
    "remaining_km_brake_rear":  [],
    "remaining_km_chain":       [],
    "remaining_km_tire_front":  [],
    "remaining_km_tire_rear":   [],
    "urgency":                  [],
}

skipped = 0
for session in session_records:
    session_id = session.get("session_id")

    # Vector de features
    route_enc = ROUTE_MAP.get(session.get("route_type", "mixta"), 3)
    features  = []
    valid     = True

    for col in FEATURE_COLS:
        if col == "route_type_enc":
            features.append(route_enc)
        else:
            val = safe_float(session.get(col))
            features.append(val)

    if not valid:
        skipped += 1
        continue

    # Obtener targets de predicciones históricas
    pred = predictions_map.get(session_id, {})

    for target_col in targets:
        if target_col == "urgency":
            urgency_str = pred.get("urgency", "ok")
            urgency_enc = URGENCY_MAP.get(urgency_str, 0)
            targets[target_col].append([urgency_enc] + features)
        else:
            target_val = safe_float(pred.get(target_col))
            if target_val >= 0:
                targets[target_col].append([target_val] + features)

print(f"✅ {len(session_records) - skipped} sesiones procesadas, {skipped} omitidas")


# ─── 4. Subir CSVs a S3 ml/training ──────────────────────────
print("📤 Subiendo datasets a S3...")

timestamp_str = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
uploaded_keys = {}

for target_name, rows in targets.items():
    if len(rows) < 5:
        print(f"  ⚠️  {target_name}: solo {len(rows)} filas, omitiendo")
        continue

    # Escribir CSV en memoria
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    for row in rows:
        writer.writerow(row)

    csv_bytes = buffer.getvalue().encode("utf-8")
    s3_key    = f"ml/training/{timestamp_str}/{target_name}.csv"

    s3_client.put_object(
        Bucket=BUCKET,
        Key=s3_key,
        Body=csv_bytes,
        ContentType="text/csv",
    )

    uploaded_keys[target_name] = s3_key
    print(f"  ✅ {target_name}: {len(rows)} filas → s3://{BUCKET}/{s3_key}")


# ─── 5. Guardar metadata del dataset ─────────────────────────
metadata = {
    "generated_at":    datetime.utcnow().isoformat(),
    "total_sessions":  len(session_records),
    "processed":       len(session_records) - skipped,
    "skipped":         skipped,
    "s3_keys":         uploaded_keys,
    "feature_cols":    FEATURE_COLS,
    "targets":         list(targets.keys()),
    "ready_to_retrain": len(uploaded_keys) == len(targets),
}

s3_client.put_object(
    Bucket=BUCKET,
    Key=f"ml/training/{timestamp_str}/metadata.json",
    Body=json.dumps(metadata, indent=2),
    ContentType="application/json",
)

# También guardar puntero al último dataset
s3_client.put_object(
    Bucket=BUCKET,
    Key="ml/training/latest.json",
    Body=json.dumps({**metadata, "prefix": f"ml/training/{timestamp_str}/"}),
    ContentType="application/json",
)

print(f"\n✅ Dataset listo en s3://{BUCKET}/ml/training/{timestamp_str}/")


# ─── 6. Disparar G3 reentrenamiento si hay suficientes datos ─
MIN_ROWS_TO_RETRAIN = 100

if len(session_records) >= MIN_ROWS_TO_RETRAIN:
    print(f"\n🚀 {len(session_records)} sesiones ≥ {MIN_ROWS_TO_RETRAIN} — disparando G3 reentrenamiento...")
    try:
        glue_client = boto3.client("glue", region_name=REGION)
        response = glue_client.start_job_run(
            JobName="furiosa-retrain-models",
            Arguments={
                "--training_prefix": f"ml/training/{timestamp_str}/",
                "--bucket":          BUCKET,
            }
        )
        print(f"✅ G3 iniciado: {response['JobRunId']}")
    except Exception as e:
        print(f"⚠️  Error iniciando G3: {e}")
else:
    print(f"\n⏳ Solo {len(session_records)} sesiones — mínimo {MIN_ROWS_TO_RETRAIN} para reentrenar")

print("\n🏁 G2 completado")