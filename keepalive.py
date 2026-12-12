import re

from werkzeug.serving import WSGIRequestHandler

IDLE_SECONDS = 60
LEFTOVER_LIMIT = 1 << 20


class RequestBody:
    def __init__(self, stream, length):
        self.stream = stream
        self.left = length

    def readable(self):
        return True

    def _size(self, size):
        return self.left if size is None or size < 0 or size > self.left else size

    def read(self, size=-1):
        size = self._size(size)
        data = self.stream.read(size) if size else b''
        self.left -= len(data)
        return data

    def readline(self, size=-1):
        size = self._size(size)
        line = self.stream.readline(size) if size else b''
        self.left -= len(line)
        return line

    def readinto(self, buffer):
        view = memoryview(buffer).cast('B')[:self.left]
        count = self.stream.readinto(view) if len(view) else 0
        self.left -= count or 0
        return count


class CountedWriter:
    def __init__(self, stream):
        self.stream = stream
        self.count = 0

    def write(self, data):
        self.count += len(data)
        return self.stream.write(data)

    def __getattr__(self, name):
        return getattr(self.stream, name)


class KeepAliveHandler(WSGIRequestHandler):
    protocol_version = 'HTTP/1.1'
    disable_nagle_algorithm = True
    timeout = IDLE_SECONDS
    reuse = False

    def run_wsgi(self):
        length = self.headers.get('Content-Length', '0').strip()
        upgrade = 'Upgrade' in self.headers or 'upgrade' in self.headers.get('Connection', '').lower()
        if upgrade:
            self.connection.settimeout(None)
        self.reuse = (not self.close_connection and not upgrade and 'Transfer-Encoding' not in self.headers
                      and len(self.headers.get_all('Content-Length', [])) <= 1
                      and re.fullmatch('[0-9]{1,12}', length) is not None)
        if not self.reuse:
            return super().run_wsgi()
        self.sent_status, self.sent_length, self.sent_chunked = None, None, False
        stream, writer = self.rfile, self.wfile
        body = self.rfile = RequestBody(stream, int(length))
        counted = self.wfile = CountedWriter(writer)
        try:
            super().run_wsgi()
        finally:
            self.rfile, self.wfile, self.reuse = stream, writer, False
        complete = self.sent_status is not None and (
            self.command == 'HEAD' or self.sent_status in (204, 304) or self.sent_chunked
            or self.sent_length == counted.count)
        if self.close_connection or not complete or body.left > LEFTOVER_LIMIT:
            self.close_connection = True
            return
        while body.left:
            if not body.read(body.left):
                self.close_connection = True
                return

    def send_response(self, code, message=None):
        self.sent_status = code
        super().send_response(code, message)

    def send_header(self, keyword, value):
        name = keyword.lower()
        if self.reuse:
            if name == 'connection' and value.strip().lower() == 'close':
                return
            if name == 'content-length':
                self.sent_length = int(value)
            if name == 'transfer-encoding':
                self.sent_chunked = 'chunked' in value.lower()
        super().send_header(keyword, value)

    def end_headers(self):
        super().end_headers()
        if isinstance(self.wfile, CountedWriter):
            self.wfile.count = 0

    def log_error(self, format, *args):
        if not format.startswith('Request timed out'):
            super().log_error(format, *args)
