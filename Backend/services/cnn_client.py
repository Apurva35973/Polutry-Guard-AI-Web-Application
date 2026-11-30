"""
Client for interacting with the dedicated PoultryGuard CNN Inference Microservice.
Decouples PyTorch neural network execution from the main Flask backend process.
"""
from __future__ import annotations

import http.client
import json
import logging
import os
import socket
import time
import urllib.request
import urllib.error
from typing import Any, Dict, Tuple

logger = logging.getLogger("cnn_client")


def _build_multipart_payload(image_bytes: bytes, filename: str, field_name: str = "image") -> Tuple[bytes, str]:
    """Constructs multipart/form-data body and Content-Type header using standard library."""
    import uuid
    boundary = f"----WebKitFormBoundary{uuid.uuid4().hex}"
    content_type = f"multipart/form-data; boundary={boundary}"

    clean_filename = os.path.basename(filename) or "image.jpg"
    mime = "image/jpeg"
    lower_fn = clean_filename.lower()
    if lower_fn.endswith(".png"):
        mime = "image/png"
    elif lower_fn.endswith(".webp"):
        mime = "image/webp"

    body = bytearray()
    body.extend(f"--{boundary}\r\n".encode("utf-8"))
    body.extend(
        f'Content-Disposition: form-data; name="{field_name}"; filename="{clean_filename}"\r\n'.encode("utf-8")
    )
    body.extend(f"Content-Type: {mime}\r\n\r\n".encode("utf-8"))
    body.extend(image_bytes)
    body.extend(f"\r\n--{boundary}--\r\n".encode("utf-8"))

    return bytes(body), content_type


def predict_image_remotely(
    image_bytes: bytes,
    original_filename: str = "poultry.jpg",
    timeout: int | None = None,
    retries: int | None = None,
) -> Tuple[bool, Dict[str, Any] | str]:
    """
    Dispatches image bytes to the independent CNN inference microservice.

    Features:
    - Configurable timeout (defaults to CNN_TIMEOUT env var or 60s) to accommodate Render cold-starts.
    - Automatic retry on cold-start symptoms (HTTP 502/503/504 or initial timeout).
    - Safe error reporting without leaking secret keys.

    Returns:
        (True, prediction_dict) on success, or (False, error_message) on failure.
    """
    base_url = os.getenv("CNN_INFERENCE_URL", "").strip().rstrip("/")
    if base_url and not base_url.startswith(("http://", "https://")):
        base_url = f"https://{base_url}"
    api_key = os.getenv("CNN_API_KEY", "").strip()

    # Determine effective timeout: explicit arg > env var > 60 seconds
    if timeout is None:
        try:
            effective_timeout = int(os.getenv("CNN_TIMEOUT", "60"))
        except (ValueError, TypeError):
            effective_timeout = 60
    else:
        effective_timeout = timeout

    # Default retries: 1 retry if timeout >= 10s (production), 0 if unit test with small timeout
    if retries is None:
        try:
            env_retries = int(os.getenv("CNN_MAX_RETRIES", "1"))
        except (ValueError, TypeError):
            env_retries = 1
        effective_retries = env_retries if effective_timeout >= 10 else 0
    else:
        effective_retries = retries

    # If CNN_INFERENCE_URL is not configured, check for local dev fallback
    if not base_url:
        logger.warning("CNN_INFERENCE_URL is not set. Checking local inference fallback...")
        try:
            from Poultry_Guard_ML.cnn.inference.image_predictor import predict_image
            res = predict_image(image_bytes)
            return True, res
        except Exception as exc:
            return False, f"CNN service URL is not configured and local inference failed: {str(exc)}"

    endpoint = f"{base_url}/predict"
    body, content_type = _build_multipart_payload(image_bytes, original_filename)

    headers = {
        "Content-Type": content_type,
        "Content-Length": str(len(body)),
        "User-Agent": "PoultryGuard-Backend/1.0",
    }
    if api_key:
        headers["X-API-Key"] = api_key

    attempts_left = effective_retries + 1
    last_error_msg = "Unknown error"

    while attempts_left > 0:
        attempts_left -= 1
        try:
            req = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=effective_timeout) as response:
                status_code = response.getcode()
                response_data = response.read().decode("utf-8")
                payload = json.loads(response_data)

                if status_code == 200 and payload.get("success"):
                    return True, {
                        "predicted_class": payload.get("predicted_class"),
                        "predicted_disease": payload.get("predicted_disease", payload.get("predicted_class")),
                        "confidence": float(payload.get("confidence", 0.0)),
                        "probabilities": payload.get("probabilities", {}),
                        "model": payload.get("model", "ResNet18")
                    }
                else:
                    err_msg = payload.get("error", f"CNN service returned status {status_code}")
                    return False, err_msg

        except urllib.error.HTTPError as http_err:
            try:
                err_body = http_err.read().decode("utf-8")
                err_json = json.loads(err_body)
                err_msg = err_json.get("error", str(http_err))
            except Exception:
                err_msg = f"HTTP {http_err.code}: {http_err.reason}"

            # If Render is returning cold-start 502/503/504 and we have retries left, wait and retry
            if http_err.code in (502, 503, 504) and attempts_left > 0:
                logger.warning(
                    f"CNN Microservice returned {http_err.code} (likely cold-starting). "
                    f"Retrying in 3s... ({attempts_left} retries left)"
                )
                time.sleep(3)
                continue

            logger.error(f"CNN Microservice HTTP error from {endpoint}: {err_msg}")
            return False, f"CNN Service error: {err_msg}"

        except urllib.error.URLError as url_err:
            reason = url_err.reason
            # Distinguish connection timeout inside URLError
            if isinstance(reason, (socket.timeout, TimeoutError)) or "timed out" in str(reason).lower():
                if attempts_left > 0:
                    logger.warning(
                        f"CNN Microservice request to {endpoint} timed out. "
                        f"Retrying in 2s... ({attempts_left} retries left)"
                    )
                    time.sleep(2)
                    continue
                last_error_msg = f"CNN Service unreachable: request to {endpoint} timed out after {effective_timeout}s. If the service is waking up, please retry in a few seconds."
                logger.error(f"CNN Microservice connection timed out ({endpoint}): {reason}")
                return False, last_error_msg

            logger.error(f"CNN Microservice connection failed ({endpoint}): {reason}")
            return False, f"CNN Service unreachable: {reason}"

        except (TimeoutError, socket.timeout) as tout_err:
            if attempts_left > 0:
                logger.warning(
                    f"CNN Microservice request to {endpoint} timed out. "
                    f"Retrying in 2s... ({attempts_left} retries left)"
                )
                time.sleep(2)
                continue
            last_error_msg = f"CNN inference request timed out after {effective_timeout}s. If the service is waking up, please retry in a few seconds."
            logger.error(f"CNN Microservice request to {endpoint} timed out after {effective_timeout}s")
            return False, last_error_msg

        except Exception as exc:
            logger.error(f"Unexpected error calling CNN service at {endpoint}: {exc}")
            return False, f"Inference service error: {str(exc)}"

    return False, last_error_msg
