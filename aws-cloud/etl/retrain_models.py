"""
G3: furiosa-retrain-models
Reentrenar los modelos XGBoost de SageMaker con datos reales acumulados.
Triggered por G2 cuando hay suficientes sesiones reales.

Argumentos:
    --training_prefix  Prefijo S3 del dataset (ej: ml/training/20260730_120000/)
    --bucket           S3 bucket
"""

import sys
import json
import boto3
import time
from datetime import datetime
from awsglue.utils import getResolvedOptions

args = getResolvedOptions(sys.argv, ["JOB_NAME", "training_prefix", "bucket"])

TRAINING_PREFIX = args["training_prefix"]
BUCKET          = args["bucket"]
REGION          = "us-east-1"
ACCOUNT_ID      = "329068432517"
ROLE_ARN        = f"arn:aws:iam::{ACCOUNT_ID}:role/FuriosaMLRole"

print(f"🔧 G3 retrain-models iniciado")
print(f"   Dataset: s3://{BUCKET}/{TRAINING_PREFIX}")

s3_client  = boto3.client("s3",        region_name=REGION)
sm_client  = boto3.client("sagemaker", region_name=REGION)
dynamodb   = boto3.resource("dynamodb", region_name=REGION)

TABLE_MODEL_REGISTRY = dynamodb.Table("Furiosa_ModelRegistry")

# Imagen XGBoost de SageMaker
XGB_IMAGE = f"683313688378.dkr.ecr.{REGION}.amazonaws.com/sagemaker-xgboost:1.7-1"

# ─── Configuración de modelos ─────────────────────────────────
MODELS = [
    {
        "name":      "oil",
        "csv":       f"{TRAINING_PREFIX}remaining_km_oil.csv",
        "objective": "reg:squarederror",
        "hyperparams": {
            "max_depth": "6", "eta": "0.1", "num_round": "300",
            "subsample": "0.8", "colsample_bytree": "0.8",
            "min_child_weight": "3", "gamma": "0.1",
            "objective": "reg:squarederror", "eval_metric": "rmse",
        }
    },
    {
        "name":      "brake_front",
        "csv":       f"{TRAINING_PREFIX}remaining_km_brake_front.csv",
        "objective": "reg:squarederror",
        "hyperparams": {
            "max_depth": "5", "eta": "0.1", "num_round": "250",
            "subsample": "0.8", "colsample_bytree": "0.7",
            "objective": "reg:squarederror", "eval_metric": "rmse",
        }
    },
    {
        "name":      "brake_rear",
        "csv":       f"{TRAINING_PREFIX}remaining_km_brake_rear.csv",
        "objective": "reg:squarederror",
        "hyperparams": {
            "max_depth": "5", "eta": "0.1", "num_round": "250",
            "subsample": "0.8", "colsample_bytree": "0.7",
            "objective": "reg:squarederror", "eval_metric": "rmse",
        }
    },
    {
        "name":      "chain",
        "csv":       f"{TRAINING_PREFIX}remaining_km_chain.csv",
        "objective": "reg:squarederror",
        "hyperparams": {
            "max_depth": "4", "eta": "0.1", "num_round": "200",
            "subsample": "0.8", "colsample_bytree": "0.8",
            "objective": "reg:squarederror", "eval_metric": "rmse",
        }
    },
    {
        "name":      "tire_front",
        "csv":       f"{TRAINING_PREFIX}remaining_km_tire_front.csv",
        "objective": "reg:squarederror",
        "hyperparams": {
            "max_depth": "5", "eta": "0.1", "num_round": "250",
            "subsample": "0.8", "colsample_bytree": "0.8",
            "objective": "reg:squarederror", "eval_metric": "rmse",
        }
    },
    {
        "name":      "tire_rear",
        "csv":       f"{TRAINING_PREFIX}remaining_km_tire_rear.csv",
        "objective": "reg:squarederror",
        "hyperparams": {
            "max_depth": "5", "eta": "0.1", "num_round": "250",
            "subsample": "0.8", "colsample_bytree": "0.8",
            "objective": "reg:squarederror", "eval_metric": "rmse",
        }
    },
    {
        "name":      "urgency",
        "csv":       f"{TRAINING_PREFIX}urgency.csv",
        "objective": "multi:softmax",
        "hyperparams": {
            "max_depth": "5", "eta": "0.1", "num_round": "200",
            "subsample": "0.8", "colsample_bytree": "0.7",
            "num_class": "4",
            "objective": "multi:softmax", "eval_metric": "merror",
        }
    },
]


def file_exists_in_s3(key):
    try:
        s3_client.head_object(Bucket=BUCKET, Key=key)
        return True
    except Exception:
        return False


def start_training_job(model):
    """Lanza un training job de SageMaker."""
    timestamp  = int(time.time())
    job_name   = f"furiosa-{model['name']}-{timestamp}"
    output_path= f"s3://{BUCKET}/ml/models/{model['name']}/"

    print(f"  🚀 Lanzando: {job_name}")

    sm_client.create_training_job(
        TrainingJobName=job_name,
        AlgorithmSpecification={
            "TrainingImage":     XGB_IMAGE,
            "TrainingInputMode": "File",
        },
        RoleArn=ROLE_ARN,
        InputDataConfig=[{
            "ChannelName":     "train",
            "DataSource": {
                "S3DataSource": {
                    "S3DataType":             "S3Prefix",
                    "S3Uri":                  f"s3://{BUCKET}/{model['csv']}",
                    "S3DataDistributionType": "FullyReplicated",
                }
            },
            "ContentType": "text/csv",
        }],
        OutputDataConfig={"S3OutputPath": output_path},
        ResourceConfig={
            "InstanceType":  "ml.m5.large",
            "InstanceCount": 1,
            "VolumeSizeInGB": 10,
        },
        HyperParameters=model["hyperparams"],
        StoppingCondition={"MaxRuntimeInSeconds": 3600},
        Tags=[
            {"Key": "project",   "Value": "furiosa"},
            {"Key": "component", "Value": model["name"]},
            {"Key": "retrain",   "Value": "true"},
        ],
    )

    return job_name


def wait_for_job(job_name, timeout_min=30):
    """Espera a que termine el training job."""
    deadline = time.time() + timeout_min * 60
    while time.time() < deadline:
        response = sm_client.describe_training_job(TrainingJobName=job_name)
        status   = response["TrainingJobStatus"]

        if status == "Completed":
            model_data = response["ModelArtifacts"]["S3ModelArtifacts"]
            print(f"  ✅ {job_name} → Completed")
            return "Completed", model_data
        elif status in ["Failed", "Stopped"]:
            reason = response.get("FailureReason", "Unknown")
            print(f"  ❌ {job_name} → {status}: {reason}")
            return status, None

        print(f"  ⏳ {job_name}: {status}...")
        time.sleep(30)

    return "Timeout", None


def update_endpoint(component, model_data):
    """Actualiza el endpoint de SageMaker con el nuevo modelo."""
    endpoint_name  = f"furiosa-maintenance-{component}"
    model_name     = f"furiosa-{component}-{int(time.time())}"
    config_name    = f"{model_name}-config"

    print(f"  🔄 Actualizando endpoint: {endpoint_name}")

    # Crear nuevo modelo
    sm_client.create_model(
        ModelName=model_name,
        PrimaryContainer={
            "Image":          XGB_IMAGE,
            "ModelDataUrl":   model_data,
        },
        ExecutionRoleArn=ROLE_ARN,
    )

    # Crear nueva configuración de endpoint
    sm_client.create_endpoint_config(
        EndpointConfigName=config_name,
        ProductionVariants=[{
            "VariantName":         "AllTraffic",
            "ModelName":           model_name,
            "InitialInstanceCount": 1,
            "InstanceType":        "ml.t2.medium",
            "InitialVariantWeight": 1,
        }],
    )

    # Actualizar endpoint (zero-downtime)
    try:
        sm_client.update_endpoint(
            EndpointName=endpoint_name,
            EndpointConfigName=config_name,
        )
        print(f"  ✅ Endpoint {endpoint_name} actualizando...")
    except sm_client.exceptions.ClientError:
        # Endpoint no existe, crear
        sm_client.create_endpoint(
            EndpointName=endpoint_name,
            EndpointConfigName=config_name,
        )
        print(f"  ✅ Endpoint {endpoint_name} creando...")

    return model_name


def save_to_registry(component, job_name, model_data, model_name, status):
    """Guarda el modelo en el registry de DynamoDB."""
    try:
        TABLE_MODEL_REGISTRY.put_item(Item={
            "component":    component,
            "timestamp":    str(int(time.time())),
            "job_name":     job_name,
            "model_data":   model_data or "",
            "model_name":   model_name or "",
            "status":       status,
            "trained_at":   datetime.utcnow().isoformat(),
            "training_data": f"s3://{BUCKET}/{TRAINING_PREFIX}",
        })
    except Exception as e:
        print(f"  ⚠️  Error guardando registry: {e}")


# ─── Main: lanzar todos los training jobs ────────────────────
print("\n📋 Verificando datasets disponibles...")
available_models = []
for model in MODELS:
    if file_exists_in_s3(model["csv"]):
        available_models.append(model)
        print(f"  ✅ {model['name']}: {model['csv']}")
    else:
        print(f"  ⚠️  {model['name']}: no encontrado, omitiendo")

if not available_models:
    print("❌ No hay datasets disponibles")
    sys.exit(1)

print(f"\n🚀 Lanzando {len(available_models)} training jobs...")

job_names = {}
for model in available_models:
    job_name = start_training_job(model)
    job_names[model["name"]] = job_name
    time.sleep(2)  # pequeño delay entre jobs

print(f"\n⏳ Esperando que terminen los jobs...")
results = {}
for component, job_name in job_names.items():
    status, model_data = wait_for_job(job_name)
    results[component] = {"status": status, "model_data": model_data, "job_name": job_name}

print(f"\n🔄 Actualizando endpoints con modelos nuevos...")
for component, result in results.items():
    if result["status"] == "Completed" and result["model_data"]:
        model_name = update_endpoint(component, result["model_data"])
        save_to_registry(component, result["job_name"],
                        result["model_data"], model_name, "deployed")
    else:
        save_to_registry(component, result["job_name"],
                        None, None, result["status"])

# ─── Resumen ──────────────────────────────────────────────────
success = sum(1 for r in results.values() if r["status"] == "Completed")
failed  = len(results) - success

print(f"\n{'═'*50}")
print(f"  G3 COMPLETADO")
print(f"  ✅ Exitosos:  {success}/{len(results)}")
print(f"  ❌ Fallidos:  {failed}/{len(results)}")
print(f"{'═'*50}")

for component, result in results.items():
    icon = "✅" if result["status"] == "Completed" else "❌"
    print(f"  {icon} {component}: {result['status']}")

if failed > 0:
    sys.exit(1)