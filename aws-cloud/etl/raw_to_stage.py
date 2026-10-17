"""
G1: furiosa-raw-to-stage
Procesa datos raw de una sesión y calcula todas las métricas de stage.
Triggered por L2 session-detector al detectar fin de sesión.

Argumentos:
    --session_id   ID de la sesión
    --device_id    ID del dispositivo
    --start_ts     Unix timestamp inicio
    --end_ts       Unix timestamp fin
    --bucket       S3 bucket

Salida:
    s3://furiosa-data/stage/sessions/year=.../month=.../day=.../
    DynamoDB: Furiosa_Sessions (actualiza con métricas)
    Invoca: L3 maintenance-predict
"""

import os
import sys
import csv
import json
import math
import time
import boto3
from datetime import datetime, timezone
from awsglue.utils import getResolvedOptions

# ─── Args ─────────────────────────────────────────────────────
args = getResolvedOptions(sys.argv, [
    "session_id", "device_id", "start_ts", "end_ts", "bucket",
    "l3_function"
])

SESSION_ID = args["session_id"]
DEVICE_ID  = args["device_id"]
START_TS   = int(args["start_ts"])
END_TS     = int(args["end_ts"])
BUCKET     = args["bucket"]
L3_FUNCTION_NAME = args.get("l3_function") or os.environ.get(
    "L3_FUNCTION_NAME", "L3_maintenance_predict"
)
REGION     = "us-east-1"

print(f"🔧 G1 raw-to-stage iniciado")
print(f"   Sesión:  {SESSION_ID}")
print(f"   Device:  {DEVICE_ID}")
print(f"   Periodo: {START_TS} → {END_TS}")

# ─── Clientes AWS ─────────────────────────────────────────────
dynamodb      = boto3.resource("dynamodb", region_name=REGION)
s3_client     = boto3.client("s3",         region_name=REGION)
lambda_client = boto3.client("lambda",     region_name=REGION)

TABLE_RAW      = dynamodb.Table("Furiosa_Telemetry_Raw")
TABLE_SESSIONS = dynamodb.Table("Furiosa_Sessions")

# ─── 1. Leer datos raw de la sesión ──────────────────────────
print("📥 Leyendo datos raw de DynamoDB...")

response = TABLE_RAW.query(
    KeyConditionExpression=(
        "device_id = :d AND #ts BETWEEN :s AND :e"
    ),
    ExpressionAttributeNames={"#ts": "timestamp"},
    ExpressionAttributeValues={
        ":d": DEVICE_ID,
        ":s": str(START_TS),
        ":e": str(END_TS),
    }
)

records = response.get("Items", [])
while "LastEvaluatedKey" in response:
    response = TABLE_RAW.query(
        KeyConditionExpression="device_id = :d AND #ts BETWEEN :s AND :e",
        ExpressionAttributeNames={"#ts": "timestamp"},
        ExpressionAttributeValues={
            ":d": DEVICE_ID,
            ":s": str(START_TS),
            ":e": str(END_TS),
        },
        ExclusiveStartKey=response["LastEvaluatedKey"]
    )
    records.extend(response.get("Items", []))

print(f"✅ {len(records)} registros raw leídos")

if len(records) < 2:
    print("⚠️  Menos de 2 registros, sesión inválida")
    sys.exit(0)

# Ordenar por timestamp
records.sort(key=lambda x: float(x.get("timestamp", 0)))


def build_session_paths(session_id, device_id, start_ts):
    """Genera rutas S3 consistentes con raw/sessions y stage/sessions."""
    start_dt = datetime.utcfromtimestamp(start_ts)
    raw_key = (
        f"raw/sessions/year={start_dt.year}/"
        f"month={start_dt.month}/"
        f"day={start_dt.day}/"
        f"{session_id}_raw.csv"
    )
    stage_key = (
        f"stage/sessions/year={start_dt.year}/"
        f"month={start_dt.month}/"
        f"day={start_dt.day}/"
        f"{session_id}.json"
    )
    return raw_key, stage_key


def write_session_raw_csv(bucket, raw_key, records):
    """Guarda la sesión raw en S3 como CSV con una fila por telemetry event."""
    fieldnames = []
    for record in records:
        for key in record.keys():
            if key not in fieldnames:
                fieldnames.append(key)

    output = []
    for record in records:
        row = {}
        for field in fieldnames:
            row[field] = record.get(field, "")
        output.append(row)

    csv_buffer = []
    writer = csv.DictWriter(csv_buffer if False else __import__('io').StringIO(), fieldnames=fieldnames)
    writer.writeheader()
    for row in output:
        writer.writerow(row)
    body = writer.stream.getvalue() if hasattr(writer, 'stream') else csv_buffer

    # Rebuild cleanly without relying on writer internals.
    import io
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=fieldnames)
    writer.writeheader()
    for row in output:
        writer.writerow(row)

    s3_client.put_object(
        Bucket=bucket,
        Key=raw_key,
        Body=buffer.getvalue().encode("utf-8"),
        ContentType="text/csv",
    )
    print(f"✅ Raw guardado en S3: s3://{bucket}/{raw_key}")


# ─── 2. Funciones auxiliares ──────────────────────────────────
def safe_float(val, default=0.0):
    try:
        return float(val) if val is not None else default
    except (ValueError, TypeError):
        return default

def safe_int(val, default=0):
    try:
        return int(float(val)) if val is not None else default
    except (ValueError, TypeError):
        return default

def haversine_km(lat1, lon1, lat2, lon2):
    R = 6371
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (math.sin(dlat/2)**2 +
         math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) *
         math.sin(dlon/2)**2)
    return R * 2 * math.asin(math.sqrt(max(0, a)))

def percentile(values, pct):
    if not values:
        return 0
    sorted_v = sorted(values)
    idx = int(len(sorted_v) * pct / 100)
    return sorted_v[min(idx, len(sorted_v) - 1)]


# ─── 3. Calcular métricas ─────────────────────────────────────
print("📊 Calculando métricas de stage...")

# Listas de valores por métrica
speeds       = [safe_float(r.get("gps_speed_kmh")) for r in records]
speeds_sensor= [safe_float(r.get("speed_sensor_kmh")) for r in records]
rpms         = [safe_float(r.get("rpm")) for r in records]
engine_temps = [safe_float(r.get("engine_temp_c")) for r in records]
oil_temps    = [safe_float(r.get("oil_temp_c")) for r in records]
voltages     = [safe_float(r.get("voltage_bike")) for r in records]
currents     = [safe_float(r.get("current_amp")) for r in records]
vibrations   = [safe_float(r.get("vibration_max")) for r in records]
throttles    = [safe_float(r.get("throttle_position_pct")) for r in records]
brake_f_temps= [safe_float(r.get("brake_temp_front_c")) for r in records]
brake_r_temps= [safe_float(r.get("brake_temp_rear_c")) for r in records]
tire_f_temps = [safe_float(r.get("tire_temp_front_c")) for r in records]
tire_r_temps = [safe_float(r.get("tire_temp_rear_c")) for r in records]
tire_f_press = [safe_float(r.get("tire_pressure_front_psi")) for r in records]
tire_r_press = [safe_float(r.get("tire_pressure_rear_psi")) for r in records]
rolls        = [abs(safe_float(r.get("rotation_roll_deg"))) for r in records]
lats         = [safe_float(r.get("gps_lat")) for r in records if r.get("gps_lat")]
lons         = [safe_float(r.get("gps_lon")) for r in records if r.get("gps_lon")]

n = len(records)
# Intervalo promedio entre muestras
intervals_sec = []
for i in range(1, len(records)):
    dt = float(records[i].get("timestamp", 0)) - float(records[i-1].get("timestamp", 0))
    if 0 < dt < 60:
        intervals_sec.append(dt)
avg_interval = sum(intervals_sec) / len(intervals_sec) if intervals_sec else 1.0

# ── Tiempo y distancia ────────────────────────────────────────
duration_sec = END_TS - START_TS
duration_min = duration_sec / 60

# Distancia por GPS haversine
distance_km = 0.0
for i in range(1, len(lats)):
    d = haversine_km(lats[i-1], lons[i-1], lats[i], lons[i])
    if d < 1.0:  # filtrar saltos GPS
        distance_km += d

# Odómetro
odometer_start = safe_float(records[0].get("odometer_km"))
odometer_end   = safe_float(records[-1].get("odometer_km"))

# Tiempo parado vs moviendo
stopped_count = sum(1 for s in speeds if s < 3.0)
time_stopped_min  = (stopped_count / n) * duration_min
time_moving_min   = duration_min - time_stopped_min

# ── Velocidad ─────────────────────────────────────────────────
speeds_moving = [s for s in speeds if s > 3.0]
speed_avg_kmh = sum(speeds_moving) / len(speeds_moving) if speeds_moving else 0
speed_max_kmh = max(speeds) if speeds else 0

# ── RPM ───────────────────────────────────────────────────────
rpms_running  = [r for r in rpms if r > 500]
rpm_avg       = sum(rpms_running) / len(rpms_running) if rpms_running else 0
rpm_max       = max(rpms) if rpms else 0
rpm_idle      = [r for r in rpms if 500 < r < 1500]
rpm_idle_time_min  = (len(rpm_idle) / n) * duration_min
rpm_redzone        = [r for r in rpms if r > 6500]
rpm_redzone_time_min = (len(rpm_redzone) / n) * duration_min
rpm_redzone_pct    = (len(rpm_redzone) / n * 100) if n > 0 else 0

# ── Temperaturas ──────────────────────────────────────────────
engine_temp_avg = sum(engine_temps) / n if n > 0 else 0
engine_temp_max = max(engine_temps) if engine_temps else 0
over90  = [t for t in engine_temps if t > 90]
over95  = [t for t in engine_temps if t > 95]
engine_temp_over90_min = (len(over90) / n) * duration_min
engine_temp_over95_min = (len(over95) / n) * duration_min

oil_temp_avg = sum(oil_temps) / len([o for o in oil_temps if o > 0]) if any(o > 0 for o in oil_temps) else 0
oil_temp_max = max(oil_temps) if oil_temps else 0

brake_temp_front_max = max(brake_f_temps) if brake_f_temps else 0
brake_temp_rear_max  = max(brake_r_temps) if brake_r_temps else 0

# ── Eléctrico ─────────────────────────────────────────────────
voltage_start   = safe_float(records[0].get("voltage_bike"))
voltage_end     = safe_float(records[-1].get("voltage_bike"))
voltage_min     = min(voltages) if voltages else 0
voltage_drop    = max(0, voltage_start - voltage_end)
current_avg     = sum(currents) / n if n > 0 else 0
current_max     = max(currents) if currents else 0
energy_wh       = current_avg * voltage_start * (duration_sec / 3600)

# ── Combustible ───────────────────────────────────────────────
fuel_start = safe_float(records[0].get("fuel_level_pct"))
fuel_end   = safe_float(records[-1].get("fuel_level_pct"))
fuel_consumed = max(0, fuel_start - fuel_end)
fuel_efficiency = distance_km / fuel_consumed if fuel_consumed > 0 else 0

# ── Throttle ──────────────────────────────────────────────────
throttle_avg = sum(throttles) / n if n > 0 else 0
throttle_max = max(throttles) if throttles else 0
throttle_over80 = [t for t in throttles if t > 80]
throttle_over80_min = (len(throttle_over80) / n) * duration_min

# ── Inclinación / Lean Angle ──────────────────────────────────
lean_max       = max(rolls) if rolls else 0
lean_over30    = [r for r in rolls if r > 30]
lean_over40    = [r for r in rolls if r > 40]
lean_over30_min = (len(lean_over30) / n) * duration_min
lean_over40_min = (len(lean_over40) / n) * duration_min

# ── Vibración ─────────────────────────────────────────────────
vib_avg  = sum(vibrations) / n if n > 0 else 0
vib_max  = max(vibrations) if vibrations else 0
vib_high = [v for v in vibrations if v > 0.5]
vib_events_high = len(vib_high)

# ── Frenos ────────────────────────────────────────────────────
# Detectar eventos de frenada brusca (desaceleración > 5 m/s²)
hard_brakes  = 0
hard_accels  = 0
for i in range(1, len(speeds)):
    dt = avg_interval
    if dt > 0:
        delta_v = (speeds[i] - speeds[i-1]) / 3.6  # m/s
        accel   = delta_v / dt
        if accel < -4.0:  hard_brakes += 1
        elif accel > 4.0: hard_accels += 1

# ── Llantas ───────────────────────────────────────────────────
tire_f_temp_max = max(tire_f_temps) if tire_f_temps else 0
tire_r_temp_max = max(tire_r_temps) if tire_r_temps else 0
tire_f_press_avg = sum(tire_f_press) / n if n > 0 else 0
tire_r_press_avg = sum(tire_r_press) / n if n > 0 else 0

# ── Clasificación de ruta ─────────────────────────────────────
urban_count    = sum(1 for s in speeds_moving if s < 50)
highway_count  = sum(1 for s in speeds_moving if s >= 80)
mountain_count = sum(1 for r in rolls if r > 15)
total_moving   = len(speeds_moving) if speeds_moving else 1

urban_pct   = urban_count   / total_moving * 100
highway_pct = highway_count / total_moving * 100

if highway_pct > 50:   route_type = "carretera"
elif urban_pct > 60:   route_type = "urbana"
elif mountain_count > total_moving * 0.2: route_type = "montana"
else:                  route_type = "mixta"

# ── Scores ────────────────────────────────────────────────────
# Driving score (0-100): penaliza por eventos agresivos
driving_score = 100
driving_score -= min(30, hard_brakes * 2)
driving_score -= min(20, hard_accels * 1.5)
driving_score -= min(15, lean_over40_min * 3)
driving_score -= min(10, rpm_redzone_pct * 2)
driving_score -= min(10, throttle_over80_min * 1)
driving_score = max(0, round(driving_score))

# Efficiency score (0-100)
efficiency_score = 100
efficiency_score -= min(20, rpm_redzone_pct * 3)
efficiency_score -= min(20, engine_temp_over90_min * 1.5)
efficiency_score -= min(20, voltage_drop * 20)
efficiency_score -= min(20, fuel_consumed * 0.5)
efficiency_score -= min(20, throttle_over80_min * 2)
efficiency_score = max(0, round(efficiency_score))

# ── Km desde último servicio (desde DynamoDB Maintenance) ─────
maintenance_table = dynamodb.Table("Furiosa_Maintenance")
try:
    maint_resp = maintenance_table.query(
        KeyConditionExpression="device_id = :d",
        ExpressionAttributeValues={":d": DEVICE_ID},
        ScanIndexForward=False,
        Limit=1,
    )
    maint_items = maint_resp.get("Items", [])
    last_maint  = maint_items[0] if maint_items else {}
except Exception:
    last_maint = {}

# Acumular km sobre los últimos registrados
def accum_km(field, delta):
    prev = safe_float(last_maint.get(field, 0))
    return round(prev + delta, 1)

km_since_brake_front = accum_km("km_since_brake_front", distance_km)
km_since_brake_rear  = accum_km("km_since_brake_rear",  distance_km)
km_since_oil         = accum_km("km_since_oil",         distance_km)
km_since_chain       = accum_km("km_since_chain",       distance_km)
km_since_tire_front  = accum_km("km_since_tire_front",  distance_km)
km_since_tire_rear   = accum_km("km_since_tire_rear",   distance_km)


# ─── 4. Armar payload stage ───────────────────────────────────
dt_start = datetime.utcfromtimestamp(START_TS)

stage_payload = {
    # Identificadores
    "session_id":     SESSION_ID,
    "device_id":      DEVICE_ID,
    "timestamp":      str(END_TS),
    "date":           dt_start.strftime("%Y-%m-%d"),
    "year":           str(dt_start.year),
    "month":          str(dt_start.month),
    "day":            str(dt_start.day),
    "session_start_ts": str(START_TS),
    "session_end_ts":   str(END_TS),

    # Tiempo y distancia
    "duration_min":       str(round(duration_min, 2)),
    "distance_km":        str(round(distance_km, 2)),
    "odometer_start_km":  str(round(odometer_start, 1)),
    "odometer_end_km":    str(round(odometer_end, 1)),
    "time_stopped_min":   str(round(time_stopped_min, 2)),
    "time_moving_min":    str(round(time_moving_min, 2)),

    # Velocidad
    "speed_avg_kmh": str(round(speed_avg_kmh, 2)),
    "speed_max_kmh": str(round(speed_max_kmh, 2)),

    # RPM
    "rpm_avg":              str(round(rpm_avg, 0)),
    "rpm_max":              str(round(rpm_max, 0)),
    "rpm_idle_time_min":    str(round(rpm_idle_time_min, 2)),
    "rpm_redzone_time_min": str(round(rpm_redzone_time_min, 2)),
    "rpm_redzone_pct":      str(round(rpm_redzone_pct, 3)),

    # Temperatura motor
    "engine_temp_avg_c":      str(round(engine_temp_avg, 2)),
    "engine_temp_max_c":      str(round(engine_temp_max, 2)),
    "engine_temp_over90_min": str(round(engine_temp_over90_min, 2)),
    "engine_temp_over95_min": str(round(engine_temp_over95_min, 2)),

    # Aceite
    "oil_temp_avg_c": str(round(oil_temp_avg, 2)),
    "oil_temp_max_c": str(round(oil_temp_max, 2)),

    # Eléctrico
    "voltage_start":      str(round(voltage_start, 3)),
    "voltage_end":        str(round(voltage_end, 3)),
    "voltage_min":        str(round(voltage_min, 3)),
    "voltage_drop":       str(round(voltage_drop, 3)),
    "current_avg_amp":    str(round(current_avg, 2)),
    "current_max_amp":    str(round(current_max, 2)),
    "energy_consumed_wh": str(round(energy_wh, 2)),

    # Combustible
    "fuel_start_pct":         str(round(fuel_start, 1)),
    "fuel_end_pct":           str(round(fuel_end, 1)),
    "fuel_consumed_pct":      str(round(fuel_consumed, 2)),
    "fuel_efficiency_km_pct": str(round(fuel_efficiency, 2)),

    # Throttle
    "throttle_avg_pct":       str(round(throttle_avg, 1)),
    "throttle_max_pct":       str(round(throttle_max, 1)),
    "throttle_over80_time_min": str(round(throttle_over80_min, 2)),

    # Lean angle
    "lean_angle_max_deg":   str(round(lean_max, 2)),
    "lean_over30_time_min": str(round(lean_over30_min, 2)),
    "lean_over40_time_min": str(round(lean_over40_min, 2)),

    # Frenos
    "brake_temp_front_max_c": str(round(brake_temp_front_max, 2)),
    "brake_temp_rear_max_c":  str(round(brake_temp_rear_max, 2)),
    "hard_brake_events":      str(hard_brakes),
    "hard_accel_events":      str(hard_accels),

    # Llantas
    "tire_temp_front_max_c":     str(round(tire_f_temp_max, 2)),
    "tire_temp_rear_max_c":      str(round(tire_r_temp_max, 2)),
    "tire_pressure_front_avg_psi": str(round(tire_f_press_avg, 1)),
    "tire_pressure_rear_avg_psi":  str(round(tire_r_press_avg, 1)),

    # Vibración
    "vibration_avg":        str(round(vib_avg, 4)),
    "vibration_max":        str(round(vib_max, 4)),
    "vibration_events_high": str(vib_events_high),

    # Km desde último servicio
    "km_since_brake_front": str(km_since_brake_front),
    "km_since_brake_rear":  str(km_since_brake_rear),
    "km_since_oil":         str(km_since_oil),
    "km_since_chain":       str(km_since_chain),
    "km_since_tire_front":  str(km_since_tire_front),
    "km_since_tire_rear":   str(km_since_tire_rear),

    # Ruta y scores
    "route_type":      route_type,
    "urban_pct":       str(round(urban_pct, 1)),
    "highway_pct":     str(round(highway_pct, 1)),
    "driving_score":   str(driving_score),
    "efficiency_score": str(efficiency_score),
    "raw_records_count": str(n),
}

print(f"✅ Métricas calculadas — distancia: {round(distance_km, 2)} km — duración: {round(duration_min, 1)} min")


# ─── 5. Guardar raw y stage en S3 ─────────────────────────────
raw_key, s3_key = build_session_paths(SESSION_ID, DEVICE_ID, START_TS)

write_session_raw_csv(BUCKET, raw_key, records)

s3_client.put_object(
    Bucket=BUCKET,
    Key=s3_key,
    Body=json.dumps(stage_payload, indent=2),
    ContentType="application/json",
)
print(f"✅ Stage guardado en S3: s3://{BUCKET}/{s3_key}")


# ─── 6. Actualizar DynamoDB Sessions ─────────────────────────
TABLE_SESSIONS.update_item(
    Key={"session_id": SESSION_ID, "timestamp": str(END_TS)},
    UpdateExpression=(
        "SET distance_km = :d, duration_min = :dur, "
        "speed_avg_kmh = :sa, speed_max_kmh = :sm, "
        "rpm_avg = :ra, engine_temp_max_c = :et, "
        "driving_score = :ds, efficiency_score = :es, "
        "route_type = :rt, stage_processed = :p, "
        "stage_s3_key = :sk"
    ),
    ExpressionAttributeValues={
        ":d":  str(round(distance_km, 2)),
        ":dur": str(round(duration_min, 2)),
        ":sa": str(round(speed_avg_kmh, 2)),
        ":sm": str(round(speed_max_kmh, 2)),
        ":ra": str(round(rpm_avg, 0)),
        ":et": str(round(engine_temp_max, 2)),
        ":ds": str(driving_score),
        ":es": str(efficiency_score),
        ":rt": route_type,
        ":p":  "true",
        ":sk": s3_key,
    }
)
print("✅ DynamoDB Sessions actualizado")


# ─── 7. Invocar L3 maintenance-predict ───────────────────────
print("🤖 Invocando L3 maintenance-predict...")
try:
    lambda_client.invoke(
        FunctionName=L3_FUNCTION_NAME,
        InvocationType="Event",
        Payload=json.dumps({
            "session_id":   SESSION_ID,
            "device_id":    DEVICE_ID,
            "timestamp":    str(END_TS),
            "session_data": {k: float(v) if str(v).replace(".", "").replace("-", "").isdigit()
                            else v for k, v in stage_payload.items()
                            if k not in ["session_id", "device_id", "date",
                                        "route_type", "timestamp"]},
        }).encode(),
    )
    print("✅ L3 invocado")
except Exception as e:
    print(f"⚠️  Error invocando L3: {e}")


print(f"\n🏁 G1 completado para sesión {SESSION_ID}")