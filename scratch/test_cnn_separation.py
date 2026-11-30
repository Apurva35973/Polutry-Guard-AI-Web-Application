import io
import json
import os
import sys
import time
import unittest
import importlib.util
from pathlib import Path
from PIL import Image

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "Backend"))
sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import load_dotenv
load_dotenv(PROJECT_ROOT / ".env")

# Explicitly load PoultryGuard-CNN-Service/app.py without namespace collisions
cnn_app_path = PROJECT_ROOT / "PoultryGuard-CNN-Service" / "app.py"
spec = importlib.util.spec_from_file_location("cnn_microservice_app", str(cnn_app_path))
cnn_module = importlib.util.module_from_spec(spec)
sys.modules["cnn_microservice_app"] = cnn_module
spec.loader.exec_module(cnn_module)
cnn_app = cnn_module.app

from services.cnn_client import predict_image_remotely, _build_multipart_payload
from Poultry_Guard_ML.environmental.inference.environmental_predictor import predict_environmental_disease


class TestCNNSeparation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cnn_client = cnn_app.test_client()
        cls.api_key = os.getenv("CNN_API_KEY", "pg_cnn_secret_key_prod_2026")

        # Create dummy valid test image (224x224 RGB JPEG)
        img = Image.new("RGB", (224, 224), color=(120, 150, 200))
        buf = io.BytesIO()
        img.save(buf, format="JPEG")
        cls.valid_image_bytes = buf.getvalue()

    def test_01_cnn_health_endpoint(self):
        """Verify GET /health on CNN service returns ready status."""
        res = self.cnn_client.get("/health")
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertEqual(data["status"], "healthy")
        self.assertEqual(data["service"], "PoultryGuard-CNN-Inference")
        self.assertEqual(data["model"], "ResNet18")
        self.assertTrue(data["model_loaded"])

    def test_02_cnn_predict_unauthorized(self):
        """Verify POST /predict rejects requests missing or with invalid API key."""
        res = self.cnn_client.post(
            "/predict",
            data={"image": (io.BytesIO(self.valid_image_bytes), "test.jpg")},
            content_type="multipart/form-data"
        )
        self.assertEqual(res.status_code, 401)
        data = res.get_json()
        self.assertFalse(data["success"])

        # Invalid key
        res2 = self.cnn_client.post(
            "/predict",
            data={"image": (io.BytesIO(self.valid_image_bytes), "test.jpg")},
            content_type="multipart/form-data",
            headers={"X-API-Key": "wrong-key"}
        )
        self.assertEqual(res2.status_code, 401)

    def test_03_cnn_predict_invalid_and_missing_image(self):
        """Verify validation of missing and corrupt image inputs."""
        # Missing image
        res = self.cnn_client.post(
            "/predict",
            headers={"X-API-Key": self.api_key}
        )
        self.assertEqual(res.status_code, 400)

        # Corrupted / invalid bytes
        res_bad = self.cnn_client.post(
            "/predict",
            data={"image": (io.BytesIO(b"not-an-image-at-all"), "bad.jpg")},
            content_type="multipart/form-data",
            headers={"X-API-Key": self.api_key}
        )
        self.assertEqual(res_bad.status_code, 400)
        self.assertIn("Invalid or corrupt image content", res_bad.get_json()["error"])

    def test_04_cnn_predict_valid_image(self):
        """Verify successful prediction with exact structured contract."""
        res = self.cnn_client.post(
            "/predict",
            data={"image": (io.BytesIO(self.valid_image_bytes), "test.jpg")},
            content_type="multipart/form-data",
            headers={"X-API-Key": self.api_key}
        )
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(data["success"])
        self.assertIn(data["predicted_class"], ["Fowlpox", "Infectious Coryza", "Healthy"])
        self.assertIsInstance(data["confidence"], float)
        self.assertGreaterEqual(data["confidence"], 0.0)
        self.assertLessEqual(data["confidence"], 1.0)
        self.assertIn("Fowlpox", data["probabilities"])
        self.assertIn("Infectious Coryza", data["probabilities"])
        self.assertIn("Healthy", data["probabilities"])
        self.assertEqual(data["model"], "ResNet18")

    def test_05_prediction_equivalence_with_local(self):
        """Verify microservice produces identical predictions to local predictor."""
        from Poultry_Guard_ML.cnn.inference.image_predictor import predict_image as local_predict
        
        # Local direct prediction (bypassing microservice url for this check)
        old_url = os.environ.get("CNN_INFERENCE_URL")
        try:
            os.environ["CNN_INFERENCE_URL"] = ""
            local_res = local_predict(self.valid_image_bytes)
        finally:
            if old_url:
                os.environ["CNN_INFERENCE_URL"] = old_url

        # Service prediction
        res = self.cnn_client.post(
            "/predict",
            data={"image": (io.BytesIO(self.valid_image_bytes), "test.jpg")},
            content_type="multipart/form-data",
            headers={"X-API-Key": self.api_key}
        )
        svc_res = res.get_json()

        self.assertEqual(svc_res["predicted_class"], local_res["predicted_class"])
        self.assertAlmostEqual(svc_res["confidence"], local_res["confidence"], places=4)
        for cls_name in ["Fowlpox", "Infectious Coryza", "Healthy"]:
            self.assertAlmostEqual(
                svc_res["probabilities"][cls_name],
                local_res["probabilities"][cls_name],
                places=4
            )

    def test_06_environmental_model_intact(self):
        """Verify Model 2 (Environmental disease prediction) remains functional in main backend."""
        env_input = {
            "temperature": 36.5,
            "humidity": 85.0,
            "ammonia": 32.0,
            "mortality_rate": 6.2,
            "egg_production": 60.0,
            "feed_intake": 95.0,
            "breed": "Broiler"
        }
        env_res = predict_environmental_disease(env_input)
        self.assertIn("predicted_class", env_res)
        self.assertIn("confidence", env_res)
        self.assertIn("probabilities", env_res)
        print("Environmental prediction verified:", env_res["predicted_class"], env_res["confidence"])

    def test_07_cnn_client_failure_handling(self):
        """Verify cnn_client returns safe error instead of crashing when service is unreachable."""
        old_url = os.environ.get("CNN_INFERENCE_URL")
        try:
            # Point to a dead port
            os.environ["CNN_INFERENCE_URL"] = "http://127.0.0.1:59999"
            ok, err = predict_image_remotely(self.valid_image_bytes, timeout=2)
            self.assertFalse(ok)
            self.assertIn("CNN Service unreachable", err)
        finally:
            if old_url:
                os.environ["CNN_INFERENCE_URL"] = old_url


if __name__ == "__main__":
    unittest.main()
