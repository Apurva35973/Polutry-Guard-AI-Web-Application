# PoultryGuard CNN Inference Microservice

Dedicated, isolated microservice for 3-class Computer Vision poultry health screening (ResNet-18) decoupled from the primary Flask web backend.

## Architecture

- **Model**: ResNet-18 Transfer Learning Classifier (Trained on Fowlpox, Infectious Coryza, and Healthy poultry images).
- **Inference Mode**: CPU execution via PyTorch `torch.inference_mode()` with lazy/cached memory mapping.
- **Port**: Defaults to `5001` (or dynamic `$PORT` provided by Render / Heroku / Cloud Run).
- **Authentication**: Pre-shared server-to-server API key via `X-API-Key` or `Authorization: Bearer <key>`.

## Environment Variables

| Variable | Description | Default |
|---|---|---|
| `PORT` | Listening port | `5001` |
| `CNN_API_KEY` | Server-to-server secret API key | Optional (open if blank) |
| `MODEL_PATH` | Path to `.pth` checkpoint | `./model/best_resnet18_poultry_3class_v2.pth` |

## Endpoints

### 1. `GET /health`
Returns health and readiness status of the inference service and model state.

Response:
```json
{
  "status": "healthy",
  "service": "PoultryGuard-CNN-Inference",
  "model": "ResNet18",
  "model_loaded": true
}
```

### 2. `POST /predict`
Accepts multipart/form-data containing image file in `image` field.

Headers:
- `X-API-Key`: `<CNN_API_KEY>`

Response:
```json
{
  "success": true,
  "predicted_class": "Fowlpox",
  "predicted_disease": "Fowlpox",
  "confidence": 0.997424,
  "probabilities": {
    "Fowlpox": 0.997424,
    "Infectious Coryza": 0.002572,
    "Healthy": 0.000003
  },
  "model": "ResNet18"
}
```

## Running Locally

```bash
cd PoultryGuard-CNN-Service
python app.py
```

## Render Deployment

1. Create a new **Web Service** on Render.
2. Connect your Git repository.
3. Configure the service settings:
   - **Root Directory**: `PoultryGuard-CNN-Service`
   - **Environment**: `Python 3`
   - **Build Command**: `pip install -r requirements.txt`
   - **Start Command**: `gunicorn app:app --config gunicorn.conf.py`
4. Add Environment Variable:
   - `CNN_API_KEY`: `<generated_secret_token>`
5. In your main Flask backend settings on Render, set:
   - `CNN_INFERENCE_URL`: `https://<your-cnn-service>.onrender.com`
   - `CNN_API_KEY`: `<same_generated_secret_token>`
