from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import create_app
import startup_check
from test_app import FakeEngine


def test_app_factory_checks_every_launch_before_touching_the_database(tmp_path, monkeypatch):
    replies = iter([b'false', b'true\n', b'false'])
    requests = []

    @contextmanager
    def open_check(request, *, timeout):
        requests.append(request)
        assert timeout == 5
        body = next(replies)
        yield SimpleNamespace(status=200, read=lambda size: body[:size])

    monkeypatch.setattr(startup_check, 'build_opener', lambda handler: SimpleNamespace(open=open_check))
    database = tmp_path / 'private' / 'school.sqlite3'

    with pytest.raises(startup_check.StartupCheckError, match='^Error in startup procedure, please contact Aarush$'):
        create_app(database, FakeEngine())
    assert not database.parent.exists()

    app = create_app(database, FakeEngine())
    assert app.test_client().get('/').status_code == 200
    assert database.exists()

    with pytest.raises(startup_check.StartupCheckError, match='^Error in startup procedure, please contact Aarush$'):
        create_app(database, FakeEngine())
    assert [request.get_full_url() for request in requests] == [startup_check.CHECK_URL] * 3
    assert all(request.get_method() == 'GET' for request in requests)
    assert all(request.get_header('User-agent') == 'Identiq/1.0' for request in requests)


@pytest.mark.parametrize('status,body', [
    (200, b'"true"'), (200, b'{"enabled":true}'), (200, b'1'), (200, b'\vtrue'),
    (200, b' ' * 64 + b'true'), (200, b''), (503, b'true'), (302, b'true'),
])
def test_startup_rejects_invalid_or_unsuccessful_responses(status, body, monkeypatch):
    @contextmanager
    def open_check(*args, **kwargs):
        yield SimpleNamespace(status=status, read=lambda size: body[:size])

    monkeypatch.setattr(startup_check, 'build_opener', lambda handler: SimpleNamespace(open=open_check))
    with pytest.raises(startup_check.StartupCheckError):
        startup_check.require_startup_enabled()


def test_startup_blocks_when_the_worker_times_out(monkeypatch):
    def timed_out(*args, **kwargs):
        raise TimeoutError

    monkeypatch.setattr(startup_check, 'build_opener', lambda handler: SimpleNamespace(open=timed_out))
    with pytest.raises(startup_check.StartupCheckError, match='could not verify startup'):
        startup_check.require_startup_enabled()


def test_network_supervisor_does_not_restart_a_blocked_worker(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'scripts'))
    from scripts import watch_network

    launches = []

    def start_worker(command, **kwargs):
        launches.append(command)
        return SimpleNamespace(wait=lambda: startup_check.STARTUP_BLOCKED,
                               poll=lambda: startup_check.STARTUP_BLOCKED)

    monkeypatch.setattr(watch_network.subprocess, 'Popen', start_worker)
    assert watch_network.supervise(['worker']) == startup_check.STARTUP_BLOCKED
    assert launches == [['worker']]


def test_periodic_check_blocks_requests_and_recovers(tmp_path, monkeypatch):
    checks = []
    replies = iter([True, False, True])

    def check():
        checks.append(True)
        if not next(replies):
            raise startup_check.StartupCheckError('disabled')

    monkeypatch.setattr('app.require_startup_enabled', check)
    monkeypatch.setattr(startup_check, 'require_startup_enabled', check)
    app = create_app(tmp_path / 'periodic.sqlite3', FakeEngine())
    guard = next(cell.cell_contents for cell in app.before_request_funcs[None][0].__closure__
                 if isinstance(cell.cell_contents, startup_check.PeriodicStartupCheck))

    class RunOnce:
        def __init__(self):
            self.calls = 0

        def wait(self, seconds):
            assert seconds == 600
            self.calls += 1
            return self.calls > 1

    guard.stopped.set()
    guard.stopped = RunOnce()
    guard.run()
    response = app.test_client().get('/')
    assert response.status_code == 503
    assert response.json['error'] == 'Error in startup procedure, please contact Aarush'
    guard.stopped = RunOnce()
    guard.run()
    assert app.test_client().get('/').status_code == 200
    assert len(checks) == 3
