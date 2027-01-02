"""Nonblocking HTTP transport for the legacy and JSON-RPC endpoints."""
import hmac
import json
import math
import select
import socket
import time
import jsonschema
from . import util
from .protocol import Deferred, completed, ApiError, Dispatcher
from .contract import SCHEMA


# Historical servers accepted any body size. Legacy media may be 64 MiB before
# base64 encoding, so the legacy endpoint admits one such file with its envelope.
LEGACY_MAX_REQUEST_BYTES = 134217728
# Bytes read per poll; the timer interval otherwise throttles large uploads.
MAX_READ_PER_ADVANCE = 16777216
# Connections without a pending request are closed this long after they open.
IDLE_TIMEOUT_SECONDS = 10


def is_rpc_path(path):
    return path.split(b'?', 1)[0].rstrip(b'/') == b'/api/v1'


class WebRequest:
    def __init__(self, method, headers, body, path=b'/', too_large=False):
        self.method, self.headers, self.body, self.path = method, headers, body, path
        self.too_large = too_large


class WebClient:
    """One nonblocking connection: buffers a request, hands it to the handler, then writes the reply."""
    def __init__(self, sock, handler):
        self.sock, self.handler = sock, handler
        self.read_buffer = bytearray()
        self.write_buffer = b''
        self.pending = False
        self.expected = None
        # Replies sent before the whole request was read close gracefully: see drain().
        self.linger = self.draining = False
        self.started = time.monotonic()

    def advance(self, recv_size=65536):
        if self.sock is None:
            return False
        if self.draining:
            return self.drain(recv_size)
        if not self.pending and time.monotonic() - self.started > IDLE_TIMEOUT_SECONDS:
            self.close()
            return False
        # Windows select() rejects empty socket lists while accepted work waits.
        if self.pending and not self.write_buffer:
            return True
        rlist, wlist = select.select([self.sock] if not self.pending and not self.write_buffer else [], [self.sock] if self.write_buffer else [], [], 0)[:2]
        if rlist:
            try:
                req = None
                received = 0
                while req is None and received < MAX_READ_PER_ADVANCE:
                    try:
                        msg = self.sock.recv(recv_size)
                    except BlockingIOError:
                        if not received:
                            raise
                        break
                    if not msg:
                        self.close()
                        return False
                    received += len(msg)
                    self.started = time.monotonic()
                    self.read_buffer += msg
                    # Parse once the announced body is complete, not for every chunk.
                    if self.expected is None or len(self.read_buffer) >= self.expected:
                        req, _ = self.parse_request(bytes(self.read_buffer))
                if req is not None:
                    self.read_buffer = bytearray()
                    self.expected = None
                    self.pending = True
                    self.linger = req.too_large
                    try:
                        reply = self.handler(req)
                    except Exception as error:
                        # Includes serialization failures of synchronous results.
                        reply = completed(error=error)
                    def finish(source):
                        self.pending = False
                        self.started = time.monotonic()
                        if self.sock is not None:
                            self.write_buffer = source.value if not source.error else b'HTTP/1.1 500 Internal Server Error\r\nContent-Length: 0\r\n\r\n'
                    (reply if isinstance(reply, Deferred) else completed(reply)).then(finish)
            except BlockingIOError:
                pass
            except (ValueError, UnicodeError):
                self.write_buffer = b'HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n'
                self.linger = True
            except OSError:
                self.close()
                return False
        if wlist and self.write_buffer:
            try:
                length = self.sock.send(self.write_buffer)
                if length:
                    self.started = time.monotonic()
                self.write_buffer = self.write_buffer[length:]
                if not self.write_buffer:
                    if self.linger:
                        return self.begin_drain()
                    self.close()
                    return False
            except BlockingIOError:
                pass
            except OSError:
                self.close()
                return False
        return True

    def begin_drain(self):
        # Closing with unread input makes the kernel reset the connection, and
        # clients still sending the body would lose the reply. Signal the end of
        # the reply instead, then discard input until the client closes.
        try:
            self.sock.shutdown(socket.SHUT_WR)
        except OSError:
            self.close()
            return False
        self.draining, self.started = True, time.monotonic()
        return True

    def drain(self, recv_size):
        if time.monotonic() - self.started > IDLE_TIMEOUT_SECONDS:
            self.close()
            return False
        if not select.select([self.sock], [], [], 0)[0]:
            return True
        received = 0
        try:
            while received < MAX_READ_PER_ADVANCE:
                msg = self.sock.recv(recv_size)
                if not msg:
                    self.close()
                    return False
                received += len(msg)
        except BlockingIOError:
            pass
        except OSError:
            self.close()
            return False
        return True

    def close(self):
        if self.sock is not None:
            self.sock.close()
            self.sock = None
        self.read_buffer, self.write_buffer = bytearray(), b''

    def parse_request(self, data):
        parts = data.split(b'\r\n\r\n', 1)
        if len(parts[0]) > 65536:
            raise ValueError('Headers too large')
        if len(parts) == 1:
            return None, 0
        lines = parts[0].split(b'\r\n')
        method, path, version = lines[0].split(b' ')
        if version not in (b'HTTP/1.0', b'HTTP/1.1'):
            raise ValueError('Unsupported HTTP version')
        headers = {}
        for line in lines[1:]:
            key, value = line.split(b':', 1)
            key = key.strip().lower()
            # Older servers kept the last value; ambiguous framing or identity still fails.
            if key in headers and key in (b'content-length', b'transfer-encoding', b'origin', b'authorization', b'host'):
                raise ValueError('Duplicate header')
            headers[key] = value.strip()
        if b'transfer-encoding' in headers:
            raise ValueError('Chunked requests unsupported')
        size = int(headers.get(b'content-length', b'0'))
        offset = len(parts[0]) + 4
        limit = SCHEMA['x-limits']['maxRequestBytes'] if is_rpc_path(path) else LEGACY_MAX_REQUEST_BYTES
        if size > limit:
            # Reply without reading the body, but with CORS headers for browsers.
            return WebRequest(method.upper(), headers, b'', path, too_large=True), offset
        if size < 0:
            raise ValueError('Invalid body length')
        if len(data) < offset + size:
            self.expected = offset + size
            return None, 0
        return WebRequest(method.upper(), headers, data[offset:offset + size], path), offset + size


class WebServer:
    """Nonblocking HTTP listener polled from a Qt timer; never blocks the main thread."""
    def __init__(self, handler, rpc_handler=None):
        self.handler, self.rpc_handler = handler, rpc_handler
        self.clients, self.sock = [], None

    def advance(self):
        if self.sock is not None:
            self.accept_clients()
            self.advance_clients()

    def accept_clients(self):
        if not select.select([self.sock], [], [], 0)[0]:
            return
        sock = self.sock.accept()[0]
        sock.setblocking(False)
        self.clients.append(WebClient(sock, self.handle_request))

    def advance_clients(self):
        self.clients = [client for client in self.clients if client.advance()]

    def listen(self):
        self.close()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.setblocking(False)
        self.sock.bind((util.setting('webBindAddress'), util.setting('webBindPort')))
        self.sock.listen(util.setting('webBacklog'))

    def handle_request(self, req):
        """Route a parsed request to the legacy or v1 handler, applying CORS and permission checks."""
        allowed, origin = self.allow_origin(req)
        def response(value, status='200 OK', empty=False):
            body = b'' if empty else json.dumps(value, allow_nan=False).encode('utf-8')
            headers = self.build_headers(origin, body)
            headers[0][0] = 'HTTP/1.1 ' + status
            if req.method == b'OPTIONS' and req.headers.get(b'access-control-request-private-network') == b'true':
                headers.append(['Access-Control-Allow-Private-Network', 'true'])
            return self.build_response(headers, body)
        if req.method == b'OPTIONS':
            # Preflight has no JSON body, so it cannot identify permission discovery.
            # Let browsers send the POST; origin admission below still protects actions.
            origin = req.headers.get(b'origin', b'').decode() or origin
            return response(None, empty=True)
        # Historical servers ignored the request target; only /api/v1 is reserved.
        rpc = is_rpc_path(req.path)
        if req.too_large:
            if rpc:
                return response(None, '413 Payload Too Large', empty=True)
            # Legacy clients commonly parse the body without checking the status.
            return response(format_exception_reply(util.setting('apiVersion'), ValueError(
                'request body exceeds {} bytes'.format(LEGACY_MAX_REQUEST_BYTES))), '413 Payload Too Large')
        if rpc and req.method != b'POST':
            return response(None, '405 Method Not Allowed', empty=True)
        try:
            def reject_constant(value):
                raise ValueError('Non-finite JSON number')
            def parse_float(value):
                # Literals such as 1e400 overflow to infinity, which JSON cannot represent.
                number = float(value)
                if not math.isfinite(number):
                    reject_constant(value)
                return number
            params = json.loads(req.body.decode('utf-8'), parse_constant=reject_constant, parse_float=parse_float)
            if not rpc:
                from .legacy import legacy_request
                params = legacy_request(params)
                request_validator.validate(params)
        except (ValueError, UnicodeError, RecursionError, jsonschema.ValidationError, ApiError) as error:
            if not allowed:
                return response(None, '403 Forbidden', empty=True)
            if rpc:
                return response(Dispatcher.reply(None, error=ApiError('parseError', 'Invalid JSON.')))
            if not req.body:
                return response({'apiVersion': 'AnkiConnect v.{}'.format(util.setting('apiVersion'))})
            return response(format_exception_reply(util.setting('apiVersion'), error))
        permission = isinstance(params, dict) and params.get('method' if rpc else 'action') == ('access.requestPermission' if rpc else 'requestPermission')
        if not allowed and not permission:
            return response(None, '403 Forbidden', empty=True)
        if permission:
            origin = req.headers.get(b'origin', b'').decode()
        if rpc:
            key = util.setting('apiKey')
            scheme, _, token = req.headers.get(b'authorization', b'').partition(b' ')
            if key and not permission and not (scheme.lower() == b'bearer' and
                                               hmac.compare_digest(token.strip(), key.encode('utf-8'))):
                return response(None, '401 Unauthorized', empty=True)
            if self.rpc_handler is None:
                return response(None, '404 Not Found', empty=True)
            pending = self.rpc_handler(params, {'origin': req.headers.get(b'origin', b'').decode(), 'allowed': allowed})
            return pending.map(lambda value: response(value, '204 No Content' if value is None else '200 OK',
                                                      empty=value is None))
        if permission:
            params.setdefault('params', {}).update(allowed=allowed, origin=origin)
        value = self.handler(params)
        return value.map(response) if isinstance(value, Deferred) else response(value)

    def allow_origin(self, req):
        origins = list(util.setting('webCorsOriginList'))
        deprecated = util.setting('webCorsOrigin')
        if deprecated:
            origins.append(deprecated)
        origin = req.headers.get(b'origin', b'').decode()
        if '*' in origins:
            return True, '*'
        allowed = not origin or origin in origins
        if 'http://localhost' in origins and origin.startswith(('http://127.0.0.1:', 'https://127.0.0.1:', 'chrome-extension://', 'moz-extension://', 'safari-web-extension://')):
            allowed = True
        if 'http://localhost' in origins and origin in ('http://127.0.0.1', 'https://127.0.0.1'):
            allowed = True
        return allowed, origin if allowed and origin else 'http://localhost'

    def build_headers(self, corsOrigin, body):
        return [['HTTP/1.1 200 OK', None], ['Content-Type', 'application/json'],
                ['Access-Control-Allow-Origin', corsOrigin], ['Vary', 'Origin'],
                ['Access-Control-Allow-Headers', 'Content-Type, Authorization, *'],
                ['Access-Control-Allow-Methods', 'POST, OPTIONS'], ['Connection', 'close'],
                ['Content-Length', str(len(body))]]

    def build_response(self, headers, body):
        return ''.join(key + (': ' + value if value is not None else '') + '\r\n' for key, value in headers).encode() + b'\r\n' + body

    def close(self):
        if self.sock is not None:
            self.sock.close()
            self.sock = None
        for client in self.clients:
            client.close()
        self.clients = []


def format_success_reply(api_version, result):
    if api_version <= 4:
        return result
    return {"result": result, "error": None}


def format_exception_reply(_api_version, exception):
    if isinstance(exception, ApiError) and exception.kind == 'collectionUnavailable':
        return {"result": None, "error": 'collection is not available'}
    return {"result": None, "error": str(exception)}


request_schema = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "minLength": 1},
        "version": {"type": "integer"},
        "params": {"type": "object"},
    },
    "required": ["action"],
}

# jsonschema.validate() would check the schema itself again for every request.
request_validator = jsonschema.validators.validator_for(request_schema)(request_schema)
