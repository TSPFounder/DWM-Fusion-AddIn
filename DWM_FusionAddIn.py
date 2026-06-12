# DWM_FusionAddIn.py
# Dream World Maker — Fusion 360 local HTTP backend (Python track).
#
# Install: place this folder (DWM_FusionAddIn.py + DWM_FusionAddIn.manifest)
# in .../Autodesk/Autodesk Fusion 360/API/AddIns/DWM_FusionAddIn/ and enable
# it in Utilities > Add-Ins (check "Run on Startup").
#
# CRITICAL DESIGN CONSTRAINT — threading:
#   The Fusion API is NOT thread-safe and must only be called from Fusion's
#   main thread. The HTTP server below runs on a background thread; every
#   request is therefore marshaled to the main thread using a Fusion custom
#   event (app.registerCustomEvent / app.fireCustomEvent). The HTTP thread
#   blocks on a threading.Event until the main-thread handler stores a result.
#
# Contract v1 endpoints:
#   GET  /ping
#   GET  /documents/active/parameters
#   PATCH /documents/active/parameters/<name>
#   POST /documents/active/save
#   POST /documents/active/export
#   POST /documents
#   POST /documents/open
#   POST /scripts/execute

import adsk.core
import adsk.fusion
import traceback
import threading
import json
import uuid
import io
import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

ADDIN_VERSION = '0.2.0'
HOST = '127.0.0.1'
PORT = 18750
CUSTOM_EVENT_ID = 'DWM_HttpRequestEvent'

_app: adsk.core.Application = None
_ui: adsk.core.UserInterface = None
_server: ThreadingHTTPServer = None
_server_thread: threading.Thread = None
_custom_event: adsk.core.CustomEvent = None
_handlers = []
_pending = {}
_pending_lock = threading.Lock()


class _PendingRequest:
    def __init__(self, method, path, body):
        self.method   = method
        self.path     = path
        self.body     = body
        self.done     = threading.Event()
        self.status   = 500
        self.response = {'success': False, 'error': 'not handled'}


class _RequestOnMainThread(adsk.core.CustomEventHandler):
    def notify(self, args):
        request_id = args.additionalInfo
        with _pending_lock:
            req = _pending.pop(request_id, None)
        if req is None:
            return
        try:
            req.status, req.response = _dispatch(req.method, req.path, req.body)
        except Exception:
            req.status   = 500
            req.response = {'success': False, 'error': traceback.format_exc()}
        finally:
            req.done.set()


def _dispatch(method, path, body):
    parts = [p for p in urlparse(path).path.split('/') if p]

    if method == 'GET' and parts == ['ping']:
        return 200, {
            'success':       True,
            'addin':         'DWM_FusionAddIn',
            'addinVersion':  ADDIN_VERSION,
            'fusionVersion': _app.version,
            'contract':      'v1',
        }

    if method == 'POST' and parts == ['documents']:
        doc = _app.documents.add(
            adsk.core.DocumentTypes.FusionDesignDocumentType)
        name = body.get('name')
        if name:
            doc.name = name
        return 200, {'success': True, 'name': doc.name}

    if method == 'POST' and parts == ['documents', 'open']:
        path_arg = body.get('path', '')
        if not path_arg:
            return 400, {'success': False, 'error': 'path is required.'}
        mgr  = _app.importManager
        opts = mgr.createFusionArchiveImportOptions(path_arg)
        mgr.importToNewDocument(opts)
        return 200, {'success': True, 'path': path_arg}

    if method == 'GET' and parts == ['documents', 'active', 'parameters']:
        design = adsk.fusion.Design.cast(_app.activeProduct)
        if design is None:
            return 409, {'success': False, 'error': 'No active Fusion design.'}
        params = [{
            'name':       p.name,
            'expression': p.expression,
            'value':      p.value,
            'unit':       p.unit,
            'comment':    p.comment,
        } for p in design.userParameters]
        return 200, {'success': True, 'parameters': params}

    if method == 'PATCH' and parts[:3] == ['documents', 'active', 'parameters'] \
            and len(parts) == 4:
        name   = parts[3]
        design = adsk.fusion.Design.cast(_app.activeProduct)
        if design is None:
            return 409, {'success': False, 'error': 'No active Fusion design.'}
        p = design.userParameters.itemByName(name)
        if p is None:
            return 404, {'success': False, 'error': f'Parameter not found: {name}'}
        p.expression = body['expression']
        adsk.doEvents()
        return 200, {
            'success':    True,
            'name':       p.name,
            'expression': p.expression,
            'value':      p.value,
        }

    if method == 'POST' and parts == ['documents', 'active', 'save']:
        doc = _app.activeDocument
        if doc is None:
            return 409, {'success': False, 'error': 'No active document.'}
        description = body.get('description', 'DWM update')
        doc.save(description)
        return 200, {'success': True}

    if method == 'POST' and parts == ['documents', 'active', 'export']:
        design = adsk.fusion.Design.cast(_app.activeProduct)
        if design is None:
            return 409, {'success': False, 'error': 'No active Fusion design.'}
        em  = design.exportManager
        fmt = body.get('format', 'step').lower()
        out = body.get('outputPath', '')
        if not out:
            return 400, {'success': False, 'error': 'outputPath is required.'}
        if fmt == 'step':
            opts = em.createSTEPExportOptions(out)
        elif fmt == 'fbx':
            opts = em.createFBXExportOptions(out)
        elif fmt == 'obj':
            opts = em.createOBJExportOptions(out)
        elif fmt == 'stl':
            opts = em.createSTLExportOptions(design.rootComponent, out)
        else:
            return 400, {'success': False, 'error': f'Unknown format: {fmt}'}
        em.execute(opts)
        return 200, {'success': True, 'outputPath': out}

    if method == 'POST' and parts == ['scripts', 'execute']:
        return _execute_script(body.get('source', ''))

    return 404, {'success': False, 'error': f'No route: {method} /{"/".join(parts)}'}


def _execute_script(source):
    if not source.strip():
        return 400, {'success': False, 'error': 'Empty source.'}
    module_globals = {
        '__name__': f'dwm_generated_{uuid.uuid4().hex[:8]}',
        'adsk':     adsk,
    }
    captured = io.StringIO()
    try:
        with contextlib.redirect_stdout(captured):
            exec(compile(source, '<dwm-generated>', 'exec'), module_globals)
            run_fn = module_globals.get('run')
            if callable(run_fn):
                run_fn(None)
        return 200, {'success': True, 'output': captured.getvalue()}
    except Exception:
        return 200, {
            'success': False,
            'output':  captured.getvalue(),
            'error':   traceback.format_exc(),
        }


class _Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def _marshal(self):
        length = int(self.headers.get('Content-Length', 0) or 0)
        raw    = self.rfile.read(length) if length else b''
        try:
            body = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            self._reply(400, {'success': False, 'error': 'Invalid JSON body.'})
            return

        req        = _PendingRequest(self.command, self.path, body)
        request_id = uuid.uuid4().hex
        with _pending_lock:
            _pending[request_id] = req

        _app.fireCustomEvent(CUSTOM_EVENT_ID, request_id)

        if not req.done.wait(timeout=300):
            with _pending_lock:
                _pending.pop(request_id, None)
            self._reply(504, {'success': False,
                              'error': 'Timed out waiting for Fusion main thread.'})
            return

        self._reply(req.status, req.response)

    def _reply(self, status, obj):
        payload = json.dumps(obj).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):   self._marshal()
    def do_POST(self):  self._marshal()
    def do_PATCH(self): self._marshal()

    def log_message(self, fmt, *args):
        pass


def run(context):
    global _app, _ui, _server, _server_thread, _custom_event
    try:
        _app = adsk.core.Application.get()
        _ui  = _app.userInterface

        try:
            _app.unregisterCustomEvent(CUSTOM_EVENT_ID)
        except Exception:
            pass

        _custom_event = _app.registerCustomEvent(CUSTOM_EVENT_ID)
        handler       = _RequestOnMainThread()
        _custom_event.add(handler)
        _handlers.append(handler)

        _server        = ThreadingHTTPServer((HOST, PORT), _Handler)
        _server_thread = threading.Thread(
            target=_server.serve_forever,
            name='DWM-Http',
            daemon=True)
        _server_thread.start()

        _app.log(f'DWM add-in v{ADDIN_VERSION} listening on http://{HOST}:{PORT}')

    except Exception:
        if _ui:
            _ui.messageBox('DWM add-in failed to start:\n' + traceback.format_exc())


def stop(context):
    global _server
    try:
        if _server:
            _server.shutdown()
            _server.server_close()
            _server = None
        if _app:
            try:
                _app.unregisterCustomEvent(CUSTOM_EVENT_ID)
            except Exception:
                pass
        _handlers.clear()
    except Exception:
        if _ui:
            _ui.messageBox('DWM add-in failed to stop cleanly:\n' + traceback.format_exc())
