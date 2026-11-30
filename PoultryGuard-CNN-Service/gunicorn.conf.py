# PoultryGuard CNN Microservice — Gunicorn configuration
# This file is auto-detected by gunicorn when present in the working directory.

import os

# Network
bind = f"0.0.0.0:{os.environ.get('PORT', '5001')}"

# Workers: 1 worker with 2 threads to minimise RAM on Render.
# PyTorch ResNet-18 ~350MB; a second worker would double that.
workers = 1
threads = 2
worker_class = "gthread"

# Timeouts
# timeout: seconds a worker can be silent before being killed.
timeout = 300

# preload_app: MUST BE FALSE when using PyTorch with Gunicorn.
# PyTorch multithreading runtime (OpenMP/MKL) is NOT fork-safe.
# If PyTorch initializes in the master process and Gunicorn forks workers,
# the worker crashes with a segmentation fault on the first inference request,
# resulting in HTTP 502 Bad Gateway.
# With CPU-only PyTorch and preload_app=False, the single worker boots cleanly,
# loads ResNet-18 in ~1.5s in its own process, and handles inference safely.
preload_app = False

# Logging
accesslog = "-"   # stdout
errorlog = "-"    # stderr
loglevel = "info"

# Keep-alive: how long to wait for requests on a keep-alive connection.
keepalive = 5
