import os


def post_fork(server, worker):
    # Backend workers get recycled every ~400 requests (see entrypoint.sh),
    # so this can't be a one-time startup cost -- it needs to happen after
    # every fork, or the first synchronous reverse-geocode call on each
    # fresh worker (MAPS_ON_UPLOAD=true) would pay the ~1s offline K-D tree
    # build inline on a real upload request.
    # In a thread so the worker accepts requests (and answers probes) while the tree builds; the build is
    # lock-guarded, so a request arriving first just waits for it instead of building a second copy.
    import threading
    import maps_utils
    threading.Thread(target=maps_utils.prewarm_offline_geocoder, name='geocoder-prewarm', daemon=True).start()


def post_worker_init(worker):
    role = os.environ.get('APP_ROLE', 'core').strip().lower()
    if role in ('', 'core'):
        # Runs after the app is loaded, so atexit order puts the consumer's stop ahead of the write-behind drain.
        try:
            import app
            import core_lane
            core_lane.start(app)
        except Exception:
            worker.log.exception('Core lane consumer could not start')
        return
    if role != 'upload':
        return
    try:
        from upload_diagnostics import start_upload_throughput
        start_upload_throughput(worker.log, workers_per_replica=worker.cfg.workers)
    except Exception:
        worker.log.exception('Upload throughput reporter could not start')


def worker_exit(server, worker):
    if os.environ.get('APP_ROLE', 'core').strip().lower() != 'upload':
        return
    try:
        from upload_diagnostics import stop_upload_throughput
        stop_upload_throughput()
    except Exception:
        worker.log.exception('Upload throughput reporter could not stop')


def on_starting(server):
    # Liveness sidecar: a trivial stdlib-only HTTP server on its own port,
    # started once in the gunicorn MASTER process (on_starting runs before
    # any worker is forked, and only here -- never again per-worker) so it
    # stays up for as long as the master does, completely independent of
    # whether app workers are busy.
    #
    # 2026-10-01: added after a live ContainerBackOff crash loop on
    # microsvcpoc-dev traced to GUNICORN_WORKERS=1/THREADS=2 -- a slow
    # request (access-batch's Table Storage fallback) could occupy both of
    # the only worker's request threads, leaving nothing to answer Azure's
    # liveness probe ("connection refused" in system events) even though the
    # process itself was alive and would have recovered on its own. Pointing
    # the probe at this port instead means it keeps answering even when
    # every app thread is saturated -- it only goes down if the master
    # itself is actually dead, which is the one case a restart is the right
    # call. Deliberately has zero dependency on app.py/Flask/storage clients
    # so it can never be blocked by anything the app is doing.
    #
    # HEALTH_SIDECAR_PORT='' (empty) disables this -- e.g. for a local/dev
    # run where nothing probes it and an extra bound port is just noise.
    port_raw = os.environ.get('HEALTH_SIDECAR_PORT', '5001').strip()
    if not port_raw:
        return
    try:
        port = int(port_raw)
    except ValueError:
        return

    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class _HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 -- BaseHTTPRequestHandler's naming convention
            body = b'OK'
            self.send_response(200)
            self.send_header('Content-Type', 'text/plain')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):  # noqa: A002 -- stdlib's own signature
            pass  # Silence per-request access logs; this is probed every few seconds.

    try:
        httpd = ThreadingHTTPServer(('0.0.0.0', port), _HealthHandler)
    except OSError:
        server.log.exception('Health sidecar failed to bind port %s', port)
        return
    threading.Thread(target=httpd.serve_forever, name='health-sidecar', daemon=True).start()
    server.log.info('Health sidecar listening on 0.0.0.0:%s', port)
