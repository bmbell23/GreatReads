"""Stand-in for the GreatReads server on the CI Mac, which can't reach the real one.

The page's script calls /js-ok, so the log proves the app connected over plain
http, rendered the page and ran its JavaScript.
"""
import http.server

PAGE = b"""<!doctype html><meta name=viewport content="width=device-width">
<style>html,body{background:#123b2a;color:#fff;font:20px system-ui;padding:1em}</style>
<h1>GreatReads stub</h1><p id=s>script not run</p>
<script>fetch('/js-ok').then(()=>s.textContent='script ran, server answered')</script>"""


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(PAGE if self.path == "/greatreads/" else b"ok")


http.server.ThreadingHTTPServer(("100.69.184.113", 8090), Handler).serve_forever()
