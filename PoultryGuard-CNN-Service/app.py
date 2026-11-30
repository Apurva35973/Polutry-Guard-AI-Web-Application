import io
import os
import sys
from pathlib import Path

# Restrict PyTorch thread pools early
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("TORCH_NUM_THREADS", "1")

SERVICE_DIR = Path(__file__).resolve().parent
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

from flask import Flask, jsonify, request
from dotenv import load_dotenv
from PIL import Image, UnidentifiedImageError

load_dotenv(SERVICE_DIR / ".env")

from inference.image_predictor import load_image_model, predict_image

app = Flask(__name__)

# Max upload limit: 15 MB
MAX_IMAGE_BYTES = 15 * 1024 * 1024
app.config["MAX_CONTENT_LENGTH"] = MAX_IMAGE_BYTES

CNN_API_KEY = os.getenv("CNN_API_KEY", "").strip()

# Warm up / preload model once on startup.
# With gunicorn --preload this runs in the master process before workers fork,
# so workers inherit the already-loaded weights via copy-on-write (less RAM,
# no per-worker cold-start 502s).
_MODEL_LOAD_ERROR: str | None = None
try:
    load_image_model()
    print("[INFO] ResNet18 model loaded successfully.")
except Exception as _boot_err:
    _MODEL_LOAD_ERROR = str(_boot_err)
    print(f"[ERROR] ResNet18 model failed to load at startup: {_boot_err}")


def _authenticate_request():
    """Verify server-to-server API key if configured."""
    if not CNN_API_KEY:
        return True, None

    provided_key = (
        request.headers.get("X-API-Key")
        or request.headers.get("X-Api-Key")
        or ""
    ).strip()

    if not provided_key:
        auth_header = request.headers.get("Authorization", "").strip()
        if auth_header.startswith("Bearer "):
            provided_key = auth_header[7:].strip()

    if provided_key != CNN_API_KEY:
        return False, (jsonify({"success": False, "error": "Unauthorized: invalid or missing API key"}), 401)

    return True, None


@app.route("/health", methods=["GET"])
def health_check():
    """Health status and model readiness probe."""
    if _MODEL_LOAD_ERROR:
        return jsonify({
            "status": "error",
            "service": "PoultryGuard-CNN-Inference",
            "model": "ResNet18",
            "model_loaded": False,
            "error": _MODEL_LOAD_ERROR,
        }), 503

    try:
        model, idx_map, _ = load_image_model()
        model_ready = model is not None and bool(idx_map)
    except Exception as exc:
        return jsonify({
            "status": "degraded",
            "service": "PoultryGuard-CNN-Inference",
            "model": "ResNet18",
            "model_loaded": False,
            "error": str(exc),
        }), 503

    return jsonify({
        "status": "healthy" if model_ready else "degraded",
        "service": "PoultryGuard-CNN-Inference",
        "model": "ResNet18",
        "model_loaded": model_ready,
    }), (200 if model_ready else 503)


@app.route("/predict", methods=["POST"])
def predict():
    """
    Accept an image file, validate content and size, run ResNet18 CNN inference,
    and return structured JSON predictions.
    """
    is_auth, auth_err = _authenticate_request()
    if not is_auth:
        return auth_err

    # 1. Retrieve image bytes from multipart or direct upload
    image_bytes = None
    filename = "upload.jpg"

    if request.files:
        file = request.files.get("image") or request.files.get("file")
        if file and file.filename:
            filename = file.filename
            image_bytes = file.read()
    elif request.data:
        image_bytes = request.data
        filename = request.headers.get("X-Filename", "raw_image.jpg")

    if not image_bytes:
        return jsonify({
            "success": False,
            "error": "No image provided. Please send multipart form-data with field 'image'."
        }), 400

    if len(image_bytes) > MAX_IMAGE_BYTES:
        return jsonify({
            "success": False,
            "error": f"Image exceeds maximum permitted size of {MAX_IMAGE_BYTES // (1024*1024)}MB."
        }), 413

    # 2. Validate readable image content
    try:
        with Image.open(io.BytesIO(image_bytes)) as pil_img:
            img_format = pil_img.format
            if not img_format or img_format.upper() not in ("JPEG", "JPG", "PNG", "WEBP", "BMP", "MPO"):
                return jsonify({
                    "success": False,
                    "error": f"Unsupported image format: {img_format}. Allowed: JPEG, PNG, WEBP."
                }), 400
            # Force verification of actual image content
            pil_img.verify()
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        return jsonify({
            "success": False,
            "error": f"Invalid or corrupt image content: {str(exc)}"
        }), 400

    # 3. Execute model inference
    try:
        prediction = predict_image(image_bytes)
        return jsonify({
            "success": True,
            "predicted_class": prediction["predicted_class"],
            "predicted_disease": prediction.get("predicted_disease", prediction["predicted_class"]),
            "confidence": float(prediction["confidence"]),
            "probabilities": prediction["probabilities"],
            "model": prediction.get("model", "ResNet18")
        }), 200
    except Exception as exc:
        return jsonify({
            "success": False,
            "error": f"Inference processing error: {str(exc)}"
        }), 500


@app.errorhandler(413)
def request_entity_too_large(error):
    return jsonify({
        "success": False,
        "error": "Payload Too Large: image file exceeds maximum upload size."
    }), 413


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5001))
    print(f"Starting PoultryGuard CNN Inference Microservice on port {port}...")
    app.run(host="0.0.0.0", port=port, debug=False)
