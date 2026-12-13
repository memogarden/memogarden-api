"""
Gunicorn configuration for MemoGarden API production server.

This configuration is optimized for Raspberry Pi (limited CPU/memory).
For more powerful servers, you may increase worker count.

Environment Variables:
    MEMOGARDEN_WORKER_CLASS - Gunicorn worker class (default: gthread)
    MEMOGARDEN_WORKERS      - Number of worker processes (default: 1)
    MEMOGARDEN_THREADS      - Threads per gthread worker (default: 12)
    MEMOGARDEN_TIMEOUT      - Worker timeout in seconds (default: 30)
    MEMOGARDEN_BIND         - Bind address (default: 127.0.0.1:5000)
    MEMOGARDEN_PID_FILE     - PID file path (default: /var/run/memogarden/memogarden.pid)
    MEMOGARDEN_ACCESS_LOG   - Access log path (default: /var/log/memogarden/access.log)
    MEMOGARDEN_ERROR_LOG    - Error log path (default: /var/log/memogarden/error.log)
    MEMOGARDEN_LOG_LEVEL    - Log level (default: INFO)

See: https://docs.gunicorn.org/en/stable/settings.html
"""

import os
import multiprocessing

#=============================================================================
# Server Configuration
#=============================================================================

# Bind address(es) (environment override). MEMOGARDEN_BINDS takes a
# comma-separated list (e.g. legacy + platform-surface binds, client-platform
# spec §3.1); MEMOGARDEN_BIND is the single-address fallback.
# For production behind reverse proxy: 127.0.0.1:5000
# For direct access: 0.0.0.0:5000
# NOTE: binds ride this conf (not CLI --bind flags) — gunicorn's CLI -b
# REPLACES the conf-file bind (observed 2026-12-13 deploy: the legacy 8600
# bind silently vanished when a CLI --bind was added to the unit).
bind = [
    a.strip()
    for a in os.getenv(
        "MEMOGARDEN_BINDS", os.getenv("MEMOGARDEN_BIND", "127.0.0.1:5000")
    ).split(",")
    if a.strip()
]

# Worker timeout (seconds)
# MemoGarden operations can take time (cross-DB transactions, queries)
timeout = int(os.getenv("MEMOGARDEN_TIMEOUT", "30"))

# Keepalive timeout
keepalive = int(os.getenv("MEMOGARDEN_KEEPALIVE", "5"))

#=============================================================================
# Worker Configuration
#=============================================================================

# Worker type: 1 gthread worker gives concurrent request + SSE handling while
# keeping one RSS baseline (HACM Argon2id 1 GiB unlock spike stays inside the
# cgroup cap, process-local _KDF_LOCK and SSEManager stay intact, and SQLite
# WAL + Core.write_txn() / Soil.write_txn() handle concurrent threads safely).
# Rollback: MEMOGARDEN_WORKER_CLASS=sync.
worker_class = os.getenv("MEMOGARDEN_WORKER_CLASS", "gthread")

# Number of worker processes (keep at 1 unless HACM KDF lock, SSEManager,
# RotatingFileHandler, and cleanup_orphaned_runs are made multi-process safe)
workers = int(os.getenv("MEMOGARDEN_WORKERS", "1"))

# Threads per gthread worker (ignored by sync)
threads = int(os.getenv("MEMOGARDEN_THREADS", "12"))

# Maximum number of simultaneous requests per worker
# For sync workers, this is usually 1 (serialized requests)
# For gthread workers, this can be higher
worker_connections = int(os.getenv("MEMOGARDEN_WORKER_CONNECTIONS", "1000"))

# Maximum number of pending connections
backlog = int(os.getenv("MEMOGARDEN_BACKLOG", "2048"))

#=============================================================================
# Process Management
#=============================================================================

# Worker process name
proc_name = "memogarden"

# Daemon mode (false for systemd)
daemon = False

# PID file
# Appliance defaults target root-owned paths; user-session deployments
# override via environment (see scripts/install-user-service.sh).
pidfile = os.getenv("MEMOGARDEN_PID_FILE", "/var/run/memogarden/memogarden.pid")

# User and group to run as
# Commented out - systemd service handles this
# user = "memogarden"
# group = "memogarden"

# Umask
umask = 0o007

#=============================================================================
# Logging
#=============================================================================

# Log level
loglevel = os.getenv("MEMOGARDEN_LOG_LEVEL", "INFO")

# Access log
accesslog = os.getenv("MEMOGARDEN_ACCESS_LOG", "/var/log/memogarden/access.log")

# Error log
errorlog = os.getenv("MEMOGARDEN_ERROR_LOG", "/var/log/memogarden/error.log")

# Log format
access_log_format = '%(h)s %(l)s %(u)s %(t)s "%(r)s" %(s)s %(b)s "%(f)s" "%(a)s" %(D)s'

# Capture stdout/stderr
capture_output = True

#=============================================================================
# SSL/TLS (if terminating SSL at Gunicorn)
#=============================================================================

# Uncomment to enable SSL (provide valid paths)
# keyfile = "/path/to/ssl/key.pem"
# certfile = "/path/to/ssl/cert.pem"
# ssl_version = 3  # TLSv1.2

#=============================================================================
# Server Hooks
#=============================================================================

def on_starting(server):
    """Called just before the master process is initialized."""
    import logging
    logging.info("MemoGarden server starting...")

def on_reload(server):
    """Called when the master process reloads."""
    import logging
    logging.info("MemoGarden server reloading...")

def when_ready(server):
    """Called just after the server is started."""
    import logging
    logging.info(f"MemoGarden server ready. Listening on: {bind}")

def pre_fork(server, worker):
    """Called just before a worker is forked."""
    import logging
    logging.info(f"Worker forking (pid: {worker.pid})")

def post_fork(server, worker):
    """Called just after a worker has been forked."""
    import logging
    logging.info(f"Worker spawned (pid: {worker.pid})")

def pre_exec(server):
    """Called just before a new master process is forked."""
    import logging
    logging.info("Forked child, re-executing.")

def worker_int(worker):
    """Called just after a worker exited on SIGINT or SIGQUIT."""
    import logging
    logging.info(f"Worker received INT or QUIT signal (pid: {worker.pid})")

def worker_abort(worker):
    """Called when a worker receives the SIGABRT signal."""
    import faulthandler
    import logging
    import sys
    logging.error(f"Worker received SIGABRT signal (pid: {worker.pid})")
    # The worker is about to die on the arbiter's timeout — dump every
    # thread's stack so the freeze point is diagnosable from the error
    # log (watchdog murders were undiagnosable before this, 2026-11-20).
    try:
        logging.error("--- thread stacks at abort ---")
        faulthandler.dump_traceback(file=sys.stderr)
        logging.error("--- end thread stacks ---")
    except Exception:
        pass

def pre_request(worker, req):
    """Called just before a worker processes the request."""
    # You can add request preprocessing here
    pass

def post_request(worker, req, environ, resp):
    """Called after a worker processes the request."""
    # You can add request postprocessing here
    pass

def child_exit(server, worker):
    """Called just after a worker has been exited."""
    import logging
    logging.info(f"Worker exited (pid: {worker.pid})")

def worker_exit(server, worker):
    """Called just after a worker has been exited."""
    import logging
    logging.info(f"Worker exited (pid: {worker.pid})")

def nworkers_changed(server, new_value, old_value):
    """Called just after num_workers changed."""
    import logging
    logging.info(f"Worker count changed: {old_value} -> {new_value}")

#=============================================================================
# Graceful Shutdown
#=============================================================================

# Graceful timeout (seconds)
# Workers have this much time to finish handling existing requests
# before they are killed.
graceful_timeout = int(os.getenv("MEMOGARDEN_GRACEFUL_TIMEOUT", "10"))

#=============================================================================
# Security
#=============================================================================

# Limit request line size
limit_request_line = int(os.getenv("MEMOGARDEN_LIMIT_REQUEST_LINE", "4094"))

# Limit request fields
limit_request_fields = int(os.getenv("MEMOGARDEN_LIMIT_REQUEST_FIELDS", "100"))

# Limit request field size
limit_request_field_size = int(os.getenv("MEMOGARDEN_LIMIT_REQUEST_FIELD_SIZE", "8190"))

#=============================================================================
# Advanced Configuration
#=============================================================================

# Enable statsD metrics (optional)
# statsd_host = "localhost:8125"

# Enable Prometheus metrics (optional)
# statsd_prefix = "memogarden"

# Reload engine (auto-reload on file changes - development only!)
reload = False

# Sendfile (use OS sendfile for static files)
sendfile = True

# TCP nodelay
tcp_nodelay = True
