from __future__ import annotations

from torchvision import transforms
from inference.config import IMAGE_SIZE, NORMALIZE_MEAN, NORMALIZE_STD, RESIZE_SIZE


def get_inference_transform(image_size: int = IMAGE_SIZE) -> transforms.Compose:
    """Standard deterministic validation, test, and inference pipeline."""
    return transforms.Compose([
        transforms.Resize((RESIZE_SIZE, RESIZE_SIZE)),
        transforms.CenterCrop(image_size),
        transforms.ToTensor(),
        transforms.Normalize(mean=NORMALIZE_MEAN, std=NORMALIZE_STD),
    ])
