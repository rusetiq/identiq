import http.client
import shutil
import socket
import ssl
import subprocess
import threading
import time

import pytest
from flask import Flask, Response, request
from flask_sock import Sock
from werkzeug.serving import make_server

import keepalive


def build_app():
    app = Flask(__name__)
    sock = Sock(app)
    seen = []

    @app.post('/echo')
    def echo():
        body = request.get_data()
        seen.append(body)
        return {'size': len(body), 'port': request.environ['REMOTE_PORT']}

    @app.post('/ignore')
    def ignore():
        return {'ignored': True, 'port': request.environ['REMOTE_PORT']}

    @app.get('/port')
    def port():
        return {'port': request.environ['REMOTE_PORT']}

    @app.get('/stream')
    def stream():
        return Response((f'{index}\n' for index in range(3)), mimetype='application/x-ndjson')

    @app.get('/fail')
    def fail():
        raise RuntimeError('boom')

    @app.get('/empty')
    def empty():
        return '', 204

    @sock.route('/ws')
    def ws(connection):
        while True:
            connection.send(connection.receive())

    return app, seen


@pytest.fixture
def served(request):
    handler = getattr(request, 'param', keepalive.KeepAliveHandler)
    app, seen = build_app()
    server = make_server('127.0.0.1', 0, app, threaded=True, request_handler=handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .05}, daemon=True)
    thread.start()
    try:
        yield server, seen
    finally:
        server.shutdown()
        server.server_close()


def connect(server):
    return http.client.HTTPConnection('127.0.0.1', server.port, timeout=5)


def call(connection, method, path, body=None, headers=None):
    connection.request(method, path, body, headers or {})
    response = connection.getresponse()
    return response, response.read()


def port_of(data):
    import json
    return json.loads(data)['port']


def test_requests_share_one_connection(served):
    server, seen = served
    connection = connect(server)
    first, data = call(connection, 'POST', '/echo', b'a' * 300000, {'Content-Type': 'image/jpeg'})
    assert first.status == 200 and not first.will_close and first.getheader('Connection') is None
    ports = {port_of(data)}
    for _ in range(3):
        response, data = call(connection, 'GET', '/port')
        assert response.status == 200
        ports.add(port_of(data))
    assert len(ports) == 1 and seen == [b'a' * 300000]


def test_unread_body_never_leaks_into_the_next_request(served):
    server, seen = served
    connection = connect(server)
    response, data = call(connection, 'POST', '/ignore', b'GET /port HTTP/1.1\r\n\r\n' * 1000,
                          {'Content-Type': 'application/octet-stream'})
    assert response.status == 200 and not response.will_close
    response, data = call(connection, 'POST', '/echo', b'xyz')
    assert response.status == 200 and seen == [b'xyz']


def test_large_unread_body_is_skipped_before_the_next_request(served):
    server, _ = served
    connection = connect(server)
    response, _ = call(connection, 'POST', '/ignore', b'z' * (keepalive.LEFTOVER_LIMIT + 4096))
    assert response.status == 200
    response, data = call(connection, 'GET', '/port')
    assert response.status == 200


def test_body_still_arriving_after_the_reply_closes_the_connection(served):
    server, _ = served
    with socket.create_connection(('127.0.0.1', server.port), timeout=5) as client:
        client.sendall(b'POST /ignore HTTP/1.1\r\nHost: localhost\r\nContent-Length: %d\r\n\r\n'
                       % (keepalive.LEFTOVER_LIMIT * 4) + b'z' * 1000)
        reply = b''
        while chunk := client.recv(65536):
            reply += chunk
    assert reply.startswith(b'HTTP/1.1 200') and b'"ignored":true' in reply


def test_streamed_and_empty_responses_keep_the_connection(served):
    server, _ = served
    connection = connect(server)
    response, data = call(connection, 'GET', '/stream')
    assert data == b'0\n1\n2\n' and response.getheader('Transfer-Encoding') == 'chunked' and not response.will_close
    response, data = call(connection, 'GET', '/empty')
    assert response.status == 204 and not response.will_close
    response, data = call(connection, 'HEAD', '/port')
    assert response.status == 200 and data == b'' and not response.will_close
    response, data = call(connection, 'GET', '/port')
    assert response.status == 200


def test_errors_still_answer_and_keep_working(served):
    server, _ = served
    connection = connect(server)
    response, _ = call(connection, 'GET', '/fail')
    assert response.status == 500
    response, _ = call(connection, 'GET', '/port')
    assert response.status == 200


@pytest.mark.parametrize('headers', [{'Connection': 'close'}, {'Transfer-Encoding': 'chunked'}])
def test_close_and_chunked_requests_close_the_connection(served, headers):
    server, seen = served
    connection = connect(server)
    body = b'3\r\nabc\r\n0\r\n\r\n' if 'Transfer-Encoding' in headers else b'abc'
    response, data = call(connection, 'POST', '/echo', body, headers)
    assert response.status == 200 and response.will_close and seen == [b'abc']


def test_http_1_0_clients_get_a_closed_connection(served):
    server, _ = served
    with socket.create_connection(('127.0.0.1', server.port), timeout=5) as client:
        client.sendall(b'GET /port HTTP/1.0\r\nHost: localhost\r\n\r\n')
        reply = b''
        while chunk := client.recv(65536):
            reply += chunk
    assert reply.startswith(b'HTTP/1.1 200') and b'Connection: close' in reply


def test_raw_pipelined_requests_are_answered_in_order(served):
    server, _ = served
    with socket.create_connection(('127.0.0.1', server.port), timeout=5) as client:
        client.sendall(b'POST /ignore HTTP/1.1\r\nHost: localhost\r\nContent-Length: 5\r\n\r\nhello'
                       b'GET /empty HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n')
        reply = b''
        while chunk := client.recv(65536):
            reply += chunk
    assert reply.count(b'HTTP/1.1 ') == 2 and b'"ignored":true' in reply and b'204 NO CONTENT' in reply


def test_websockets_still_work(served):
    import simple_websocket
    server, _ = served
    client = simple_websocket.Client.connect(f'ws://127.0.0.1:{server.port}/ws')
    try:
        client.send('ping')
        assert client.receive(timeout=5) == 'ping'
    finally:
        client.close()


class QuickIdle(keepalive.KeepAliveHandler):
    timeout = .3


@pytest.mark.parametrize('served', [QuickIdle], indirect=True)
def test_idle_connections_are_closed_quietly(served, capsys):
    server, _ = served
    with socket.create_connection(('127.0.0.1', server.port), timeout=5) as client:
        client.sendall(b'GET /port HTTP/1.1\r\nHost: localhost\r\n\r\n')
        time.sleep(.8)
        reply = b''
        while chunk := client.recv(65536):
            reply += chunk
    assert reply.startswith(b'HTTP/1.1 200')
    assert 'timed out' not in capsys.readouterr().err


def test_tls_connections_are_reused(tmp_path):
    if shutil.which('openssl') is None:
        pytest.skip('openssl unavailable')
    certificate, key = tmp_path / 'cert.pem', tmp_path / 'key.pem'
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:prime256v1',
                    '-nodes', '-keyout', str(key), '-out', str(certificate), '-days', '1', '-subj', '/CN=127.0.0.1',
                    '-addext', 'subjectAltName=IP:127.0.0.1'], check=True, capture_output=True)
    from scripts.run_network import CameraHTTPSServer
    app, seen = build_app()
    server = CameraHTTPSServer('127.0.0.1', 0, app, str(certificate), str(key))
    threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .05}, daemon=True).start()
    try:
        context = ssl.create_default_context(cafile=str(certificate))
        connection = http.client.HTTPSConnection('127.0.0.1', server.port, context=context, timeout=5)
        ports = set()
        for size in (200000, 5, 0):
            response, data = call(connection, 'POST', '/echo', b'q' * size)
            assert response.status == 200 and not response.will_close
            ports.add(port_of(data))
        assert len(ports) == 1 and [len(body) for body in seen] == [200000, 5, 0]
    finally:
        server.shutdown()
        server.server_close()


def test_replies_are_sent_without_waiting_for_acknowledgements():
    assert keepalive.KeepAliveHandler.disable_nagle_algorithm is True


def test_every_network_listener_keeps_connections_open(monkeypatch):
    import sys
    from types import SimpleNamespace
    import scripts.run_network as network
    handlers = []
    class Listener:
        def server_close(self):
            pass
    def bind(host, port, *args, **kwargs):
        handlers.append(kwargs.get('request_handler'))
        return Listener()
    monkeypatch.setattr(network, 'create_app', lambda **kwargs: SimpleNamespace(config={'IDENTIQ_BUILD': 'test'}))
    monkeypatch.setattr(network, 'make_server', bind)
    monkeypatch.setattr(network, 'certificate_for', lambda address: ('public.crt', 'private.key'))
    monkeypatch.setattr(network, 'remember_address', lambda address: None)
    monkeypatch.setattr(network, 'CameraHTTPSServer', lambda *args: handlers.append('https') or Listener())
    monkeypatch.setattr(network.NetworkListeners, 'start', lambda self: None)
    def stopped(self):
        raise KeyboardInterrupt()
    monkeypatch.setattr(network.NetworkListeners, 'wait', stopped)
    monkeypatch.setattr(network.NetworkListeners, 'close', lambda self: None)
    monkeypatch.setattr(sys, 'argv', ['run_network.py', '--worker', '--address', '10.10.40.40', '--http',
                                      '--port', '8080', '--https-port', '8443', '--standard-http'])
    network.main()
    assert handlers == [keepalive.KeepAliveHandler] * 3 + ['https']
