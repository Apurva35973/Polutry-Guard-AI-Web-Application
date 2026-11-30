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
# Set high because model loading (~30-90s on cold start) happens inside
# the worker process when preload=False.
timeout = 300

# preload_app: load the Flask app (and the CNN model) in the master process
# BEFORE forking workers. Benefits:
#   1. Workers inherit already-loaded weights via copy-on-write → less RAM.
#   2. Cold-start 502s disappear because Gunicorn does not time out workers
#      during model loading (the master loads, workers just fork).
preload_app = True

# Logging
accesslog = "-"   # stdout
errorlog = "-"    # stderr
loglevel = "info"

# Keep-alive: how long to wait for requests on a keep-alive connection.
keepalive = 5
