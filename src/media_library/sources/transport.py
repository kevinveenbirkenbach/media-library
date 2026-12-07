import http.client
import socket
import ssl
import threading
import urllib.request
from contextlib import suppress

READ_SECONDS = 120


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # urllib copies the Authorization header to any redirect target, so a redirect from the share would leak the
    # Basic credentials to another host or to cleartext http; a 3xx answer raises HTTPError instead.
    def redirect_request(self, *_args, **_kwargs):
        return None


class _Watchdog:
    def connect(self):
        self._expired = False
        self._timer = threading.Timer(READ_SECONDS, self._expire)
        self._timer.daemon = True
        self._timer.start()
        try:
            super().connect()
        except BaseException:
            self._timer.cancel()
            raise

    def _expire(self):
        self._expired = True
        with suppress(OSError, AttributeError):
            self.sock.shutdown(socket.SHUT_RDWR)

    def getresponse(self):
        try:
            response = super().getresponse()
        finally:
            self._timer.cancel()
        if self._expired:
            response.close()
            raise TimeoutError(f"answer headers took longer than {READ_SECONDS} s")
        response.answer_socket = self.sock
        return response

    def close(self):
        with suppress(AttributeError):
            self._timer.cancel()
        super().close()


class _HTTPConnection(_Watchdog, http.client.HTTPConnection):
    pass


class _HTTPSConnection(_Watchdog, http.client.HTTPSConnection):
    pass


class _HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_HTTPConnection, req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_HTTPSConnection, req, context=TLS)


TLS = ssl.create_default_context()
OPENER = urllib.request.build_opener(_NoRedirect, _HTTPHandler, _HTTPSHandler)
