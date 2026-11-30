from __future__ import annotations

import torch
import torch.nn as nn
from torchvision.models import ResNet18_Weights, resnet18


def get_resnet18_model(num_classes: int = 3, pretrained: bool = False) -> nn.Module:
    """
    Instantiate ResNet18 with 3-class classification head matching trained checkpoint.
    """
    if pretrained:
        try:
            weights = ResNet18_Weights.IMAGENET1K_V1
            model = resnet18(weights=weights)
        except Exception:
            model = resnet18(weights=None)
    else:
        model = resnet18(weights=None)

    in_features = model.fc.in_features
    model.fc = nn.Linear(in_features, num_classes)
    return model
