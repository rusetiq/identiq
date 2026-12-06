"""Check the hosted Identiq switch before opening the local server."""
from http.client import HTTPException
from threading import Event, Thread
from urllib.request import HTTPRedirectHandler, Request, build_opener

CHECK_URL = 'https://identiq.rstq.tech/check'
STARTUP_BLOCKED = 78


class StartupCheckError(RuntimeError):
    pass


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def require_startup_enabled():
    request = Request(CHECK_URL, headers={
        'Accept': 'application/json', 'Cache-Control': 'no-cache', 'User-Agent': 'Identiq/1.0',
    })
    unavailable = f'Identiq could not verify startup at {CHECK_URL}. Check the internet connection and try again.'
    try:
        with build_opener(_NoRedirect()).open(request, timeout=5) as response:
            if response.status != 200:
                raise StartupCheckError(unavailable)
            body = response.read(65)
    except (OSError, HTTPException) as error:
        raise StartupCheckError(unavailable) from error

    if len(body) <= 64:
        value = body.strip(b' \t\r\n')
        if value == b'true':
            return
        if value == b'false':
            raise StartupCheckError('Error in startup procedure, please contact Aarush')
    raise StartupCheckError(f'Identiq received an invalid startup response from {CHECK_URL}.')


class PeriodicStartupCheck:
    """Refresh the hosted switch while the server is running."""

    def __init__(self, interval=600):
        self.interval = interval
        self.enabled = Event()
        self.enabled.set()
        self.stopped = Event()

    def start(self):
        Thread(target=self.run, name='startup-check', daemon=True).start()

    def run(self):
        while not self.stopped.wait(self.interval):
            try:
                require_startup_enabled()
            except StartupCheckError:
                self.enabled.clear()
            else:
                self.enabled.set()
