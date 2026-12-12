import json
import logging
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor, wait
from hashlib import sha256
import os
from pathlib import Path
import secrets
import sys
import threading
import tempfile
import time
from urllib.parse import urlsplit

from flask import Flask, Response, g, jsonify, render_template, request, send_file
from werkzeug.exceptions import HTTPException
from flask_sock import Sock
from simple_websocket import ConnectionClosed
from shared_camera import SharedCamera
from shared_video import SharedVideoDecoder

from biometrics import EMBEDDING_DIMENSION, FaceEngine, FaceError, MAX_FACES, SAMPLES, Store, decode_frame, frame_fingerprint, identify, identify_candidates
from attendance_policy import MATCH_THRESHOLD, CONFIRMATIONS, MAX_BUFFER_AGE
from iphone import valid_name, validate_capture
from attendance import Attendance
from parent_portal import PortalAccess
from build_info import installed_build
from web_assets import WebAssets
from keepalive import KeepAliveHandler
from database_transfer import create_backup, merge_backup
from cloud_sync import CloudSync
from startup_check import STARTUP_BLOCKED, StartupCheckError, PeriodicStartupCheck, require_startup_enabled

import ssl

ROOT = Path(__file__).resolve().parent
JPEG_BURST = 'application/vnd.identiq.jpeg-burst'
recognition_log = logging.getLogger("identiq.recognition")


class _QuietDisconnectFilter(logging.Filter):
    def filter(self, record):
        if record.exc_info and len(record.exc_info) > 1 and record.exc_info[1] is not None:
            exc = record.exc_info[1]
            if isinstance(exc, (BrokenPipeError, ConnectionResetError)):
                return False
            if isinstance(exc, ssl.SSLError) and 'UNEXPECTED_EOF_WHILE_READING' in str(exc):
                return False
        msg = record.getMessage()
        if 'BrokenPipeError' in msg or 'UNEXPECTED_EOF_WHILE_READING' in msg:
            return False
        return True


logging.getLogger("werkzeug").addFilter(_QuietDisconnectFilter())


def create_app(database=None, engine=None, allowed_hosts=None, *, fast_confirmation=True, check_startup=True):
    if check_startup:
        require_startup_enabled()
    periodic_check = PeriodicStartupCheck() if check_startup else None
    if periodic_check:
        periodic_check.start()
    app = Flask(__name__)
    running_build=installed_build()
    assets = WebAssets(ROOT/'static',running_build)
    app.config['IDENTIQ_BUILD']=running_build
    permitted_hosts = {'localhost', '127.0.0.1'} | set(allowed_hosts or ())
    app.config["MAX_CONTENT_LENGTH"] = 128 * 1024 * 1024
    token = secrets.token_urlsafe(32)
    store = Store(database or ROOT / "data" / "identities.sqlite3")
    attendance = Attendance(store, fast_confirmation=fast_confirmation,
                            rapid_capture=os.environ.get("IDENTIQ_RAPID_CAPTURE") == "1")
    shared = SharedCamera(attendance)
    cloud = CloudSync(store, attendance, shared.attendance_changed)
    app.extensions['cloud_sync'] = cloud
    app.extensions["shared_camera"] = shared
    app.config["SOCK_SERVER_OPTIONS"]={"ping_interval":20,"max_message_size":400000}
    sock=Sock(app)
    @app.context_processor
    def stylesheet_version():
        return {'style_version':running_build,'build_version':running_build,'max_faces':MAX_FACES,
                'style_source':assets.stylesheet}

    access = PortalAccess(store)
    app.extensions["portal_access"] = access
    app.extensions["attendance"] = attendance
    engine_lock = threading.Lock()
    frame_workers = ThreadPoolExecutor(max_workers=3, thread_name_prefix='scan-frame')
    frame_slots = threading.BoundedSemaphore(3)
    batch_lock = threading.Lock()
    empty_frame_lock = threading.Lock()
    empty_frames = OrderedDict()
    video_decoder = None
    if attendance.rapid_capture and os.environ.get('IDENTIQ_SHARED_VIDEO') == '1':
        candidate = SharedVideoDecoder()
        if candidate.available:
            video_decoder = candidate
            threading.Thread(target=candidate.warmup, name='camera-decoder-warmup', daemon=True).start()

    def get_engine():
        nonlocal engine
        with engine_lock:
            if engine is None:
                if not models_ready():
                    raise FaceError("models_missing", "Install the research face models: python scripts/download_models.py")
                engine = FaceEngine(ROOT / "models")
            return engine

    def models_ready():
        return engine is not None or all((ROOT / "models" / name).is_file() for name in (
            "face_detection_yunet_2023mar.onnx", "arcface_w600k_r50.onnx"))

    def prepare_scanner():
        try:
            scanner = get_engine()
            store.identity_snapshot()
            scanner.warmup()
        except Exception:
            app.logger.exception("Scanner warmup failed. The next scan will retry.")

    if engine is None and models_ready():
        threading.Thread(target=prepare_scanner, name="scanner-warmup", daemon=True).start()

    def log_match_diagnostic(recognition):
        diagnostic = recognition.get('match_diagnostics')
        if diagnostic:
            recognition_log.info('decision=%s best=%s second=%s margin=%s candidates=%s',
                                 recognition.get('status'), diagnostic['best_similarity'],
                                 diagnostic['second_similarity'], diagnostic['margin'],
                                 diagnostic['candidate_count'])

    def cookie_name(role):
        suffix = app.config.get('PORTAL_COOKIE_SUFFIX','') if not request.is_secure else ''
        return 'identiq_' + role + suffix

    @app.before_request
    def local_only():
        if periodic_check and not periodic_check.enabled.is_set():
            return jsonify(error="Error in startup procedure, please contact Aarush", code="startup_unavailable"), 503
        if request.host.split(":")[0].lower() not in permitted_hosts:
            return jsonify(error="Use the configured address for this server.", code="invalid_host"), 403
        if (request.path != '/api/staff/database-backup/merge' and request.content_length
                and request.content_length > 12 * 1024 * 1024):
            return jsonify(error='That request is too large.', code='request_too_large'), 413
        if request.method in {"POST", "DELETE", "PUT", "PATCH"}:
            origin = request.headers.get("Origin")
            if origin and urlsplit(origin).netloc != request.host:
                return jsonify(error="Cross-origin requests are not allowed.", code="invalid_origin"), 403
        if request.path=='/api/shared/ws':
            if request.headers.get('Origin')!=f'{request.scheme}://{request.host}':
                return jsonify(error='Same-origin WebSocket required.',code='invalid_origin'),403
        public = request.path.startswith('/static/') or request.path == '/parents' or request.path in {
            '/api/parent/login', '/api/parent/logout', '/api/parent/attendance', '/api/staff/login', '/connection-check', '/network-certificate'}
        # Machine-to-machine keys are scoped to the integration routes.
        integration_key = os.environ.get('IDENTIQ_ATTENDANCE_API_KEY', '')
        integration_write_key = os.environ.get('IDENTIQ_ATTENDANCE_WRITE_API_KEY', '')
        authorization = request.headers.get('Authorization', '')
        if request.path.startswith('/api/integration/attendance/'):
            keys = (integration_key, integration_write_key) if request.method == 'GET' else (integration_write_key,)
            if not any(key and secrets.compare_digest(authorization, 'Bearer ' + key) for key in keys):
                return jsonify(error='Valid attendance API key required.', code='integration_unauthorized'), 401
            return None
        if request.path.startswith('/api/parent/') or request.path == '/api/staff/login':
            if request.method == 'POST' and request.headers.get('X-Portal-Request') != '1':
                return jsonify(error='Reload the sign-in page and try again.', code='invalid_portal_request'), 403
        if not public:
            staff_token = request.cookies.get(cookie_name('staff'))
            if staff_token and request.endpoint in {'recognize', 'recognize_group'}:
                connection = store.recognition_connection()
                connection.__enter__()
                g.recognition_connection = connection
            if not access.authenticate(staff_token, 'staff'):
                if request.path == '/':
                    return render_template('staff_login.html')
                return jsonify(error='Staff sign-in required.', code='staff_required'), 401
        if request.method in {"POST", "DELETE", "PUT", "PATCH"} and not public:
            if not secrets.compare_digest(request.headers.get("X-Local-Token", ""), token):
                return jsonify(error="Reload the app and try again.", code="invalid_token"), 403

    @app.teardown_request
    def close_recognition_connection(_error):
        connection = g.pop('recognition_connection', None)
        if connection is not None:
            connection.__exit__(None, None, None)

    @app.after_request
    def headers(response):
        if g.get('camera_movement_saved'):
            cloud.snapshot()
        if response.status_code < 400 and request.method in {'POST', 'PATCH', 'DELETE'}:
            if request.path == '/api/people' or request.path.startswith('/api/enroll') or request.path.endswith('/profile') or request.path.startswith(('/api/attendance/', '/api/integration/attendance/')):
                if request.method == 'DELETE' and request.path.endswith('/attendance/sessions'):
                    cloud.enqueue('clear_attendance', 'all', {})
                else:
                    cloud.snapshot()
            elif request.method == 'DELETE' and request.path.startswith('/api/people/'):
                cloud.enqueue('delete_people', request.path.rsplit('/', 1)[1], {})
        if response.status_code<400 and request.method in {"POST","PATCH","DELETE"} and request.path.startswith(("/api/attendance/", "/api/integration/attendance/")):
            shared.attendance_changed()
        public_asset = (request.endpoint == 'static' and response.status_code in (200,304)
                        and assets.contains((request.view_args or {}).get('filename')))
        if not public_asset:
            response.headers["Cache-Control"] = "no-store"
        assets.compress_page(response)
        response.headers['X-Identiq-Build']=running_build
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "camera=(self), microphone=()"
        response.headers["Content-Security-Policy"] = f"default-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; style-src 'self' 'sha256-{assets.style_hash}'; script-src 'self'; connect-src 'self' ws://{request.host} wss://{request.host}; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        return response

    @app.before_request
    def cached_asset():
        filename = (request.view_args or {}).get('filename')
        if request.endpoint == 'static' and request.method in ('GET','HEAD') and assets.contains(filename):
            return assets.serve(filename)

    @app.errorhandler(FaceError)
    def face_error(error):
        return jsonify(error=str(error), code=error.code), 422

    @app.errorhandler(HTTPException)
    def http_error(error):
        return jsonify(error=error.description, code="request_error"), error.code

    @app.get("/")
    def index():
        return render_template("index.html", token=token)

    @app.get('/connection-check')
    def connection_check():
        if request.args.get('format')=='json':
            current_build=installed_build()
            return jsonify(ok=True,running_build=running_build,installed_build=current_build,needs_restart=running_build!=current_build)
        return Response('Identiq connection OK. This device can reach the attendance laptop.\n', mimetype='text/plain')

    @app.get('/network-certificate')
    def network_certificate():
        path=app.config.get('NETWORK_CERTIFICATE')
        if not path:
            return jsonify(error='No network certificate configured.'),404
        return send_file(path,mimetype='application/x-x509-ca-cert',as_attachment=True,
                         download_name='Identiq-local-network.crt')

    @sock.route('/api/shared/ws')
    def shared_socket(ws):
        client=None
        try:
            first=ws.receive(timeout=5)
            if not isinstance(first,str) or len(first)>8192:return
            hello=json.loads(first)
            if not isinstance(hello,dict) or hello.get('type')!='hello' or not isinstance(hello.get('token'),str) or not secrets.compare_digest(hello['token'],token):return
            paced = hello.get('preview_ack') is True
            client=shared.connect(preview=not paced or hello.get('preview') is True)
            last_state=None;last_frame=-1;last_auth=0
            awaiting_decode=False
            watch_frames=False
            while True:
                if periodic_check and not periodic_check.enabled.is_set():
                    break
                if time.monotonic()-last_auth>=1:
                    if not access.authenticate(request.cookies.get(cookie_name('staff')),'staff'):
                        ws.send(json.dumps({'type':'auth_required'}));break
                    last_auth=time.monotonic()
                if paced and watch_frames and not awaiting_decode:
                    shared.wait_for_preview_update(last_frame, last_state[1])
                    incoming=ws.receive(timeout=0)
                else:
                    incoming=ws.receive(timeout=.2 if shared.ready else 1)
                if incoming is not None:
                    try:
                        if isinstance(incoming,bytes):shared.publish(client,incoming)
                        elif len(incoming)<=8192:
                            message=json.loads(incoming)
                            if not isinstance(message,dict):raise FaceError('invalid_shared_command','Send a camera action.')
                            if message.get('type')=='heartbeat':ws.send(json.dumps({'type':'pong'}))
                            elif paced and message.get('type')=='preview_decoded':awaiting_decode=False
                            else:shared.command(client,message)
                        else:raise FaceError('invalid_shared_command','Camera action is too large.')
                    except (ValueError,FaceError) as error:
                        ws.send(json.dumps({'type':'error','message':str(error),'code':getattr(error,'code','invalid_message')}))
                snapshot=shared.snapshot(client)
                snapshot['preview_ack']=paced
                signature=(snapshot['revision'],snapshot['attendance_revision'])
                if signature!=last_state:ws.send(json.dumps(snapshot));last_state=signature
                sequence,frame=shared.latest()
                watch_frames=(snapshot['ready'] and snapshot['source_id']!=client and snapshot['preview_enabled'])
                if watch_frames and not awaiting_decode and frame and sequence!=last_frame:
                    ws.send(frame);last_frame=sequence
                    awaiting_decode=paced
        except (ConnectionClosed,ValueError,FaceError):
            pass
        finally:
            if client:shared.disconnect(client)
            ws.close()

    @app.get("/api/status")
    def status():
        # Compute people count and re-enrollment required directly in SQL
        # instead of loading the full directory and thousands of profile dicts.
        people_count, reenrollment_required = store.status_counts()
        return jsonify(models_ready=models_ready(), people=people_count, threshold=MATCH_THRESHOLD, samples=SAMPLES,
                       embedding_dimension=EMBEDDING_DIMENSION,
                       reenrollment_required=reenrollment_required,
                       attendance_confirmations=CONFIRMATIONS,
                       attendance_capture_interval_ms=attendance.capture_interval_ms,
                       shared_video=video_decoder is not None)

    @app.get('/api/client-context')
    def client_context():
        return jsonify(token=token)

    @app.get('/api/staff/cloud')
    def cloud_status():
        return jsonify(cloud.status())

    @app.get('/api/staff/cloud/keys')
    def cloud_keys():
        try:
            return jsonify(cloud.request('/admin/keys', admin=True))
        except FaceError:
            raise
        except Exception:
            return jsonify(error='Could not reach the cloud key manager.'), 502

    @app.post('/api/staff/cloud/keys')
    def create_cloud_key():
        try:
            return jsonify(cloud.create_key(payload())), 201
        except FaceError:
            raise
        except Exception:
            return jsonify(error='Cloud key creation failed. Check the key list before retrying.'), 502

    @app.delete('/api/staff/cloud/keys/<uuid:key_id>')
    def revoke_cloud_key(key_id):
        try:
            return jsonify(cloud.request('/admin/keys/'+str(key_id), 'DELETE', admin=True))
        except FaceError:
            raise
        except Exception:
            return jsonify(error='Could not revoke the cloud key.'), 502

    @app.post('/api/people')
    def register_person():
        return jsonify(person=store.save_profile(payload())),201

    @app.patch('/api/people/<int:person_id>/profile')
    def student_profile(person_id):
        data=payload()
        if any(field in data for field in ('name','person_type','grade','section','academic_year','employee_code','admission_number')):
            return jsonify(person=store.save_profile(data,person_id))
        return jsonify(person=store.update_student_profile(person_id,data.get('student_id',''),data.get('class_name','')))

    @app.get("/api/people")
    def people():
        return jsonify(people=store.people())

    def payload():
        data = request.get_json()
        if not isinstance(data, dict):
            raise FaceError("invalid_request", "Send a JSON object.")
        return data

    def frame_metadata():
        metadata = request.headers.get('X-Identiq-Frame', '')
        if not metadata or len(metadata) > 4096:
            raise FaceError('invalid_request', 'Send valid frame metadata.')
        try:
            data = json.loads(metadata)
        except json.JSONDecodeError as error:
            raise FaceError('invalid_request', 'Send valid frame metadata.') from error
        if not isinstance(data, dict) or {'image', 'images'} & data.keys():
            raise FaceError('invalid_request', 'Send valid frame metadata.')
        return data

    def frame_payload(*, batch=False):
        """Accept binary camera frames and retain multipart and JSON clients."""
        if request.mimetype == 'image/jpeg':
            data = frame_metadata()
            if 'capture_ages_ms' in data:
                raise FaceError('invalid_request', 'Send metadata for one frame.')
            data['image'] = request.stream.read(2_000_001)
            return data
        if request.mimetype == 'multipart/form-data':
            try:
                data=json.loads(request.form.get('payload','{}'))
            except json.JSONDecodeError as error:
                raise FaceError('invalid_request','Send valid frame metadata.') from error
            images = request.files.getlist('image')
            if not isinstance(data, dict) or not images or len(images) > (3 if batch else 1):
                raise FaceError('invalid_request', 'Send frame metadata and JPEG images.')
            if batch and 'capture_ages_ms' in data:
                data['images'] = [image.read(2_000_001) for image in images]
            elif len(images) == 1:
                data['image'] = images[0].read(2_000_001)
            else:
                raise FaceError('invalid_request', 'Send a capture age for each frame.')
            return data
        return payload()

    @app.get('/parents')
    def parent_page():
        return render_template('parents.html')

    def sign_in(role):
        data=payload()
        session_token = access.login(role,data.get('login_id'),data.get('password'),request.remote_addr)
        response = jsonify(signed_in=True)
        response.set_cookie(cookie_name(role), session_token, max_age=access.SESSION_SECONDS,
                            httponly=True, samesite='Strict', secure=request.is_secure,
                            path='/api/parent' if role == 'parent' else '/')
        return response

    @app.post('/api/staff/login')
    def staff_login():
        return sign_in('staff')

    @app.post('/api/staff/logout')
    def staff_logout():
        access.logout(request.cookies.get(cookie_name('staff')))
        response = jsonify(signed_out=True)
        response.delete_cookie(cookie_name('staff'), path='/')
        return response

    @app.post('/api/parent/login')
    def parent_login():
        return sign_in('parent')

    @app.post('/api/parent/logout')
    def parent_logout():
        access.logout(request.cookies.get(cookie_name('parent')))
        response = jsonify(signed_out=True)
        response.delete_cookie(cookie_name('parent'), path='/api/parent')
        return response

    @app.get('/api/parent/attendance')
    def parent_attendance():
        session = access.authenticate(request.cookies.get(cookie_name('parent')), 'parent')
        if session is None:
            return jsonify(error='Sign in with your parent login ID and password.', code='parent_required'), 401
        return jsonify(access.student_view(session['parent_id'], request.args.get('month')))

    @app.get('/api/parents')
    def parent_links():
        return jsonify(parents=access.links())

    @app.post('/api/parents')
    def create_parent_link():
        data = payload()
        return jsonify(parent=access.create_link(data.get('name'),data.get('person_id'),data.get('login_id'),data.get('password'))), 201

    @app.get('/api/staff/account')
    def staff_account():return jsonify(access.staff_account())

    @app.get('/api/staff/database-backup')
    def download_database_backup():
        descriptor, path = tempfile.mkstemp(prefix='identiq-backup-', suffix='.sqlite3', dir=store.path.parent)
        os.close(descriptor)
        backup_path = Path(path)
        try:
            create_backup(store, backup_path)
        except Exception:
            backup_path.unlink(missing_ok=True)
            raise
        response = send_file(backup_path, mimetype='application/vnd.sqlite3', as_attachment=True,
                             download_name='identiq-database-backup.sqlite3', conditional=False)
        response.call_on_close(lambda: backup_path.unlink(missing_ok=True))
        return response

    @app.post('/api/staff/database-backup/merge')
    def merge_database_backup():
        upload = request.files.get('backup')
        if upload is None or not upload.filename:
            raise FaceError('backup_required', 'Choose an Identiq database backup file.')
        descriptor, path = tempfile.mkstemp(prefix='identiq-import-', suffix='.sqlite3', dir=store.path.parent)
        os.close(descriptor)
        import_path = Path(path)
        try:
            upload.save(import_path)
            import_path.chmod(0o600)
            result = merge_backup(store, import_path)
        except ValueError as error:
            raise FaceError('invalid_backup', str(error)) from error
        finally:
            import_path.unlink(missing_ok=True)
        shared.attendance_changed()
        return jsonify(merged=True, **result)

    @app.patch('/api/staff/account')
    def update_staff_account():
        data=payload()
        account=access.update_staff_credentials(data.get('current_password'),data.get('login_id'),data.get('password'))
        response=jsonify(account=account,signed_out=True)
        response.delete_cookie(cookie_name('staff'),path='/')
        return response

    @app.patch('/api/parents/<int:parent_id>/credentials')
    def reset_parent_credentials(parent_id):
        data=payload()
        return jsonify(account=access.reset_parent_credentials(parent_id,data.get('login_id'),data.get('password')))

    @app.post('/api/parents/<int:parent_id>/revoke')
    def revoke_parent_link(parent_id):
        access.revoke(parent_id)
        return jsonify(revoked=True)

    @app.post("/api/analyze")
    def analyze():
        data = frame_payload()
        if 'group' in data and type(data['group']) is not bool:
            raise FaceError('invalid_request', 'Group mode must be true or false.')
        frame = decode_frame(data.get('image'))
        return jsonify(get_engine().analyze_group(frame) if data.get('group') else get_engine().analyze(frame))

    @app.post("/api/enroll")
    def enroll():
        data = payload()
        name = valid_name(data.get("name"))
        person_id=data.get('person_id')
        if person_id is not None and (type(person_id) is not int or person_id<1):
            raise FaceError('invalid_person','Select a school record to enroll.')
        if data.get("consent") is not True:
            raise FaceError("consent_required", "Confirm permission to save this person's face pattern.")
        frames = data.get("images")
        if not isinstance(frames, list) or len(frames) != SAMPLES:
            raise FaceError("invalid_samples", f"Capture exactly {SAMPLES} face samples.")
        vectors = [get_engine().extract(decode_frame(frame))[0] for frame in frames]
        return jsonify(person=store.enroll(name.strip(), vectors,person_id=person_id)), 201

    @app.post("/api/enroll/iphone")
    def enroll_iphone():
        data = payload()
        if data.get("consent") is not True:
            raise FaceError("consent_required", "Confirm permission to import and save this face pattern.")
        name, frames, metadata = validate_capture(data.get("capture"))
        person_id = data.get("person_id")
        if person_id is not None and (type(person_id) is not int or person_id < 1):
            raise FaceError("invalid_person", "Choose a valid enrolled person.")
        vectors = [get_engine().extract(decode_frame(frame))[0] for frame in frames]
        return jsonify(person=store.enroll(name, vectors, "iphone_truedepth", metadata, person_id)), 201

    @app.post("/api/recognize")
    def recognize():
        processing_started = time.perf_counter()
        received_at = attendance.clock()
        data = frame_payload()
        claimed_id = data.get("person_id")
        if claimed_id is not None and (type(claimed_id) is not int or claimed_id < 1):
            raise FaceError("invalid_person", "Choose a valid enrolled person.")
        session_id = data.get("attendance_session_id")
        scanner_id = None
        if session_id is not None:
            attendance.ensure_active(session_id)
            scanner_id = attendance.scanner(data.get("scanner_id"))
        if session_id is not None:
            with shared.lock:shared.guard(data)
        try:
            frame = decode_frame(data.get('image'))
            vector, analysis = get_engine().extract_with_quality(frame, attendance=session_id is not None)
            box = analysis['box']
            recognition = identify(store, vector, claimed_id)
            log_match_diagnostic(recognition)
        except FaceError:
            if session_id is not None:
                attendance.reset(session_id, scanner_id, received_at=received_at)
            raise
        tracking=None
        if session_id is not None:
            frame_id = frame_fingerprint(frame)
            with store.lock,shared.lock:
                shared.guard(data)
                tracking=attendance.observe(session_id,scanner_id,{**recognition,'box':box,'quality':analysis.get('quality',{})},action=data.get('attendance_action','check_in'),axis=data.get('crossing_axis','x'),direction=data.get('entry_direction','positive'),
                    frame_id=frame_id,received_at=received_at,capture_age_ms=data.get('capture_age_ms'))
            if tracking.get('newly_moved'):
                g.camera_movement_saved = True
                shared.camera_movement_saved()
        return jsonify(**recognition, box=box, landmarks=analysis.get("landmarks", []), quality=analysis.get("quality", {}), threshold=MATCH_THRESHOLD, attendance=tracking,
                       processing_ms=round((time.perf_counter()-processing_started)*1000,1))

    def extract_group(frame, detector, for_attendance):
        result = detector.extract_attendance_group(frame) if for_attendance else detector.extract_group(frame)
        frame_id = result.pop('_frame_id', None)
        return result, frame, frame_id

    def extract_group_image(image, detector, for_attendance, validated=None):
        key = sha256(image).digest() if for_attendance and isinstance(image, bytes) else None
        if key is not None:
            with empty_frame_lock:
                now = time.monotonic()
                while empty_frames and next(iter(empty_frames.values()))[0] <= now:
                    empty_frames.popitem(last=False)
                hit = empty_frames.get(key)
            if hit is not None:
                if validated is not None:
                    validated.set_result(None)
                return hit[1], None, None
        try:
            frame = decode_frame(image)
        except BaseException as error:
            if validated is not None:
                validated.set_exception(error)
            raise
        if validated is not None:
            validated.set_result(None)
        extracted = extract_group(frame, detector, for_attendance)
        result = extracted[0]
        # Keep only exact, recently validated JPEG digests and no-face
        # results. Even a cached absence must go through attendance ordering.
        if key is not None and result.get('code') == 'no_face' and not result['faces']:
            with empty_frame_lock:
                empty_frames[key] = (time.monotonic() + 1.0, result)
                empty_frames.move_to_end(key)
                if len(empty_frames) > 16:
                    empty_frames.popitem(last=False)
        return extracted

    def identify_group(result, matches):
        faces = []
        for face in result['faces']:
            details = {key:value for key,value in face.items() if key != 'embedding'}
            identified = next(matches) if face['status'] == 'ready' else None
            if identified:
                log_match_diagnostic(identified)
            faces.append({**details, **identified} if identified else details)
        counts = {}
        for face in faces:
            if face['status'] == 'matched':
                person_id = face['person']['id']
                counts[person_id] = counts.get(person_id, 0) + 1
        for face in faces:
            if face['status'] == 'matched' and counts[face['person']['id']] > 1:
                face['status'] = 'ambiguous'
                face['message'] = 'Multiple faces match the same enrollment. No attendance marked for those faces.'
        return {**result, 'faces': faces}

    def score_groups(extracted):
        embeddings = [face['embedding'] for scan, _, _ in extracted for face in scan['faces']
                      if face['status'] == 'ready']
        matches = map(identify_candidates, store.candidates_batch(embeddings, top_two=True))
        return [identify_group(scan, matches) for scan, _, _ in extracted]

    def record_groups(scans, extracted, ages, data, scanner_id, received_at):
        frame_ids = [(frame_id or frame_fingerprint(frame))
                     if any(face['status'] == 'matched' for face in scan['faces']) else None
                     for scan, (_, frame, frame_id) in zip(scans, extracted)]
        moved = False
        with store.lock, shared.lock:
            shared.guard(data)
            for scan, frame_id, age in zip(scans, frame_ids, ages):
                updates = attendance.observe_group(
                    data['attendance_session_id'], scanner_id, scan['faces'], data.get('attendance_action', 'check_in'),
                    data.get('crossing_axis', 'x'), data.get('entry_direction', 'positive'),
                    frame_id=frame_id, received_at=received_at, capture_age_ms=age)
                for face, update in zip(scan['faces'], updates):
                    face['attendance'] = update
                moved |= any(update.get('newly_moved') for update in updates)
                scan['retry_after_ms'] = min(
                    (update['retry_after_ms'] for update in updates if update['status'] in
                     ('confirming', 'tracking', 'present', 'checked_out')),
                    default=500 if scan['faces'] else 600)
        if moved:
            shared.camera_movement_saved()
        return moved

    def submit_frames(task, values, *args):
        futures = []
        for value in values:
            frame_slots.acquire()
            try:
                future = frame_workers.submit(task, value, *args)
            except BaseException:
                frame_slots.release()
                raise
            future.add_done_callback(lambda _: frame_slots.release())
            futures.append(future)
        return futures

    def read_priority_burst(sizes, detector, started):
        validations, frames = [], []
        by_jpeg = {}
        try:
            for size in sizes:
                image = request.stream.read(size)
                if len(image) != size:
                    raise FaceError('invalid_request', 'Camera burst ended before all frames arrived.')
                future = by_jpeg.get(image)
                if future is None:
                    validated = Future()
                    validations.append(validated)
                    future, = submit_frames(extract_group_image, [image], detector, True, validated)
                    by_jpeg[image] = future
                # Still apply every capture in order. Attendance checks decoded
                # frame fingerprints before counting distinct evidence.
                frames.append(future)
            upload_ms = round((time.perf_counter() - started) * 1000, 1)
            # Every image must decode before any result from the burst can save.
            for validated in validations:
                validated.result()
            return frames, upload_ms
        except BaseException:
            for future in frames:
                future.cancel()
            raise

    def scan_result(scan, started, upload_ms):
        return {**scan, 'threshold': MATCH_THRESHOLD,
                'processing_ms': round((time.perf_counter() - started) * 1000, 1),
                'upload_ms': upload_ms,
                'retry_after_ms': scan.get('retry_after_ms', 650)}

    def prioritized_results(futures, ages, data, scanner_id, received_at):
        for future, age in zip(futures, ages):
            extracted = [future.result()]
            scans = score_groups(extracted)
            moved = record_groups(scans, extracted, [age], data, scanner_id, received_at)
            yield scans[0], moved

    def stream_check_ins(futures, ages, data, scanner_id, received_at, started, upload_ms):
        moved = False
        with store.recognition_connection():
            try:
                for scan, saved in prioritized_results(futures, ages, data, scanner_id, received_at):
                    moved |= saved
                    yield app.json.dumps({'scan': scan_result(scan, started, upload_ms)}) + '\n'
            except FaceError as error:
                attendance.reset(data['attendance_session_id'], scanner_id, received_at=received_at)
                yield app.json.dumps({'error': str(error), 'code': error.code}) + '\n'
                return
            finally:
                for future in futures:
                    future.cancel()
                if moved:
                    cloud.snapshot()
        yield '{"done":true}\n'

    @app.post('/api/recognize/group')
    def recognize_group():
        processing_started = time.perf_counter()
        received_at = attendance.clock()
        packed = request.mimetype == JPEG_BURST
        video = request.mimetype == 'application/vnd.identiq.vp9'
        data = frame_metadata() if packed or video else frame_payload(batch=True)
        upload_ms = round((time.perf_counter() - processing_started) * 1000, 1)
        if data.get('person_id') is not None:
            raise FaceError('invalid_person', 'Selected-person verification requires one face. Use the single-face scanner.')
        session_id = data.get('attendance_session_id')
        is_batch = packed or 'capture_ages_ms' in data or 'images' in data
        if is_batch:
            images, ages = data.get('image_sizes' if packed else 'images'), data.get('capture_ages_ms')
            if (session_id is None or not isinstance(images, list) or not 2 <= len(images) <= 3
                    or not isinstance(ages, list) or len(ages) != len(images)
                    or any(type(age) not in (int, float) or not 0 <= age <= MAX_BUFFER_AGE * 1000 for age in ages)
                    or any(older <= newer for older, newer in zip(ages, ages[1:]))):
                raise FaceError('invalid_request', 'Send two or three attendance frames in capture order.')
            if packed and (any(type(size) is not int or not 1 <= size <= 2_000_000 for size in images)
                           or request.content_length != sum(images)):
                raise FaceError('invalid_request', 'Send the exact JPEG size for each frame.')
        else:
            images, ages = [data.get('image')], [data.get('capture_age_ms')]

        if session_id is not None:
            attendance.ensure_active(session_id)
            scanner_id = attendance.scanner(data.get('scanner_id'))
            with shared.lock:
                shared.guard(data)
        if video and (video_decoder is None or session_id is None or is_batch or
                      data.get('attendance_action', 'check_in') != 'check_in' or not data.get('shared_key')):
            raise FaceError('video_unavailable', 'Use JPEG for this camera scan.')
        try:
            detector = get_engine()
            prioritize_check_in = (is_batch and attendance.rapid_capture and
                                   data.get('attendance_action', 'check_in') == 'check_in')
            if packed:
                if not prioritize_check_in:
                    raise FaceError('invalid_request', 'Packed frames require rapid camera check-in.')
                futures, upload_ms = read_priority_burst(images, detector, processing_started)
            elif is_batch:
                # Serialize submission, not replies. A slow reader holds no inference slots.
                with batch_lock:
                    if prioritize_check_in:
                        # Reject an invalid image anywhere in the burst before any write.
                        decodes = submit_frames(decode_frame, images)
                        oldest = []
                        try:
                            # Give the first capture a head start while the other JPEGs decode.
                            oldest = submit_frames(extract_group, [decodes[0].result()], detector, True)
                            frames = [future.result() for future in decodes[1:]]
                        except BaseException:
                            for future in oldest:
                                future.cancel()
                            raise
                        finally:
                            wait(decodes)
                        futures = oldest + submit_frames(extract_group, frames, detector, True)
                    else:
                        futures = submit_frames(extract_group_image, images, detector, True)
            if is_batch:
                if prioritize_check_in and any(kind == 'application/x-ndjson' and quality > 0
                                               for kind, quality in request.accept_mimetypes):
                    return Response(stream_check_ins(futures, ages, data, scanner_id, received_at, processing_started, upload_ms),
                                    mimetype='application/x-ndjson', headers={'X-Accel-Buffering': 'no'})
                try:
                    if prioritize_check_in:
                        scans = []
                        for scan, moved in prioritized_results(futures, ages, data, scanner_id, received_at):
                            if moved:
                                g.camera_movement_saved = True
                            scans.append(scan)
                    else:
                        extracted = [future.result() for future in futures]
                finally:
                    wait(futures)
            elif video:
                data_length = request.content_length
                if data_length is None or not 3 <= data_length <= 2_000_000:
                    raise FaceError('invalid_image', 'Video packet size is invalid.')
                packet = request.stream.read(data_length)
                if len(packet) != data_length:
                    raise FaceError('video_unavailable', 'Retry this capture as a JPEG.')
                upload_ms = round((time.perf_counter() - processing_started) * 1000, 1)
                with shared.lock:
                    shared.guard(data)
                try:
                    frame = video_decoder.decode(packet, (session_id, scanner_id, data.get('shared_epoch')),
                                              data.get('video_sequence'), received_at)
                except FaceError as error:
                    raise FaceError('video_unavailable', 'Retry this capture as a JPEG.') from error
                extracted = [extract_group(frame, detector, True)]
            else:
                extracted = [extract_group_image(images[0], detector, session_id is not None)]

            if not prioritize_check_in:
                scans = score_groups(extracted)
                if session_id is not None and record_groups(scans, extracted, ages, data, scanner_id, received_at):
                    g.camera_movement_saved = True
            results = [scan_result(scan, processing_started, upload_ms) for scan in scans]
            return jsonify(scans=results) if is_batch else jsonify(results[0])
        except FaceError:
            if session_id is not None:
                attendance.reset(session_id, scanner_id, received_at=received_at)
            raise

    @app.get("/api/attendance/sessions")
    def attendance_sessions():
        return jsonify(sessions=attendance.sessions())

    @app.get('/api/integration/attendance/sessions')
    def integration_attendance_sessions():
        return jsonify(sessions=attendance.sessions())

    @app.get('/api/integration/attendance/sessions/<int:session_id>')
    def integration_attendance_detail(session_id):
        return jsonify(session=attendance.detail(session_id))

    @app.patch('/api/integration/attendance/sessions/<int:session_id>/records/<int:record_id>')
    def integration_correct_attendance(session_id, record_id):
        return jsonify(session=attendance.correct(session_id, record_id, payload().get('status')))

    @app.post('/api/integration/attendance/sessions/<int:session_id>/records/<int:record_id>/movement')
    def integration_manual_movement(session_id, record_id):
        data = payload()
        return jsonify(movement=attendance.manual_movement(session_id, record_id, data.get('action'), data.get('note')))

    @app.get('/api/attendance/overview')
    def attendance_overview():
        selected = request.args.get('session_id')
        if selected is not None and (len(selected) > 18 or not selected.isascii() or not selected.isdecimal() or int(selected) < 1):
            raise FaceError('invalid_session', 'Choose a valid attendance session.')
        movement_after = request.args.get('movement_after', type=int)
        if movement_after is not None and not 0 <= movement_after <= 2**63 - 1:
            movement_after = None
        sessions, detail = attendance.overview(int(selected) if selected is not None else None,
                                               include_counts=request.args.get('history') != 'compact',
                                               roster_base=request.args.get('roster_base'),
                                               movement_after=movement_after)
        return jsonify(sessions=sessions, session=detail)

    @app.delete('/api/attendance/sessions')
    def delete_all_attendance():
        if payload().get('confirmed') is not True:
            raise FaceError('confirmation_required','Confirm deletion of all attendance first.')
        return jsonify(deleted=True, **attendance.clear_all())

    @app.post("/api/attendance/sessions")
    def start_attendance():
        data=payload()
        return jsonify(session=attendance.start(data.get('name'),data.get('class_name',''),data.get('person_type',''),data.get('academic_year',''))),201

    @app.post('/api/attendance/sessions/<int:session_id>/records/<int:record_id>/movement')
    def manual_movement(session_id,record_id):
        data=payload()
        return jsonify(movement=attendance.manual_movement(session_id,record_id,data.get('action'),data.get('note')))

    @app.get("/api/attendance/sessions/<int:session_id>")
    def attendance_detail(session_id):
        return jsonify(session=attendance.detail(session_id))

    @app.post("/api/attendance/sessions/<int:session_id>/finish")
    def finish_attendance(session_id):
        return jsonify(session=attendance.finish(session_id))

    @app.patch("/api/attendance/sessions/<int:session_id>/records/<int:record_id>")
    def correct_attendance(session_id, record_id):
        return jsonify(session=attendance.correct(session_id, record_id, payload().get("status")))

    @app.get("/api/attendance/sessions/<int:session_id>/export.csv")
    def export_attendance(session_id):
        return Response(attendance.export(session_id), mimetype="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="attendance-{session_id}.csv"'})

    @app.delete("/api/people/<int:person_id>")
    def delete(person_id):
        if not store.delete(person_id):
            return jsonify(error="Person not found.", code="not_found"), 404
        return jsonify(deleted=True)

    return app


if __name__ == "__main__":
    try:
        create_app(fast_confirmation=os.environ.get("IDENTIQ_DEV_FAST_CONFIRMATION", "1") == "1").run(
            host="127.0.0.1", port=int(os.environ.get("PORT", "8080")), debug=False, threaded=True,
            request_handler=KeepAliveHandler)
    except StartupCheckError as error:
        print(error, file=sys.stderr)
        sys.exit(STARTUP_BLOCKED)
