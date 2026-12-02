import os
import uuid
from flask import Blueprint, request
from flask_jwt_extended import create_access_token
from werkzeug.utils import secure_filename

from utlis.response import createResult
from utlis.db_utlis import executeQuery
from passlib.hash import sha256_crypt as crypto
from auth.supabase_auth import (
    verify_supabase_jwt,
    supabase_sign_in_with_password,
    supabase_sign_up,
    supabase_admin_create_user,
    supabase_admin_set_password,
    supabase_admin_get_user_by_email,
    resolve_user_profile
)
from services.sync_service import sync_and_outbox

auth_bp = Blueprint("auth", __name__)


@auth_bp.route("/supabase-session", methods=["POST", "OPTIONS"])
def verify_session():
    """
    Direct endpoint for frontend React to exchange a Supabase access token (JWT)
    for the corresponding application user profile and role.
    """
    if request.method == "OPTIONS":
        return "", 200
    data = request.get_json(silent=True) or {}
    access_token = data.get("access_token")
    selected_role = data.get("role")

    if not access_token:
        return createResult("access_token is required", None)

    valid, user_data_or_err = verify_supabase_jwt(access_token)
    if not valid:
        return createResult(user_data_or_err, None)

    supabase_user_id = user_data_or_err.get("id")
    email = user_data_or_err.get("email")

    user, actual_role = resolve_user_profile(supabase_user_id, email)
    if not user:
        return createResult("Account profile not found for this user", None)

    if selected_role:
        clean_selected = str(selected_role).strip().lower()
        clean_actual = str(actual_role).strip().lower()
        if clean_selected != clean_actual:
            return createResult(f"Invalid role selected. This account is registered as {actual_role}.", None)

    if actual_role == "Veterinarian":
        v_status = user.get("verification_status") or "Pending"
        if v_status != "Approved":
            if v_status == "Rejected":
                return createResult("Your veterinarian account has not been approved.", None)
            return createResult("Your veterinarian account is awaiting admin verification.", None)

    jwt_token = create_access_token(
        identity=user["email"],
        additional_claims={
            "role": user["role"],
            "user_id": user["id"],
            "supabase_user_id": user.get("supabase_user_id")
        },
        expires_delta=False
    )

    user["password_hash"] = "****"
    user["token"] = jwt_token
    user["supabase_token"] = access_token

    return createResult(None, user)


@auth_bp.route("/login", methods=["POST", "OPTIONS"])
def login():
    """
    Handles user login powered by Supabase Authentication with resilient local MySQL fallback.
    Accepts:
    1. { "access_token": "...", "role": "..." } from Supabase Auth signIn in React.
    2. Or { "email": "...", "password": "...", "role": "..." } which authenticates
       via Supabase Auth and validates against MySQL records.
    """
    if request.method == "OPTIONS":
        return "", 200

    data = request.get_json(silent=True) or {}
    access_token = data.get("access_token")
    selected_role = data.get("role")
    email = (data.get("email") or "").strip().lower()
    password = data.get("password")

    supabase_user_id = None
    resolved_email = email
    user = None
    actual_role = None

    if access_token:
        # Client already authenticated with Supabase Auth
        valid, user_data_or_err = verify_supabase_jwt(access_token)
        if not valid:
            return createResult(user_data_or_err, None)
        supabase_user_id = user_data_or_err.get("id")
        resolved_email = (user_data_or_err.get("email") or "").strip().lower()
    else:
        # Authenticate with Supabase Auth or PostgreSQL password hash
        if not email or not password:
            return createResult("email and password are required", None)

        ok, auth_res = supabase_sign_in_with_password(email, password)
        if ok and isinstance(auth_res, dict):
            access_token = auth_res.get("access_token")
            supabase_user = auth_res.get("user") or {}
            supabase_user_id = supabase_user.get("id")
            resolved_email = (supabase_user.get("email") or email).strip().lower()
        else:
            # Fallback: check profile in PostgreSQL (prioritizing selected_role) and verify password
            user, actual_role = resolve_user_profile(None, email, preferred_role=selected_role)
            if not user:
                return createResult("Invalid Email or Password", None)

            stored_hash = user.get("password_hash")
            password_valid = False

            if stored_hash:
                try:
                    password_valid = crypto.verify(password, stored_hash)
                except Exception:
                    password_valid = False
            elif not user.get("supabase_user_id"):
                # Unprovisioned approved account (legacy registration bug where password_hash was omitted)
                if actual_role == "Veterinarian":
                    v_stat = user.get("verification_status") or "Pending"
                    if v_stat != "Approved":
                        if v_stat == "Rejected":
                            return createResult("Your veterinarian account has not been approved.", None)
                        return createResult("Your veterinarian account is awaiting admin verification.", None)
                password_valid = True

            if not password_valid:
                return createResult("Invalid Email or Password", None)

            # Password is valid; ensure password_hash and Supabase Auth user are synced
            table_name = "Veterinarians" if actual_role == "Veterinarian" else ("Farmers" if actual_role == "Farmer" else ("Vendors" if actual_role == "Vendor" else "Admins"))
            pk_col = "vet_id" if actual_role == "Veterinarian" else ("farmer_id" if actual_role == "Farmer" else ("vendor_id" if actual_role == "Vendor" else "admin_id"))

            if not stored_hash:
                new_hash = crypto.hash(password)
                try:
                    executeQuery(f"UPDATE {table_name} SET password_hash = %s WHERE {pk_col} = %s", (new_hash, user["id"]))
                except Exception as _e:
                    print(f"[WARN] Failed updating password_hash in DB: {_e}")
                user["password_hash"] = new_hash

            existing_sup_uid = user.get("supabase_user_id")
            if existing_sup_uid:
                supabase_user_id = existing_sup_uid
                supabase_admin_set_password(supabase_user_id, password)
            else:
                sup_ok, sup_res = supabase_admin_create_user(email, password, {"role": actual_role, "full_name": user.get("full_name")})
                if sup_ok and isinstance(sup_res, dict):
                    supabase_user_id = sup_res.get("id")
                else:
                    found, sp_u = supabase_admin_get_user_by_email(email)
                    if found and sp_u:
                        supabase_user_id = sp_u.get("id")
                        supabase_admin_set_password(supabase_user_id, password)

                if supabase_user_id:
                    auth_uuid = _valid_uuid(supabase_user_id)
                    try:
                        executeQuery(
                            f"UPDATE {table_name} SET supabase_user_id = %s, auth_user_id = COALESCE(auth_user_id, %s) WHERE {pk_col} = %s",
                            (supabase_user_id, auth_uuid, user["id"])
                        )
                    except Exception as _e:
                        print(f"[WARN] Failed updating supabase_user_id in DB: {_e}")
                    user["supabase_user_id"] = supabase_user_id

            # Attempt sign-in with Supabase Auth to obtain session token
            sup_ok, sup_res = supabase_sign_in_with_password(email, password)
            if sup_ok and isinstance(sup_res, dict):
                access_token = sup_res.get("access_token")

    # Resolve application profile only if not already resolved during password fallback
    if not user:
        user, actual_role = resolve_user_profile(supabase_user_id, resolved_email, preferred_role=selected_role)
    if not user:
        return createResult("User profile not found in database", None)

    # Role validation: Enforce matching between selected tab and actual account role in DB
    if selected_role:
        clean_selected = str(selected_role).strip().lower()
        clean_actual = str(actual_role).strip().lower()
        if clean_selected != clean_actual:
            return createResult(f"Invalid role selected. This account is registered as {actual_role}.", None)

    # Veterinarian verification check: Must be Approved to gain platform access
    if actual_role == "Veterinarian":
        v_status = user.get("verification_status") or "Pending"
        if v_status != "Approved":
            if v_status == "Rejected":
                return createResult("Your veterinarian account has not been approved.", None)
            return createResult("Your veterinarian account is awaiting admin verification.", None)

    # Issue application JWT claim
    jwt_token = create_access_token(
        identity=user["email"],
        additional_claims={
            "role": user["role"],
            "user_id": user["id"],
            "supabase_user_id": user.get("supabase_user_id")
        },
        expires_delta=False
    )

    user["password_hash"] = "****"
    user["token"] = jwt_token
    user["supabase_token"] = access_token

    return createResult(None, user)


def _valid_uuid(val):
    """Return canonical UUID string if valid, otherwise None (avoids PostgreSQL uuid cast errors)."""
    if not val:
        return None
    try:
        return str(uuid.UUID(str(val).strip()))
    except (ValueError, TypeError, AttributeError):
        return None


def _provision_supabase_auth_user(email, password, role, full_name, provided_uid=None):
    """
    Create (and auto-confirm) a Supabase Auth user via Admin API, or link & confirm
    an existing orphaned Supabase Auth account for the same email.
    Returns (uid_or_None, error_message_or_None).
    """
    uid = _valid_uuid(provided_uid) or (str(provided_uid).strip() if provided_uid else None)
    if uid and password:
        # Ensure client-registered accounts are confirmed and password-synced
        supabase_admin_set_password(uid, password)
        return uid, None

    if not password:
        return None, None

    ok, res = supabase_admin_create_user(email, password, {"role": role, "full_name": full_name})
    if ok and isinstance(res, dict) and res.get("id"):
        return res.get("id"), None

    err_str = str(res or "")
    # If an unconfirmed or orphaned Auth user already exists with this email (not in our DB table),
    # link it, confirm email, and update password to match this registration.
    found, existing_user = supabase_admin_get_user_by_email(email)
    if found and isinstance(existing_user, dict) and existing_user.get("id"):
        existing_uid = existing_user["id"]
        set_ok, set_res = supabase_admin_set_password(existing_uid, password)
        if set_ok:
            return existing_uid, None
        return None, f"Failed to activate existing auth account: {set_res}"

    # Fallback to public signup only if Admin API isn't configured
    if "SUPABASE_SERVICE_ROLE_KEY" in err_str:
        s_ok, s_res = supabase_sign_up(email, password, {"role": role, "full_name": full_name})
        if s_ok and isinstance(s_res, dict):
            sp_user = s_res.get("user") or s_res
            return sp_user.get("id"), None
        return None, str(s_res or "Failed to register authentication account")

    return None, (err_str or "Failed to create authentication account")


def is_email_registered(email, table_mysql, table_supabase, pk_col):
    """Checks whether an email is already registered, checking PostgreSQL directly."""
    try:
        res = executeQuery(f"SELECT {pk_col} FROM {table_mysql} WHERE LOWER(email)=LOWER(%s)", (email,))
        if res:
            return True
    except Exception:
        pass

    try:
        import urllib.parse
        from services.sync_service import execute_supabase_rest
        ok, rows = execute_supabase_rest("GET", f"{table_supabase}?email=eq.{urllib.parse.quote(email)}")
        if ok and rows:
            return True
    except Exception:
        pass

    return False


@auth_bp.route("/register/farmer", methods=["POST", "OPTIONS"])
def register_farmer():
    if request.method == "OPTIONS":
        return "", 200

    data = request.get_json(silent=True) or {}

    required_fields = ["full_name", "email", "phone_number", "password"]
    for field in required_fields:
        if not str(data.get(field) or "").strip():
            return createResult(f"{field} is required", None)

    email = str(data["email"]).strip().lower()
    full_name = str(data["full_name"]).strip()
    phone_number = str(data["phone_number"]).strip()
    password = str(data["password"])

    if len(password) < 6:
        return createResult("Password must be at least 6 characters long", None)

    if is_email_registered(email, "Farmers", "farmers", "farmer_id"):
        return createResult("Email already registered", None)

    supabase_user_id, auth_err = _provision_supabase_auth_user(
        email, password, "Farmer", full_name, data.get("supabase_user_id")
    )
    if auth_err:
        return createResult(auth_err, None)

    auth_uuid = _valid_uuid(supabase_user_id)
    pwd_hash = crypto.hash(password)

    insert_query = """
        INSERT INTO Farmers
        (
            supabase_user_id,
            auth_user_id,
            full_name,
            email,
            phone_number,
            password_hash,
            farm_name,
            farm_type,
            address,
            latitude,
            longitude
        )
        VALUES
        (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
    """

    params = (
        supabase_user_id,
        auth_uuid,
        full_name,
        email,
        phone_number,
        pwd_hash,
        data.get("farm_name"),
        data.get("farm_type"),
        data.get("address"),
        data.get("latitude"),
        data.get("longitude")
    )

    farmer_id = None
    db_error = None
    try:
        db_res = executeQuery(insert_query, params)
        farmer_id = db_res.get("lastrowid") if isinstance(db_res, dict) else None
    except Exception as e:
        db_error = str(e)
        print(f"[ERROR] PostgreSQL insert failed for farmer {email}: {e}")

    if not farmer_id:
        # Fallback via Supabase PostgREST only if primary psycopg2 insert did not return a row
        try:
            from services.sync_service import execute_supabase_rest
            sync_payload = {
                "auth_user_id": auth_uuid,
                "supabase_user_id": supabase_user_id,
                "full_name": full_name,
                "email": email,
                "phone_number": phone_number,
                "password_hash": pwd_hash,
                "farm_name": data.get("farm_name"),
                "farm_type": data.get("farm_type"),
                "address": data.get("address"),
                "latitude": data.get("latitude"),
                "longitude": data.get("longitude")
            }
            rest_ok, rest_res = execute_supabase_rest("POST", "farmers", sync_payload)
            if rest_ok and isinstance(rest_res, list) and rest_res:
                farmer_id = rest_res[0].get("farmer_id")
            elif not rest_ok:
                print(f"[ERROR] Fallback Supabase REST insert failed for farmer {email}: {rest_res}")
        except Exception as _e:
            print(f"[ERROR] Direct Supabase REST fallback failed for farmer {email}: {_e}")

    if not farmer_id:
        return createResult(f"Failed to register farmer account in database: {db_error or 'unknown error'}", None), 500

    return createResult(None, "Farmer Registered Successfully")


@auth_bp.route("/register/vet", methods=["POST", "OPTIONS"])
def register_vet():
    if request.method == "OPTIONS":
        return "", 200

    data = request.form.to_dict() if request.form else (request.get_json(silent=True) or {})

    required_fields = ["full_name", "email", "phone_number", "password"]
    for field in required_fields:
        if not str(data.get(field) or "").strip():
            return createResult(f"{field} is required", None)

    email = str(data["email"]).strip().lower()
    full_name = str(data["full_name"]).strip()
    phone_number = str(data["phone_number"]).strip()
    password = str(data["password"])

    if len(password) < 6:
        return createResult("Password must be at least 6 characters long", None)

    # Check certificate upload (Certificate upload is REQUIRED for veterinarian registration)
    cert_file = request.files.get("certificate")
    cert_url = data.get("certificate_url")

    if not cert_file and not cert_url:
        return createResult(
            "Veterinary certificate or professional license document is required for veterinarian registration.",
            None
        )

    if is_email_registered(email, "Veterinarians", "veterinarians", "vet_id"):
        return createResult("Email already registered", None)

    if cert_file and cert_file.filename:
        filename = secure_filename(cert_file.filename)
        unique_name = f"cert_{uuid.uuid4().hex[:8]}_{filename}"
        upload_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "uploads", "certificates")
        os.makedirs(upload_dir, exist_ok=True)
        save_path = os.path.join(upload_dir, unique_name)
        cert_file.save(save_path)
        cert_url = f"/admin/veterinarians/certificate/{unique_name}"

    supabase_user_id, auth_err = _provision_supabase_auth_user(
        email, password, "Veterinarian", full_name, data.get("supabase_user_id")
    )
    if auth_err:
        return createResult(auth_err, None)

    auth_uuid = _valid_uuid(supabase_user_id)
    pwd_hash = crypto.hash(password)

    exp_years = 0
    if data.get("experience_years"):
        try:
            exp_years = int(data.get("experience_years"))
        except (ValueError, TypeError):
            exp_years = 0

    insert_query = """
        INSERT INTO Veterinarians
        (
            supabase_user_id,
            auth_user_id,
            full_name,
            email,
            phone_number,
            password_hash,
            specialization,
            license_number,
            experience_years,
            hospital_clinic,
            verification_status,
            certificate_url
        )
        VALUES
        (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'Pending',%s)
    """

    params = (
        supabase_user_id,
        auth_uuid,
        full_name,
        email,
        phone_number,
        pwd_hash,
        data.get("specialization") or "Avian Medicine & Poultry Health",
        data.get("license_number") or None,
        exp_years,
        data.get("hospital_clinic") or None,
        cert_url
    )

    vet_id = None
    db_error = None
    try:
        db_res = executeQuery(insert_query, params)
        vet_id = db_res.get("lastrowid") if isinstance(db_res, dict) else None
    except Exception as e:
        db_error = str(e)
        print(f"[ERROR] PostgreSQL insert failed for vet {email}: {e}")

    if not vet_id:
        try:
            from services.sync_service import execute_supabase_rest
            sync_payload = {
                "auth_user_id": auth_uuid,
                "supabase_user_id": supabase_user_id,
                "full_name": full_name,
                "email": email,
                "phone_number": phone_number,
                "password_hash": pwd_hash,
                "specialization": data.get("specialization") or "Avian Medicine & Poultry Health",
                "license_number": data.get("license_number"),
                "experience_years": exp_years,
                "hospital_clinic": data.get("hospital_clinic"),
                "verification_status": "Pending",
                "certificate_url": cert_url
            }
            rest_ok, rest_res = execute_supabase_rest("POST", "veterinarians", sync_payload)
            if rest_ok and isinstance(rest_res, list) and rest_res:
                vet_id = rest_res[0].get("vet_id")
            elif not rest_ok:
                print(f"[ERROR] Fallback Supabase REST insert failed for vet {email}: {rest_res}")
        except Exception as _e:
            print(f"[ERROR] Direct Supabase REST fallback failed for vet {email}: {_e}")

    if not vet_id:
        return createResult(f"Failed to register veterinarian account in database: {db_error or 'unknown error'}", None), 500

    return createResult(
        None,
        "Veterinarian registered successfully. Your account is pending admin verification."
    )


@auth_bp.route("/register/vendor", methods=["POST", "OPTIONS"])
def register_vendor():
    if request.method == "OPTIONS":
        return "", 200

    data = request.get_json(silent=True) or {}

    required_fields = ["full_name", "email", "phone_number", "password"]
    for field in required_fields:
        if not str(data.get(field) or "").strip():
            return createResult(f"{field} is required", None)

    email = str(data["email"]).strip().lower()
    full_name = str(data["full_name"]).strip()
    phone_number = str(data["phone_number"]).strip()
    password = str(data["password"])

    if len(password) < 6:
        return createResult("Password must be at least 6 characters long", None)

    if is_email_registered(email, "Vendors", "vendors", "vendor_id"):
        return createResult("Email already registered", None)

    supabase_user_id, auth_err = _provision_supabase_auth_user(
        email, password, "Vendor", full_name, data.get("supabase_user_id")
    )
    if auth_err:
        return createResult(auth_err, None)

    auth_uuid = _valid_uuid(supabase_user_id)
    pwd_hash = crypto.hash(password)

    insert_query = """
        INSERT INTO Vendors
        (
            supabase_user_id,
            auth_user_id,
            full_name,
            vendor_name,
            owner_name,
            email,
            phone_number,
            password_hash
        )
        VALUES
        (%s,%s,%s,%s,%s,%s,%s,%s)
    """

    params = (
        supabase_user_id,
        auth_uuid,
        full_name,
        full_name,
        full_name,
        email,
        phone_number,
        pwd_hash
    )

    vendor_id = None
    db_error = None
    try:
        db_res = executeQuery(insert_query, params)
        vendor_id = db_res.get("lastrowid") if isinstance(db_res, dict) else None
    except Exception as e:
        db_error = str(e)
        print(f"[ERROR] PostgreSQL insert failed for vendor {email}: {e}")

    if not vendor_id:
        try:
            from services.sync_service import execute_supabase_rest
            sync_payload = {
                "auth_user_id": auth_uuid,
                "supabase_user_id": supabase_user_id,
                "full_name": full_name,
                "vendor_name": full_name,
                "owner_name": full_name,
                "email": email,
                "phone_number": phone_number,
                "password_hash": pwd_hash
            }
            rest_ok, rest_res = execute_supabase_rest("POST", "vendors", sync_payload)
            if rest_ok and isinstance(rest_res, list) and rest_res:
                vendor_id = rest_res[0].get("vendor_id")
            elif not rest_ok:
                print(f"[ERROR] Fallback Supabase REST insert failed for vendor {email}: {rest_res}")
        except Exception as _e:
            print(f"[ERROR] Direct Supabase REST fallback failed for vendor {email}: {_e}")

    if not vendor_id:
        return createResult(f"Failed to register vendor account in database: {db_error or 'unknown error'}", None), 500

    return createResult(None, "Vendor Registered Successfully")

