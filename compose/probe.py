"""Args: argv[1] http URL. Prints the body when the URL answers 200, else exits 1."""
import http.client
import sys
import urllib.parse

url = urllib.parse.urlsplit(sys.argv[1])
if url.scheme != "http" or not url.hostname:
    sys.exit(f"probe takes an http URL, got {sys.argv[1]!r}")
connection = http.client.HTTPConnection(url.hostname, url.port or 80, timeout=5)
connection.request("GET", url.path + (f"?{url.query}" if url.query else ""), headers={"Host": "localhost"})
response = connection.getresponse()
if response.status != 200:
    sys.exit(f"{sys.argv[1]} answered {response.status}")
print(response.read().decode())
