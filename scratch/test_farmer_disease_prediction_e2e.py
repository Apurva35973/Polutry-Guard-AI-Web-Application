import io
import json
import os
import sys
import time
import unittest
from pathlib import Path
from PIL import Image

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "Backend"))
sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import load_dotenv
load_dotenv(PROJECT_ROOT / ".env")

from app import app
from utlis.db_utlis import executeQuery
from flask_jwt_extended import create_access_token
import threading
import importlib.util

class TestFarmerDiseasePredictionE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Start CNN Microservice on port 5001 in background thread
        cnn_app_path = PROJECT_ROOT / "PoultryGuard-CNN-Service" / "app.py"
        spec = importlib.util.spec_from_file_location("cnn_service_runner", str(cnn_app_path))
        cnn_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cnn_mod)
        cls.cnn_app = cnn_mod.app

        from werkzeug.serving import make_server
        cls.server = make_server("127.0.0.1", 5001, cls.cnn_app)
        cls.server_thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.server_thread.start()
        time.sleep(1.0)

        cls.client = app.test_client()

        # Find or create an active test farmer in PostgreSQL
        farmers = executeQuery("SELECT farmer_id, email, full_name FROM farmers LIMIT 1")
        if farmers:
            cls.farmer_id = farmers[0]["farmer_id"]
            cls.farmer_email = farmers[0]["email"]
        else:
            cls.farmer_id = 1
            cls.farmer_email = "farmer@test.com"

        with app.app_context():
            cls.token = create_access_token(
                identity=cls.farmer_email,
                additional_claims={"role": "Farmer", "farmer_id": cls.farmer_id}
            )

        # Create valid test image
        img = Image.new("RGB", (224, 224), color=(200, 100, 100))
        buf = io.BytesIO()
        img.save(buf, format="JPEG")
        cls.image_bytes = buf.getvalue()

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "server"):
            cls.server.shutdown()

    def test_01_disease_prediction_endpoint(self):
        """Test POST /farmer/disease-prediction with real JWT."""
        res = self.client.post(
            "/farmer/disease-prediction",
            data={"image": (io.BytesIO(self.image_bytes), "test_chicken.jpg")},
            content_type="multipart/form-data",
            headers={"Authorization": f"Bearer {self.token}"}
        )

        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertIn("status", data)
        self.assertIn("data", data)

        res_data = data["data"]
        # Verify required React response fields
        self.assertIn("image_id", res_data)
        self.assertIn("storage_path", res_data)
        self.assertIn("signed_url", res_data)
        self.assertIn("processing_status", res_data)
        self.assertIn("predicted_disease", res_data)
        self.assertIn("predicted_class", res_data)
        self.assertIn("confidence", res_data)
        self.assertIn("probabilities", res_data)
        self.assertIn("model", res_data)
        self.assertIn("risk_level", res_data)
        self.assertIn("disclaimer", res_data)

        self.assertEqual(res_data["processing_status"], "completed")
        self.assertEqual(res_data["model"], "ResNet18")

        print("Successfully verified E2E disease prediction response:")
        print(f"Predicted class: {res_data['predicted_class']}")
        print(f"Confidence: {res_data['confidence']}")
        print(f"Risk level: {res_data['risk_level']}")
        print(f"Signed URL generated: {bool(res_data['signed_url'])}")

        # Verify DB records
        img_rows = executeQuery(
            "SELECT * FROM poultry_images WHERE image_id=%s",
            (res_data["image_id"],)
        )
        self.assertTrue(bool(img_rows))
        self.assertEqual(img_rows[0]["processing_status"], "completed")
        self.assertEqual(img_rows[0]["predicted_class"], res_data["predicted_class"])

        # Clean up test rows
        pred_id = img_rows[0]["prediction_id"]
        if pred_id:
            executeQuery("DELETE FROM disease_prediction_details WHERE prediction_id=%s", (pred_id,))
            executeQuery("DELETE FROM disease_predictions WHERE prediction_id=%s", (pred_id,))
        executeQuery("DELETE FROM poultry_images WHERE image_id=%s", (res_data["image_id"],))


if __name__ == "__main__":
    unittest.main()
