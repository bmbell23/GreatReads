"""Stand-in for the GreatReads server on the CI Mac, which can't reach the real one.

Pages report back by fetching /js-ok and /reader-ok, so the log proves the app
connected over plain http, rendered the page and ran its JavaScript. `h` is the
page's height: it grows when the app hides the clock. A page moves on when the test
script creates the file named in its /go/ poll.
"""
import http.server
import os

STYLE = b"""<!doctype html><meta name=viewport content="width=device-width">
<style>html,body{background:#123b2a;color:#fff;font:20px system-ui;padding:1em}</style>"""
NEXT = b"""const next = (file, url) => setInterval(async () => {
  if (await (await fetch('/go/' + file)).text() === 'yes') location = url }, 500);"""

PAGES = {
    "/greatreads/": STYLE + b"""<h1>GreatReads stub</h1><p id=s>script not run</p><script>""" + NEXT + b"""
Android.setDarkPage(true);
setTimeout(() => fetch('/js-ok?h=' + innerHeight).then(() => s.textContent = 'script ran, server answered'), 1500);
next('reader', '/reader.html?book=1');</script>""",
    # Leaves without tidying up, so the app has to.
    "/reader.html": STYLE + b"""<h1>Reader stub</h1><p>The clock should be hidden.</p><script>""" + NEXT + b"""
Android.keepScreenOn(true);
Android.setBrightness(0.4);
setTimeout(() => fetch('/reader-ok?h=' + innerHeight), 1500);
next('leave', '/left');</script>""",
    "/left": STYLE + b"""<h1>Left the book</h1><p>The clock should be back.</p>
<script>setTimeout(() => fetch('/left-ok?h=' + innerHeight), 1500);</script>""",
}


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?")[0]
        body = PAGES.get(path, b"ok")
        if path.startswith("/go/"):
            body = b"yes" if os.path.exists("go-" + os.path.basename(path)) else b"no"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        if not self.path.startswith("/go/"):
            super().log_message(*args)


http.server.ThreadingHTTPServer(("100.69.184.113", 8090), Handler).serve_forever()
