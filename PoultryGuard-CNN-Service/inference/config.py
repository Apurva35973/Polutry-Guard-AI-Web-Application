from __future__ import annotations

import os
from pathlib import Path

# Paths
INFERENCE_DIR = Path(__file__).resolve().parent
SERVICE_ROOT = INFERENCE_DIR.parent
DEFAULT_MODEL_DIR = SERVICE_ROOT / "model"

env_model_path = os.getenv("MODEL_PATH")
if env_model_path and Path(env_model_path).exists():
    MODEL_PATH = Path(env_model_path)
elif (DEFAULT_MODEL_DIR / "best_resnet18_poultry_3class_v2.pth").exists():
    MODEL_PATH = DEFAULT_MODEL_DIR / "best_resnet18_poultry_3class_v2.pth"
else:
    MODEL_PATH = DEFAULT_MODEL_DIR / "best_resnet18_poultry_3class.pth"

CLASS_MAPPING_PATH = DEFAULT_MODEL_DIR / "class_mapping.json"

# Image and Preprocessing Config
IMAGE_SIZE = 224
RESIZE_SIZE = 256
NORMALIZE_MEAN = [0.485, 0.456, 0.406]
NORMALIZE_STD = [0.229, 0.224, 0.225]

# Canonical 3 classes for CNN ResNet18
CANONICAL_CNN_CLASSES = [
    "Fowlpox",
    "Infectious Coryza",
    "Healthy",
]

DEFAULT_CLASS_MAPPING = {
    "Fowlpox": 0,
    "Infectious Coryza": 1,
    "Healthy": 2,
}

RAW_INDEX_TO_CLASS = {
    0: "Fowlpox",
    1: "Infectious Coryza",
    2: "Healthy",
}
