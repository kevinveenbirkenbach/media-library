import sys
import urllib.request

PATH = "/healthz"
BODY = b"ok"


def probe(port: int) -> int:
    """Args:
        port: the loopback port the app listens on.

    Returns:
        0 when GET PATH answers 2xx with exactly BODY, else 1.
    """
    direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with direct.open(f"http://127.0.0.1:{port}{PATH}", timeout=2) as response:
            body = response.read(len(BODY) + 1)
    except OSError as error:
        print(f"healthcheck failed: {error}", file=sys.stderr)
        return 1
    if body != BODY:
        print(f"healthcheck failed: unexpected body {body!r}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(probe(int(sys.argv[1])))
