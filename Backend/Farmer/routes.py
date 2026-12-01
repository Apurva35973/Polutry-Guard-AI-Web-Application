import sys
from pathlib import Path
from datetime import datetime, timezone
from flask import Blueprint, request
from services.thingspeak_service import fetch_latest_telemetry
from services.supabase_service import save_telemetry_record, get_latest_telemetry_from_db
from services.sync_service import sync_and_outbox
from services.storage_service import upload_poultry_image, create_signed_image_url, delete_poultry_image

PROJECT_ROOT = str(Path(__file__).resolve().parents[2])
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

def _get_environmental_predictor():
    try:
        from Poultry_Guard_ML.environmental.inference.environmental_predictor import predict_environmental_disease
        return predict_environmental_disease
    except Exception as _ml_err:
        print('[WARN] Could not import predict_environmental_disease:', _ml_err)
        return None

from utlis.response import createResult
from utlis.db_utlis import executeQuery
from flask_jwt_extended import get_jwt, get_jwt_identity, jwt_required
from Farmer.biosecurity import create_alert, json_value, mortality_analytics

farmer_bp = Blueprint("farmer", __name__)


@farmer_bp.route("/profile/complete", methods=["PUT"])
@jwt_required()
def complete_profile():
    if get_jwt().get("role") != "Farmer":
        return createResult("Access Denied : Farmer Only", None)

    data = request.get_json(silent=True) or {}
    required_fields = ("farm_name", "address", "latitude", "longitude")
    for field in required_fields:
        if data.get(field) in (None, ""):
            return createResult(f"{field} is required", None)

    # Support breed & farm_type
    valid_breeds = {"White Leghorn", "Rhode Island Red", "Broiler Ross 308"}
    valid_types = {"Broiler", "Layer", "Breeder"}

    breed = data.get("breed")
    farm_type = data.get("farm_type")

    if breed and breed in valid_breeds:
        if not farm_type or farm_type not in valid_types:
            farm_type = "Layer" if breed == "White Leghorn" else ("Breeder" if breed == "Rhode Island Red" else "Broiler")
    elif farm_type and farm_type in valid_types:
        if not breed:
            breed = "White Leghorn" if farm_type == "Layer" else ("Rhode Island Red" if farm_type == "Breeder" else "Broiler Ross 308")
    else:
        breed = "Broiler Ross 308"
        farm_type = "Broiler"

    try:
        latitude = float(data["latitude"])
        longitude = float(data["longitude"])
    except (TypeError, ValueError):
        return createResult("latitude and longitude must be valid numbers", None)

    if not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
        return createResult("latitude or longitude is outside the valid range", None)

    email = get_jwt_identity()

    # Retrieve existing profile from MySQL or Supabase PostgREST
    existing_profile = None
    try:
        rows = executeQuery(
            """
            SELECT farmer_id, farm_name, farm_type, address, latitude, longitude
            FROM Farmers
            WHERE email=%s
            """,
            (email,),
        )
        if rows:
            existing_profile = rows[0]
    except Exception as e:
        print(f"[INFO] MySQL query failed ({e}), falling back to Supabase PostgREST...")

    if not existing_profile:
        from auth.supabase_auth import _resolve_from_supabase_rest
        u, r = _resolve_from_supabase_rest(None, email)
        if u and r == "Farmer":
            existing_profile = u

    if not existing_profile:
        return createResult("Farmer account not found", None)

    farmer_id = existing_profile.get("farmer_id") or existing_profile.get("id")

    # Update in MySQL if available
    try:
        executeQuery(
            """
            UPDATE Farmers
            SET farm_name=%s, farm_type=%s, breed=%s, address=%s, latitude=%s, longitude=%s
            WHERE email=%s
            """,
            (data["farm_name"].strip(), farm_type, breed, data["address"].strip(), latitude, longitude, email),
        )
        if farmer_id:
            sync_and_outbox("Farmers", farmer_id, "UPDATE")
    except Exception as e:
        print(f"[WARN] Local MySQL profile update skipped: {e}")

    # Always ensure updated in Supabase PostgREST
    try:
        import urllib.parse
        from services.sync_service import execute_supabase_rest
        supabase_update = {
            "farm_name": data["farm_name"].strip(),
            "farm_type": farm_type,
            "address": data["address"].strip(),
            "latitude": latitude,
            "longitude": longitude
        }
        encoded_email = urllib.parse.quote(str(email).strip().lower())
        execute_supabase_rest("PATCH", f"farmers?email=eq.{encoded_email}", supabase_update)
    except Exception as e:
        print(f"[WARN] Supabase REST profile update failed: {e}")

    return createResult(None, {"profile_completed": True})


def current_farmer():
    """Return the authenticated farmer's core profile, or None when missing."""
    email = get_jwt_identity()
    farmer = None
    try:
        rows = executeQuery(
            """SELECT farmer_id, farmer_id as id, full_name, email, phone_number, farm_name, farm_type, address,
               latitude, longitude, total_birds, status FROM Farmers WHERE email=%s""",
            (email,),
        )
        if rows:
            farmer = rows[0]
    except Exception as e:
        print(f"[WARN] MySQL current_farmer error: {e}")

    # Fallback to Supabase PostgREST
    if not farmer:
        try:
            from auth.supabase_auth import _resolve_from_supabase_rest
            user, role = _resolve_from_supabase_rest(None, email)
            if user and role == "Farmer":
                farmer = user
        except Exception as e:
            print(f"[WARN] Supabase current_farmer fallback error: {e}")

    if farmer and isinstance(farmer, dict):
        fid = farmer.get("farmer_id") or farmer.get("id")
        farmer["farmer_id"] = fid
        farmer["id"] = fid
        return farmer

    return None


def farmer_only():
    claims = get_jwt()
    if claims.get("role") != "Farmer":
        return None, (createResult("Access Denied : Farmer Only", None), 403)
    farmer = current_farmer()
    if not farmer:
        return None, (createResult("Farmer account not found", None), 404)
    fid = farmer.get("farmer_id") or farmer.get("id")
    if not fid:
        return None, (createResult("Farmer profile invalid: missing farmer_id", None), 400)
    farmer["farmer_id"] = fid
    farmer["id"] = fid
    return farmer, None


@farmer_bp.route("/dashboard", methods=["GET"])
@jwt_required()
def dashboard():
    farmer, error = farmer_only()
    if error: return error
    fid = farmer.get("farmer_id") or farmer.get("id")

    latest = []
    alerts = []
    vaccines = []
    predictions = []
    reminders = []
    vet_consultations = []

    try:
        latest = executeQuery("""SELECT temperature, humidity, ammonia, timestamp, status FROM environment_readings
            WHERE farm_id=%s ORDER BY timestamp DESC LIMIT 1""", (fid,))
        alerts = executeQuery("""SELECT alert_id, category, severity, title, description, status, created_at
            FROM Farmer_Alerts WHERE farmer_id=%s ORDER BY created_at DESC LIMIT 10""", (fid,))
        vaccines = executeQuery("""SELECT vaccination_id, vaccine_name, target_disease, scheduled_date, status
            FROM Vaccinations WHERE farmer_id=%s AND status <> 'Completed' ORDER BY scheduled_date LIMIT 5""", (fid,))
        predictions = executeQuery("""SELECT predicted_class, confidence, screened_at FROM Disease_Prediction_Details
            WHERE farmer_id=%s ORDER BY screened_at DESC LIMIT 5""", (fid,))
        reminders = executeQuery("""SELECT reminder_id, task_name, activity_category, scheduled_at, status FROM Farmer_Reminders
            WHERE farmer_id=%s AND status='Scheduled' ORDER BY scheduled_at LIMIT 5""", (fid,))
        vet_consultations = executeQuery("""
            SELECT vc.consultation_id, vc.disease_name, vc.recommendation, vc.status,
                   vc.consultation_date,
                   v.vet_id, v.full_name AS vet_name, v.phone_number AS vet_phone_number,
                   v.email AS vet_email, v.specialization AS vet_specialization,
                   v.hospital_clinic AS vet_clinic
            FROM Vet_Consultations vc
            LEFT JOIN Veterinarians v ON v.vet_id = vc.vet_id
            WHERE vc.farmer_id=%s
            ORDER BY vc.consultation_date DESC
            LIMIT 20""", (fid,))
    except Exception as e:
        print(f"[WARN] MySQL queries in dashboard failed: {e}")

    mortality = None
    try:
        mortality = mortality_analytics(fid)
    except Exception as e:
        print(f"[WARN] Mortality analytics skipped: {e}")

    return createResult(None, {
        "farm": farmer,
        "environment": latest[0] if latest else None,
        "mortality": mortality,
        "alerts": alerts or [],
        "vaccinations": vaccines or [],
        "reminders": reminders or [],
        "predictions": predictions or [],
        "vet_consultations": vet_consultations or []
    })


@farmer_bp.route("/consultations", methods=["GET"])
@jwt_required()
def farmer_consultations():
    farmer, error = farmer_only()
    if error: return error
    fid = farmer["farmer_id"]
    consultations = executeQuery("""
        SELECT vc.consultation_id, vc.disease_name, vc.recommendation, vc.status,
               vc.consultation_date,
               v.vet_id, v.full_name AS vet_name, v.phone_number AS vet_phone_number,
               v.email AS vet_email, v.specialization AS vet_specialization,
               v.hospital_clinic AS vet_clinic
        FROM Vet_Consultations vc
        LEFT JOIN Veterinarians v ON v.vet_id = vc.vet_id
        WHERE vc.farmer_id=%s
        ORDER BY vc.consultation_date DESC
        LIMIT 50""", (fid,))
    return createResult(None, consultations)


@farmer_bp.route("/profile", methods=["GET", "PUT"])
@jwt_required()
def profile():
    farmer, error = farmer_only()
    if error: return error
    if request.method == "GET": return createResult(None, farmer)
    data = request.get_json(silent=True) or {}
    allowed = ("full_name", "phone_number", "farm_name", "farm_type", "breed", "address", "latitude", "longitude", "total_birds")
    changes = {key: data[key] for key in allowed if key in data}
    if not changes: return createResult("no editable profile fields supplied", None)
    if "total_birds" in changes:
        try:
            changes["total_birds"] = int(changes["total_birds"])
            if changes["total_birds"] < 0: raise ValueError
        except (ValueError, TypeError): return createResult("total_birds must be a non-negative whole number", None)
    if "breed" in changes and changes["breed"] not in {"White Leghorn", "Rhode Island Red", "Broiler Ross 308"}:
        return createResult("invalid breed", None)
    if "farm_type" in changes and changes["farm_type"] not in {"Broiler", "Layer", "Breeder"}: return createResult("invalid farm_type", None)
    for coordinate, low, high in (("latitude", -90, 90), ("longitude", -180, 180)):
        if coordinate in changes:
            try: changes[coordinate] = float(changes[coordinate])
            except (TypeError, ValueError): return createResult(f"{coordinate} must be numeric", None)
            if not low <= changes[coordinate] <= high: return createResult(f"{coordinate} is outside valid range", None)
    set_clause = ", ".join(f"{key}=%s" for key in changes)
    executeQuery(f"UPDATE Farmers SET {set_clause} WHERE farmer_id=%s", tuple(changes.values()) + (farmer["farmer_id"],))
    sync_and_outbox("Farmers", farmer["farmer_id"], "UPDATE")
    return createResult(None, {"updated": True})


@farmer_bp.route("/devices", methods=["GET"])
@jwt_required()
def devices():
    # Farmer view is deliberately read-only; assignment/replacement stays with Admin.
    farmer, error = farmer_only()
    if error: return error
    rows = executeQuery("""SELECT hk.kit_code, hk.esp32_device_id, hk.pcb_serial_number, hk.firmware_version,
        hk.temperature_sensor_serial, hk.humidity_sensor_serial, hk.ammonia_sensor_serial, hk.microphone_sensor_serial,
        hk.status, hk.last_seen_at, hk.installation_date FROM Device_Assignments da
        JOIN Hardware_Kits hk ON hk.hardware_kit_id=da.hardware_kit_id
        WHERE da.farmer_id=%s AND da.status='Active' ORDER BY da.assigned_at DESC""", (farmer["farmer_id"],))
    return createResult(None, rows)


@farmer_bp.route("/mortality", methods=["POST", "GET"])
@jwt_required()
def mortality():
    farmer, error = farmer_only()
    if error: return error
    fid = farmer["farmer_id"]
    if request.method == "GET":
        return createResult(None, executeQuery("""SELECT * FROM Mortality_Records WHERE farmer_id=%s
            ORDER BY recorded_at DESC LIMIT 200""", (fid,)))
    data = request.get_json(silent=True) or {}
    try: deaths = int(data.get("death_count"))
    except (ValueError, TypeError): return createResult("death_count must be a whole number", None)
    if deaths < 0: return createResult("death_count must be at least 0", None)
    population = int(farmer.get("total_birds") or 0)
    if population and deaths > population and not data.get("allow_exceeds_population"):
        return createResult("death_count cannot exceed current flock population", None)
    symptoms = data.get("observed_symptoms", [])
    if not isinstance(symptoms, list): return createResult("observed_symptoms must be a list", None)
    recorded_at = data.get("recorded_at") or datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    m_res = executeQuery("""INSERT INTO Mortality_Records (farmer_id, flock_id, death_count, observed_symptoms, custom_symptoms, suspected_cause, recorded_at, created_by)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""", (fid, data.get("flock_id"), deaths, json_value(symptoms), data.get("custom_symptoms"), data.get("suspected_cause"), recorded_at, fid))
    if isinstance(m_res, dict) and m_res.get("lastrowid"):
        sync_and_outbox("Mortality_Records", m_res["lastrowid"], "INSERT")
    if deaths > 0: create_alert(fid, "MORTALITY", "HIGH", "Mortality recorded", f"Farmer recorded {deaths} bird deaths. This is an observation, not a diagnosis.", "mortality-record", 60)
    return createResult(None, {"recorded": True})


@farmer_bp.route("/mortality/analytics", methods=["GET"])
@jwt_required()
def mortality_summary():
    farmer, error = farmer_only()
    return error or createResult(None, mortality_analytics(farmer["farmer_id"]))


@farmer_bp.route("/reminders", methods=["GET", "POST"])
@jwt_required()
def reminders():
    farmer, error = farmer_only()
    if error: return error
    fid = farmer["farmer_id"]
    if request.method == "GET":
        return createResult(None, executeQuery("""SELECT *, CASE WHEN status='Scheduled' AND scheduled_at < NOW() THEN 'Overdue' ELSE status END computed_status
            FROM Farmer_Reminders WHERE farmer_id=%s ORDER BY scheduled_at""", (fid,)))
    data = request.get_json(silent=True) or {}
    categories = {"Vaccination", "Medicine", "Feed", "Cleaning", "Disinfection", "Inspection", "Equipment maintenance", "Other"}
    recurrences = {"None", "Daily", "Weekly", "Monthly"}
    if not str(data.get("task_name") or "").strip() or data.get("activity_category") not in categories:
        return createResult("task_name and a valid activity_category are required", None)
    if data.get("recurrence", "None") not in recurrences: return createResult("invalid recurrence", None)
    try: scheduled = datetime.fromisoformat(str(data["scheduled_at"]).replace("Z", "+00:00"))
    except (KeyError, TypeError, ValueError): return createResult("scheduled_at must be a valid ISO date/time", None)
    r_res = executeQuery("""INSERT INTO Farmer_Reminders (farmer_id, task_name, activity_category, scheduled_at, recurrence, instructions)
        VALUES (%s,%s,%s,%s,%s,%s)""", (fid, data["task_name"].strip(), data["activity_category"], scheduled, data.get("recurrence", "None"), data.get("instructions")))
    if isinstance(r_res, dict) and r_res.get("lastrowid"):
        sync_and_outbox("Farmer_Reminders", r_res["lastrowid"], "INSERT")
    return createResult(None, {"created": True})


@farmer_bp.route("/reminders/<int:reminder_id>", methods=["PUT", "DELETE"])
@jwt_required()
def update_reminder(reminder_id):
    farmer, error = farmer_only()
    if error: return error
    fid = farmer["farmer_id"]
    if request.method == "DELETE":
        executeQuery("DELETE FROM Farmer_Reminders WHERE reminder_id=%s AND farmer_id=%s", (reminder_id, fid))
        sync_and_outbox("Farmer_Reminders", reminder_id, "DELETE")
        return createResult(None, {"deleted": True})
    data = request.get_json(silent=True) or {}
    if data.get("status") == "Completed":
        executeQuery("UPDATE Farmer_Reminders SET status='Completed', completed_at=NOW() WHERE reminder_id=%s AND farmer_id=%s", (reminder_id, fid))
        sync_and_outbox("Farmer_Reminders", reminder_id, "UPDATE")
        return createResult(None, {"updated": True})
    return createResult("only completion is currently editable; delete and recreate to change scheduling", None)


@farmer_bp.route("/vaccinations", methods=["GET", "POST"])
@jwt_required()
def vaccinations():
    farmer, error = farmer_only()
    if error: return error
    fid = farmer["farmer_id"]
    if request.method == "GET":
        rows = executeQuery("""SELECT *, CASE WHEN status='Scheduled' AND scheduled_date=CURRENT_DATE THEN 'Due Today'
            WHEN status='Scheduled' AND scheduled_date < CURRENT_DATE THEN 'Missed' ELSE status END computed_status
            FROM Vaccinations WHERE farmer_id=%s ORDER BY scheduled_date""", (fid,))
        return createResult(None, rows)
    data = request.get_json(silent=True) or {}
    if not str(data.get("vaccine_name") or "").strip() or not data.get("scheduled_date"):
        return createResult("vaccine_name and scheduled_date are required", None)
    try: datetime.strptime(data["scheduled_date"], "%Y-%m-%d")
    except ValueError: return createResult("scheduled_date must be YYYY-MM-DD", None)
    v_res = executeQuery("""INSERT INTO Vaccinations (farmer_id, flock_id, vaccine_name, target_disease, scheduled_date, dose_information, notes)
        VALUES (%s,%s,%s,%s,%s,%s,%s)""", (fid, data.get("flock_id"), data["vaccine_name"].strip(), data.get("target_disease"), data["scheduled_date"], data.get("dose_information"), data.get("notes")))
    if isinstance(v_res, dict) and v_res.get("lastrowid"):
        sync_and_outbox("Vaccinations", v_res["lastrowid"], "INSERT")
    return createResult(None, {"created": True})


@farmer_bp.route("/vaccinations/<int:vaccination_id>", methods=["PATCH"])
@jwt_required()
def update_vaccination(vaccination_id):
    farmer, error = farmer_only()
    if error: return error
    status = (request.get_json(silent=True) or {}).get("status")
    if status not in {"Scheduled", "Completed", "Missed"}: return createResult("invalid vaccination status", None)
    result = executeQuery("""UPDATE Vaccinations SET status=%s, completed_date=CASE WHEN %s='Completed' THEN CURRENT_DATE ELSE completed_date END
        WHERE vaccination_id=%s AND farmer_id=%s""", (status, status, vaccination_id, farmer["farmer_id"]))
    sync_and_outbox("Vaccinations", vaccination_id, "UPDATE")
    return createResult(None, {"updated": bool(result["affectedRows"])})


@farmer_bp.route("/alerts", methods=["GET"])
@jwt_required()
def alerts():
    farmer, error = farmer_only()
    if error: return error
    clauses, params = ["farmer_id=%s"], [farmer["farmer_id"]]
    for field, column in (("category", "category"), ("severity", "severity"), ("status", "status")):
        if request.args.get(field): clauses.append(f"{column}=%s"); params.append(request.args[field])
    return createResult(None, executeQuery(f"SELECT * FROM Farmer_Alerts WHERE {' AND '.join(clauses)} ORDER BY created_at DESC LIMIT 250", tuple(params)))


@farmer_bp.route("/alerts/<int:alert_id>", methods=["PATCH"])
@jwt_required()
def update_alert(alert_id):
    farmer, error = farmer_only()
    if error: return error
    status = (request.get_json(silent=True) or {}).get("status")
    if status not in {"Unread", "Read", "Acknowledged", "Resolved"}: return createResult("invalid alert status", None)
    executeQuery("UPDATE Farmer_Alerts SET status=%s WHERE alert_id=%s AND farmer_id=%s", (status, alert_id, farmer["farmer_id"]))
    sync_and_outbox("Farmer_Alerts", alert_id, "UPDATE")
    return createResult(None, {"updated": True})


@farmer_bp.route("/support-requests", methods=["GET", "POST"])
@jwt_required()
def support_requests():
    farmer, error = farmer_only()
    if error: return error
    fid = farmer["farmer_id"]
    if request.method == "GET":
        return createResult(None, executeQuery("SELECT * FROM Support_Requests WHERE farmer_id=%s ORDER BY created_at DESC", (fid,)))
    data = request.get_json(silent=True) or {}
    categories = {"Device not working", "Sensor not responding", "Hardware installation", "Hardware replacement", "Technical issue", "Other"}
    if data.get("category") not in categories or not str(data.get("description") or "").strip():
        return createResult("a valid category and description are required", None)
    priority = (data.get("priority") or "Medium").title()
    if priority not in {"Low", "Medium", "High", "Critical"}: return createResult("invalid priority", None)
    s_res = executeQuery("INSERT INTO Support_Requests (farmer_id, category, description, priority) VALUES (%s,%s,%s,%s)", (fid, data["category"], data["description"].strip(), priority))
    if isinstance(s_res, dict) and s_res.get("lastrowid"):
        sync_and_outbox("Support_Requests", s_res["lastrowid"], "INSERT")
    return createResult(None, {"created": True})


@farmer_bp.route("/veterinarian-requests", methods=["GET", "POST"])
@jwt_required()
def veterinarian_requests():
    farmer, error = farmer_only()
    if error: return error
    fid = farmer["farmer_id"]
    if request.method == "GET":
        return createResult(None, executeQuery("SELECT * FROM Veterinarian_Requests WHERE farmer_id=%s ORDER BY created_at DESC", (fid,)))
    data = request.get_json(silent=True) or {}
    # Snapshot is context for a veterinarian to review, never a diagnosis.
    latest_environment = executeQuery("SELECT temperature, humidity, ammonia, timestamp FROM environment_readings WHERE farm_id=%s ORDER BY timestamp DESC LIMIT 1", (fid,))
    snapshot = {"risk_level": data.get("risk_level"), "environment": latest_environment[0] if latest_environment else None,
                "mortality": mortality_analytics(fid), "prediction": data.get("prediction")}
    vr_res = executeQuery("INSERT INTO Veterinarian_Requests (farmer_id, disease_alert, message, snapshot) VALUES (%s,%s,%s,%s)", (fid, data.get("disease_alert"), data.get("message"), json_value(snapshot)))
    if isinstance(vr_res, dict) and vr_res.get("lastrowid"):
        sync_and_outbox("Veterinarian_Requests", vr_res["lastrowid"], "INSERT")
    return createResult(None, {"created": True, "message": "Request shared for veterinary review; no diagnosis was made."})


@farmer_bp.route("/disease-predictions", methods=["GET"])
@jwt_required()
def disease_predictions():
    farmer, error = farmer_only()
    return error or createResult(None, executeQuery("SELECT * FROM Disease_Prediction_Details WHERE farmer_id=%s ORDER BY screened_at DESC LIMIT 100", (farmer["farmer_id"],)))


@farmer_bp.route("/poultry-images", methods=["POST"])
@jwt_required()
def upload_poultry_image_endpoint():
    """
    Primary endpoint for manual and ESP32-CAM poultry image uploads.
    Validates, uploads to private Supabase Storage bucket 'poultry-images',
    persists metadata, runs CNN inference, and returns signed URL.
    """
    farmer, error = farmer_only()
    if error:
        return error

    image = request.files.get("image")
    if image is None or not image.filename:
        return createResult("image file is required", None)

    fid = farmer["farmer_id"]
    source = request.form.get("source", "Manual_Upload")
    device_id = request.form.get("device_id")

    # 1. Upload to Supabase Storage
    up_ok, up_res = upload_poultry_image(image.stream, fid, image.filename)
    if not up_ok:
        return createResult(f"Image storage upload failed: {up_res}", None)

    storage_path = up_res["storage_path"]
    image_bytes = up_res["image_bytes"]
    file_size = up_res["file_size"]
    mime_type = up_res["mime_type"]

    # 2. Record initial metadata in poultry_images table
    insert_img_query = """
        INSERT INTO poultry_images
        (farmer_id, device_id, storage_bucket, storage_path, original_filename, file_size_bytes, mime_type, source, processing_status)
        VALUES (%s, %s, 'poultry-images', %s, %s, %s, %s, %s, 'processing')
    """
    img_db = executeQuery(insert_img_query, (fid, device_id, storage_path, image.filename, file_size, mime_type, source))
    image_id = img_db.get("lastrowid") if isinstance(img_db, dict) else None

    # 3. Run verified 3-class ResNet-18 CNN model via independent microservice
    prediction_result = None
    pred_id = None
    predicted_class = None
    confidence = None

    try:
        from services.cnn_client import predict_image_remotely
        call_ok, call_res = predict_image_remotely(image_bytes, image.filename)
        if call_ok and isinstance(call_res, dict):
            prediction_result = call_res
            predicted_class = prediction_result.get("predicted_class") or prediction_result.get("predicted_disease")
            confidence = float(prediction_result.get("confidence", 0.0))
            risk = "Low" if predicted_class == "Healthy" else ("High" if confidence >= .75 else "Medium")

            # Save to Disease_Predictions and Disease_Prediction_Details for compatibility
            pred_res = executeQuery(
                """INSERT INTO Disease_Predictions (farmer_id, disease_name, risk_level, confidence_score, model_used)
                   VALUES (%s,%s,%s,%s,%s)""",
                (fid, predicted_class, risk, round(confidence * 100, 2), prediction_result.get("model", "ResNet18"))
            )
            pred_id = pred_res.get("lastrowid") if isinstance(pred_res, dict) else None

            if pred_id:
                executeQuery(
                    """INSERT INTO Disease_Prediction_Details (prediction_id, farmer_id, predicted_class, confidence, probabilities, image_name)
                       VALUES (%s,%s,%s,%s,%s,%s)""",
                    (pred_id, fid, predicted_class, confidence, json_value(prediction_result.get("probabilities")), image.filename)
                )

            # Update poultry_images status to completed
            if image_id:
                executeQuery(
                    """UPDATE poultry_images
                       SET processing_status = 'completed', prediction_id = %s, predicted_class = %s, confidence = %s
                       WHERE image_id = %s""",
                    (pred_id, predicted_class, round(confidence * 100, 2), image_id)
                )

            if predicted_class != "Healthy":
                severity = "HIGH" if confidence >= .75 else "MEDIUM"
                create_alert(fid, "DISEASE RISK", severity, "AI-based screening requires attention",
                             f"Potential {predicted_class} indication ({confidence * 100:.1f}% confidence). This is not a veterinary diagnosis; consult a veterinarian.",
                             f"screening:{predicted_class}", 120)
        else:
            err_msg = str(call_res) if call_res else "CNN inference returned invalid result"
            if image_id:
                executeQuery("UPDATE poultry_images SET processing_status = 'failed', error_message = %s WHERE image_id = %s", (err_msg[:250], image_id))
            prediction_result = {"error": f"Inference processing failed: {err_msg}"}

    except Exception as exc:
        if image_id:
            executeQuery("UPDATE poultry_images SET processing_status = 'failed', error_message = %s WHERE image_id = %s", (str(exc)[:250], image_id))
        prediction_result = {"error": f"Inference processing failed: {str(exc)}"}

    # 4. Generate temporary signed URL for authorized frontend display
    sign_ok, signed_url = create_signed_image_url(storage_path, expires_in=3600)

    response_payload = {
        "image_id": image_id,
        "storage_path": storage_path,
        "signed_url": signed_url if sign_ok else None,
        "processing_status": "completed" if (prediction_result and "error" not in prediction_result) else "failed",
        "predicted_disease": predicted_class,
        "predicted_class": predicted_class,
        "confidence": confidence,
        "probabilities": prediction_result.get("probabilities") if prediction_result else None,
        "model": prediction_result.get("model") if prediction_result else None,
        "risk_level": "Low" if predicted_class == "Healthy" else ("High" if (confidence and confidence >= .75) else "Medium"),
        "disclaimer": "AI-based screening only; not a confirmed veterinary diagnosis."
    }

    if response_payload["processing_status"] == "failed":
        err_msg = (prediction_result or {}).get("error", "AI image inference failed")
        return createResult(err_msg, response_payload)

    return createResult(None, response_payload)


@farmer_bp.route("/poultry-images", methods=["GET"])
@jwt_required()
def get_farmer_poultry_images():
    """Returns uploaded images for the authenticated farmer with authorized signed URLs."""
    farmer, error = farmer_only()
    if error:
        return error

    fid = farmer["farmer_id"]
    rows = executeQuery(
        """SELECT image_id, farmer_id, device_id, storage_bucket, storage_path, original_filename,
                  file_size_bytes, mime_type, source, processing_status, prediction_id,
                  predicted_class, confidence, error_message,
                  COALESCE(captured_at, created_at) AS captured_at, created_at
           FROM poultry_images
           WHERE farmer_id = %s
           ORDER BY created_at DESC LIMIT 50""",
        (fid,)
    )

    results = []
    for r in (rows or []):
        img_dict = dict(r)
        sp = r.get("storage_path")
        if sp:
            s_ok, s_url = create_signed_image_url(sp, expires_in=3600)
            img_dict["signed_url"] = s_url if s_ok else None
        else:
            img_dict["signed_url"] = None
        results.append(img_dict)

    return createResult(None, results)


@farmer_bp.route("/poultry-images/<int:image_id>/signed-url", methods=["GET"])
@jwt_required()
def get_image_signed_url(image_id):
    """Generates a fresh temporary signed URL for an image if authorized."""
    farmer, error = farmer_only()
    if error:
        return error

    fid = farmer["farmer_id"]
    rows = executeQuery("SELECT storage_path FROM poultry_images WHERE image_id = %s AND farmer_id = %s", (image_id, fid))
    if not rows:
        return createResult("Image not found or access unauthorized", None)

    ok, signed_url = create_signed_image_url(rows[0]["storage_path"], expires_in=3600)
    if not ok:
        return createResult(f"Could not generate signed URL: {signed_url}", None)

    return createResult(None, {"signed_url": signed_url})


@farmer_bp.route("/disease-prediction", methods=["POST"])
@jwt_required()
def disease_prediction():
    """Compatible wrapper that calls the unified storage + inference pipeline."""
    return upload_poultry_image_endpoint()



@farmer_bp.route("/reports/generate", methods=["POST"])
@jwt_required()
def generate_report():
    farmer, error = farmer_only()
    if error: return error
    data = request.get_json(silent=True) or {}
    try:
        start = datetime.strptime(data["start_date"], "%Y-%m-%d").date()
        end = datetime.strptime(data["end_date"], "%Y-%m-%d").date()
        if start > end: raise ValueError
    except (KeyError, ValueError): return createResult("a valid start_date and end_date (YYYY-MM-DD) are required", None)
    fid = farmer["farmer_id"]
    env = executeQuery("""SELECT AVG(temperature) average_temperature, MIN(temperature) minimum_temperature, MAX(temperature) maximum_temperature,
        AVG(humidity) average_humidity, MIN(humidity) minimum_humidity, MAX(humidity) maximum_humidity,
        AVG(ammonia) average_ammonia, MAX(ammonia) maximum_ammonia FROM environment_readings WHERE farm_id=%s AND DATE(timestamp) BETWEEN %s AND %s""", (fid, start, end))[0]
    alerts = executeQuery("""SELECT severity, status, COUNT(*) count FROM Farmer_Alerts WHERE farmer_id=%s AND DATE(created_at) BETWEEN %s AND %s GROUP BY severity, status""", (fid, start, end))
    predictions = executeQuery("""SELECT predicted_class, COUNT(*) count FROM Disease_Prediction_Details WHERE farmer_id=%s AND DATE(screened_at) BETWEEN %s AND %s GROUP BY predicted_class""", (fid, start, end))
    vaccinations = executeQuery("""SELECT status, COUNT(*) count FROM Vaccinations WHERE farmer_id=%s AND scheduled_date BETWEEN %s AND %s GROUP BY status""", (fid, start, end))
    return createResult(None, {"report_title": "Poultry Guard AI Farm Report", "farm": farmer, "period": {"start": str(start), "end": str(end), "generated_at": datetime.utcnow().isoformat()}, "environment": env, "mortality": mortality_analytics(fid), "alert_summary": alerts, "ai_screening": predictions, "vaccinations": vaccinations, "note": "This API returns verified report data; render it as PDF/CSV in a configured report-export service."})


@farmer_bp.route("/hardware-kit", methods=["GET"])
@jwt_required()
def hardware_kit_status():
    """Expose the farmer's assigned kit, or their outstanding request."""
    farmer, error = farmer_only()
    if error:
        return error

    fid = farmer["farmer_id"]
    assignments = []
    requests = []

    try:
        assignments = executeQuery(
            """SELECT hk.hardware_kit_id, hk.kit_code, hk.esp32_device_id, hk.esp8266_device_id, hk.pcb_serial_number,
                      hk.firmware_version, hk.status, hk.installation_date, hk.last_seen_at, hk.last_telemetry_at,
                      da.assigned_at
               FROM Device_Assignments da
               JOIN Hardware_Kits hk ON hk.hardware_kit_id=da.hardware_kit_id
               WHERE da.farmer_id=%s AND da.status='Active'
               ORDER BY da.assigned_at DESC LIMIT 1""",
            (fid,),
        )
        requests = executeQuery(
            """SELECT request_id, reason, priority, status, requested_at, updated_at
               FROM Hardware_Assignment_Requests
               WHERE farmer_id=%s AND status='Pending'
               ORDER BY requested_at DESC LIMIT 1""",
            (fid,),
        )
    except Exception as e:
        print(f"[WARN] MySQL hardware-kit status query failed ({e}), checking Supabase.")
        try:
            from services.sync_service import execute_supabase_rest
            ok_da, da_rows = execute_supabase_rest("GET", f"device_assignments?farmer_id=eq.{fid}&status=eq.Active&order=assigned_at.desc&limit=1")
            if ok_da and da_rows:
                hk_id = da_rows[0].get("hardware_kit_id")
                if hk_id:
                    ok_hk, hk_rows = execute_supabase_rest("GET", f"hardware_kits?hardware_kit_id=eq.{hk_id}&limit=1")
                    if ok_hk and hk_rows:
                        assignments = [hk_rows[0]]
            ok_req, req_rows = execute_supabase_rest("GET", f"hardware_assignment_requests?farmer_id=eq.{fid}&status=eq.Pending&order=requested_at.desc&limit=1")
            if ok_req and req_rows:
                requests = req_rows
        except Exception as sup_e:
            print(f"[WARN] Supabase hardware-kit fallback failed: {sup_e}")

    return createResult(None, {
        "assignment": assignments[0] if assignments else None,
        "request": requests[0] if requests else None,
    })


@farmer_bp.route("/hardware-kit/request", methods=["POST"])
@jwt_required()
def request_hardware_kit():
    """Create one pending hardware request; the admin chooses an available kit."""
    farmer, error = farmer_only()
    if error:
        return error

    if not farmer.get("farm_name") or not farmer.get("address"):
        return createResult("Complete your farm profile before requesting a hardware kit", None), 400

    fid = farmer["farmer_id"]

    active = []
    pending = []
    try:
        active = executeQuery(
            "SELECT assignment_id FROM Device_Assignments WHERE farmer_id=%s AND status='Active' LIMIT 1",
            (fid,),
        )
        pending = executeQuery(
            "SELECT request_id FROM Hardware_Assignment_Requests WHERE farmer_id=%s AND status='Pending' LIMIT 1",
            (fid,),
        )
    except Exception as e:
        print(f"[WARN] MySQL query failed in request_hardware_kit ({e}), checking Supabase.")
        try:
            from services.sync_service import execute_supabase_rest
            ok_a, a_rows = execute_supabase_rest("GET", f"device_assignments?farmer_id=eq.{fid}&status=eq.Active&limit=1")
            if ok_a and a_rows:
                active = a_rows
            ok_p, p_rows = execute_supabase_rest("GET", f"hardware_assignment_requests?farmer_id=eq.{fid}&status=eq.Pending&limit=1")
            if ok_p and p_rows:
                pending = p_rows
        except Exception:
            pass

    if active:
        return createResult("A hardware kit is already assigned to this farm", None), 400

    if pending:
        return createResult(None, {"request_id": pending[0].get("request_id"), "status": "Pending"})

    data = request.get_json(silent=True) or {}
    reason = (data.get("reason") or "Farmer requested a hardware kit.").strip()
    priority = (data.get("priority") or "Medium").title()
    if priority not in {"Low", "Medium", "High", "Critical"}:
        return createResult("priority must be Low, Medium, High, or Critical", None), 400

    try:
        req_res = executeQuery(
            """INSERT INTO Hardware_Assignment_Requests
               (farmer_id, farm_name_snapshot, location_snapshot, reason, priority)
               VALUES (%s, %s, %s, %s, %s)""",
            (fid, farmer["farm_name"], farmer["address"], reason, priority),
        )
        if isinstance(req_res, dict) and req_res.get("lastrowid"):
            sync_and_outbox("Hardware_Assignment_Requests", req_res["lastrowid"], "INSERT")
        return createResult(None, {"status": "Pending"})
    except Exception as e:
        print(f"[WARN] MySQL insert failed in request_hardware_kit: {e}, attempting Supabase fallback")
        try:
            from services.sync_service import execute_supabase_rest
            payload = {
                "farmer_id": fid,
                "farm_name_snapshot": farmer["farm_name"],
                "location_snapshot": farmer["address"],
                "reason": reason,
                "priority": priority,
                "status": "Pending",
            }
            ok_ins, ins_res = execute_supabase_rest("POST", "hardware_assignment_requests", payload)
            if ok_ins:
                return createResult(None, {"status": "Pending"})
        except Exception as sp_err:
            print(f"[WARN] Supabase insert failed: {sp_err}")
        return createResult("Database operation failed: unable to submit hardware request", None), 500


def get_farmer_active_kit(farmer_id):
    """Retrieve the farmer's active hardware kit configuration without exposing keys to response."""
    try:
        rows = executeQuery(
            """SELECT hk.hardware_kit_id, hk.kit_code, hk.esp8266_device_id,
                      hk.thingspeak_channel_id, hk.thingspeak_read_api_key,
                      hk.last_telemetry_at, hk.last_seen_at, hk.status
               FROM Device_Assignments da
               JOIN Hardware_Kits hk ON hk.hardware_kit_id=da.hardware_kit_id
               WHERE da.farmer_id=%s AND da.status='Active'
               ORDER BY da.assigned_at DESC LIMIT 1""",
            (farmer_id,)
        )
        if rows:
            return rows[0]
    except Exception as e:
        print(f"[WARN] MySQL error fetching farmer active kit: {e}")

    try:
        from services.sync_service import execute_supabase_rest
        ok, assigns = execute_supabase_rest("GET", f"device_assignments?farmer_id=eq.{farmer_id}&status=eq.Active&order=assigned_at.desc&limit=1")
        if ok and assigns:
            hk_id = assigns[0].get("hardware_kit_id")
            if hk_id:
                ok2, kits = execute_supabase_rest("GET", f"hardware_kits?hardware_kit_id=eq.{hk_id}&limit=1")
                if ok2 and kits:
                    return kits[0]
    except Exception as e:
        print(f"[WARN] Supabase error fetching farmer active kit: {e}")

    return None


def get_or_sync_farmer_telemetry(farmer_id):
    """
    Fetches latest telemetry from ThingSpeak channel, persists to database (with deduplication),
    or falls back to database records. Evaluates 300s freshness window.
    """
    kit = get_farmer_active_kit(farmer_id)
    if not kit:
        return None, "No active hardware kit assigned to this farm"

    channel_id = kit.get("thingspeak_channel_id")
    read_key = kit.get("thingspeak_read_api_key")
    hid = kit["hardware_kit_id"]

    latest_feed = None

    if channel_id:
        ts_res = fetch_latest_telemetry(channel_id, read_key)
        if ts_res.get("success"):
            latest_feed = ts_res
            entry_id = ts_res.get("entry_id")
            telem = ts_res.get("telemetry", {})
            recorded_at_str = ts_res.get("recorded_at")

            # Persist and deduplicate
            try:
                save_telemetry_record(
                    hardware_kit_id=hid,
                    farmer_id=farmer_id,
                    thingspeak_entry_id=entry_id,
                    temperature=telem.get("temperature"),
                    humidity=telem.get("humidity"),
                    ammonia=telem.get("ammonia"),
                    vocalization_activity=telem.get("vocalization_activity"),
                    raw_payload=ts_res.get("raw_feed"),
                    recorded_at=recorded_at_str
                )
            except Exception as e:
                print(f"[WARN] Error saving telemetry record: {e}")

    # If live fetch failed or no channel, fall back to DB
    if not latest_feed:
        db_rec = get_latest_telemetry_from_db(hid)
        if db_rec:
            age_seconds = None
            is_fresh = False
            if db_rec.get("recorded_at"):
                try:
                    clean_str = str(db_rec["recorded_at"]).replace('Z', '+00:00')
                    rec_dt = datetime.fromisoformat(clean_str)
                    if rec_dt.tzinfo is None:
                        rec_dt = rec_dt.replace(tzinfo=timezone.utc)
                    age_seconds = max(0, int((datetime.now(timezone.utc) - rec_dt).total_seconds()))
                    is_fresh = (age_seconds <= 300)
                except Exception:
                    age_seconds = None
                    is_fresh = False

            latest_feed = {
                "success": True,
                "entry_id": db_rec.get("thingspeak_entry_id"),
                "recorded_at": db_rec.get("recorded_at"),
                "age_seconds": age_seconds,
                "is_fresh": is_fresh,
                "device_status": "Online" if is_fresh else "Offline",
                "telemetry": {
                    "temperature": db_rec.get("temperature"),
                    "humidity": db_rec.get("humidity"),
                    "ammonia": db_rec.get("ammonia"),
                    "vocalization_activity": db_rec.get("vocalization_activity")
                }
            }

    if not latest_feed:
        return {
            "hardware_kit_id": hid,
            "kit_code": kit["kit_code"],
            "esp8266_device_id": kit.get("esp8266_device_id"),
            "device_status": "Offline",
            "is_fresh": False,
            "freshness_status": "Stale",
            "age_seconds": None,
            "recorded_at": None,
            "telemetry": None
        }, None

    is_fresh = latest_feed.get("is_fresh", False)
    return {
        "hardware_kit_id": hid,
        "kit_code": kit["kit_code"],
        "esp8266_device_id": kit.get("esp8266_device_id"),
        "device_status": "Online" if is_fresh else "Offline",
        "is_fresh": is_fresh,
        "freshness_status": "Fresh" if is_fresh else "Stale",
        "age_seconds": latest_feed.get("age_seconds"),
        "recorded_at": latest_feed.get("recorded_at"),
        "telemetry": latest_feed.get("telemetry")
    }, None


@farmer_bp.route("/telemetry", methods=["GET"])
@jwt_required()
def farmer_telemetry():
    farmer, error = farmer_only()
    if error: return error

    fid = farmer["farmer_id"]
    data, err = get_or_sync_farmer_telemetry(fid)
    if err:
        return createResult(err, None), 404
    return createResult(None, data)


@farmer_bp.route("/device-status", methods=["GET"])
@jwt_required()
def farmer_device_status():
    farmer, error = farmer_only()
    if error: return error

    fid = farmer["farmer_id"]
    data, err = get_or_sync_farmer_telemetry(fid)
    if err:
        return createResult(err, None), 404

    return createResult(None, {
        "hardware_kit_id": data.get("hardware_kit_id"),
        "kit_code": data.get("kit_code"),
        "esp8266_device_id": data.get("esp8266_device_id"),
        "device_status": data.get("device_status"),
        "is_fresh": data.get("is_fresh"),
        "freshness_status": data.get("freshness_status"),
        "age_seconds": data.get("age_seconds"),
        "recorded_at": data.get("recorded_at")
    })


@farmer_bp.route("/disease-status", methods=["GET"])
@jwt_required()
def farmer_disease_status():
    farmer, error = farmer_only()
    if error: return error

    fid = farmer["farmer_id"]
    data, err = get_or_sync_farmer_telemetry(fid)
    if err:
        return createResult(err, None), 404

    # Telemetry must be verified as fresh (<= 300s) before feeding into AI/ML model
    if not data or not data.get("is_fresh") or not data.get("telemetry"):
        return createResult(None, {
            "telemetry_fresh": False,
            "device_status": data.get("device_status", "Offline") if data else "Offline",
            "age_seconds": data.get("age_seconds") if data else None,
            "message": "Telemetry data is stale (> 300 seconds) or unavailable. Real-time inference excluded.",
            "risk_level": "Unknown",
            "predicted_class": "Unknown",
            "recommendation": "Check IoT device connection and ensure the ESP8266 is transmitting telemetry."
        })

    telem = data["telemetry"]
    temp = telem.get("temperature")
    hum = telem.get("humidity")
    amm = telem.get("ammonia")

    if temp is None or hum is None:
        return createResult(None, {
            "telemetry_fresh": False,
            "message": "Telemetry missing required temperature or humidity values.",
            "risk_level": "Unknown",
            "predicted_class": "Unknown",
            "recommendation": "Ensure sensor hardware is operating normally."
        })

    predict_environmental_disease = _get_environmental_predictor()
    if not predict_environmental_disease:
        return createResult("Environmental ML predictor is not loaded.", None)

    # Fetch farm parameters
    breed = farmer.get("breed") or "Broiler Ross 308"
    mort_data = mortality_analytics(farmer["farmer_id"])
    mortality_rate = mort_data.get("mortality_rate", 0.5) if mort_data else 0.5

    input_payload = {
        "temperature": temp,
        "humidity": hum,
        "ammonia": amm if amm is not None else 10.0,
        "breed": breed,
        "mortality_rate": mortality_rate
    }

    try:
        prediction = predict_environmental_disease(input_payload)
        pred_class = prediction.get("predicted_class", "Healthy")
        confidence = prediction.get("confidence", 0.0)
        probs = prediction.get("probabilities", {})

        recommendations = {
            "Healthy": "Environmental conditions are optimal. Continue regular feeding and biosecurity sanitation protocols.",
            "Infectious Coryza": "High risk of Infectious Coryza detected due to elevated ammonia/humidity. Inspect coop ventilation immediately, check birds for nasal discharge, and disinfect drinkers.",
            "Fowlpox": "Environmental stress and flock indicators show risk of Fowlpox. Enhance mosquito/vector control and inspect birds for cutaneous or diphtheritic lesions."
        }
        rec_text = recommendations.get(pred_class, "Monitor flock health closely.")

        return createResult(None, {
            "telemetry_fresh": True,
            "device_status": data["device_status"],
            "age_seconds": data["age_seconds"],
            "sensor_readings": telem,
            "prediction": {
                "predicted_class": pred_class,
                "confidence": confidence,
                "probabilities": probs,
                "risk_level": "Low" if pred_class == "Healthy" else ("High" if confidence > 0.6 else "Medium"),
                "recommendation": rec_text
            }
        })
    except Exception as e:
        return createResult(f"Error running disease prediction: {str(e)}", None)


@farmer_bp.route("/wifi", methods=["GET"])
@jwt_required()
def farmer_wifi_get():
    """Return the farmer's saved Wi-Fi SSID and a is_configured bool (password never exposed)."""
    farmer, error = farmer_only()
    if error: return error
    fid = farmer["farmer_id"]
    rows = executeQuery("SELECT wifi_ssid FROM Farmers WHERE farmer_id=%s", (fid,))
    ssid = rows[0].get("wifi_ssid") if rows else None
    return createResult(None, {
        "wifi_ssid": ssid or "",
        "is_configured": bool(ssid)
    })


@farmer_bp.route("/wifi", methods=["POST"])
@jwt_required()
def farmer_wifi_save():
    """Save / update farm Wi-Fi SSID and password. Password is stored but never returned via API."""
    farmer, error = farmer_only()
    if error: return error
    fid = farmer["farmer_id"]
    data = request.get_json(silent=True) or {}
    ssid = (data.get("wifi_ssid") or "").strip()
    password = (data.get("wifi_password") or "").strip()
    if not ssid:
        return createResult("wifi_ssid is required", None)
    # Update Farmers table
    executeQuery("UPDATE Farmers SET wifi_ssid=%s, wifi_password=%s WHERE farmer_id=%s", (ssid, password or None, fid))
    # Propagate to the active Hardware_Kit so the ESP8266 can fetch credentials
    kit = get_farmer_active_kit(fid)
    if kit:
        executeQuery(
            "UPDATE Hardware_Kits SET wifi_ssid=%s, wifi_password=%s WHERE hardware_kit_id=%s",
            (ssid, password or None, kit["hardware_kit_id"])
        )
    return createResult(None, {"wifi_ssid": ssid, "is_configured": True})


@farmer_bp.route("/hardware-kit/summary", methods=["GET"])
@jwt_required()
def hardware_kit_summary():
    """Return the farmer's latest hardware assignment and latest request regardless of request status."""
    if get_jwt().get("role") != "Farmer":
        return createResult("Access Denied : Farmer Only", None)
    farmer = current_farmer()
    if not farmer:
        return createResult("Farmer account not found", None)
    fid = farmer["farmer_id"]

    assignment = executeQuery(
        """SELECT hk.hardware_kit_id, hk.kit_code, hk.esp32_device_id, hk.esp8266_device_id,
                  hk.pcb_serial_number, hk.firmware_version, hk.status, hk.installation_date,
                  hk.last_seen_at, hk.last_telemetry_at, da.assigned_at
           FROM Device_Assignments da
           JOIN Hardware_Kits hk ON hk.hardware_kit_id=da.hardware_kit_id
           WHERE da.farmer_id=%s AND da.status='Active'
           ORDER BY da.assigned_at DESC LIMIT 1""",
        (fid,)
    )
    # Return the latest request regardless of status (Pending, Approved, Assigned, Rejected)
    request_row = executeQuery(
        """SELECT request_id, reason, priority, status, requested_at, updated_at
           FROM Hardware_Assignment_Requests
           WHERE farmer_id=%s
           ORDER BY requested_at DESC LIMIT 1""",
        (fid,)
    )
    # Wi-Fi config status
    wifi_rows = executeQuery("SELECT wifi_ssid FROM Farmers WHERE farmer_id=%s", (fid,))
    wifi_configured = bool(wifi_rows and wifi_rows[0].get("wifi_ssid"))

    return createResult(None, {
        "assignment": assignment[0] if assignment else None,
        "request": request_row[0] if request_row else None,
        "wifi_configured": wifi_configured
    })
