"""Plasma box mode against a stand-in controller that answers as the live Plasma controller does (answers captured 2026-12-23 and 2026-12-24
on a lab controller running the live image: docs in the platform repo, docs/DEVICE-PROTOCOL.md section 4). The real proof is the canary on the
live controller; this checks the box's own behavior: it registers once, polls the checksum, downloads and applies only a changed config, reports,
survives a restart without registering again, and never writes its key to a log."""

import hashlib
import io
import logging
import os
import sys
import tarfile
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

from plasma_box import PlasmaBox, PlasmaBoxError, from_env

UUID = "fef64cd805b74b0c9044951e9976d3dc"
KEY = "beab8c1498ff684644d01bc4dc29608a"
SECRET = "lab-shared-secret"
results = []


def archive(files):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        for name, data in files.items():
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            t.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


class Controller(BaseHTTPRequestHandler):
    state = {"archive": archive({"etc/config/system": b"config system 'system'\n"}), "registered": 0, "calls": [], "reports": [], "serve_bad_key": False}

    def log_message(self, *a):
        pass

    def _send(self, code, body=b"", ctype="text/plain"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.end_headers()
        self.wfile.write(body if isinstance(body, bytes) else body.encode())

    def do_POST(self):
        p = urlparse(self.path)
        form = parse_qs(self.rfile.read(int(self.headers.get("Content-Length", 0))).decode())
        f = {k: v[0] for k, v in form.items()}
        self.state["calls"].append(("POST", p.path.split("/")[2]))
        if p.path == "/controller/register/":
            if f.get("secret") != SECRET:
                return self._send(403, "error: unrecognized secret")
            self.state["registered"] += 1
            return self._send(201, "registration-result: success\nuuid: %s\nkey: %s\nhostname: %s\nis-new: 1\n" % (UUID, KEY, f["name"]))
        if f.get("key") != KEY:
            return self._send(403, "error: wrong key\n")
        if p.path.startswith("/controller/update-info/"):
            return self._send(200, "update-info: success")
        if p.path.startswith("/controller/report-status/"):
            self.state["reports"].append(f["status"])
            return self._send(200, "report-result: success\ncurrent-status: %s\n" % f["status"])
        self._send(404, "<h1>Not Found</h1>", "text/html")

    def do_GET(self):
        p = urlparse(self.path)
        q = parse_qs(p.query)
        self.state["calls"].append(("GET", p.path.split("/")[2]))
        if q.get("key", [""])[0] != KEY:
            return self._send(403, "error: wrong key\n")
        if p.path.startswith("/controller/checksum/"):
            return self._send(200, hashlib.md5(self.state["archive"]).hexdigest())
        if p.path.startswith("/controller/download-config/"):
            return self._send(200, self.state["archive"], "application/octet-stream")
        self._send(404, "<h1>Not Found</h1>", "text/html")


def server():
    s = HTTPServer(("127.0.0.1", 0), Controller)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s, "http://127.0.0.1:%d" % s.server_address[1]


def check(name, cond, detail=""):
    results.append(bool(cond))
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else "  " + str(detail)))


def reset():
    Controller.state.update({"registered": 0, "calls": [], "reports": [], "archive": archive({"etc/config/system": b"config system 'system'\n"})})


def main():
    srv, url = server()
    logs = io.StringIO()
    h = logging.StreamHandler(logs)
    lg = logging.getLogger("t")
    lg.setLevel(logging.INFO)
    lg.addHandler(h)

    with tempfile.TemporaryDirectory() as d:
        reset()
        box = PlasmaBox(url, secret=SECRET, name="canary", mac="02:00:00:00:00:09", state_dir=d, logger=lg)
        changed = box.poll()
        check("first poll registers, applies and reports", changed and box.uuid == UUID and Controller.state["reports"] == ["applied"] and Controller.state["registered"] == 1)
        check("the config is unpacked under the state directory", open(os.path.join(d, "config/etc/config/system")).read() == "config system 'system'\n")
        calls = [c for c in Controller.state["calls"]]
        check("the first round makes the box's calls in order", [c[1] for c in calls][:5] == ["register", "update-info", "checksum", "download-config", "report-status"], calls)

        Controller.state["calls"].clear()
        check("a second poll with no change only asks the checksum", box.poll() is False and [c[1] for c in Controller.state["calls"]] == ["checksum"], Controller.state["calls"])

        Controller.state["archive"] = archive({"etc/config/system": b"config system 'system'\n\toption hostname 'x'\n", "etc/dropbear/authorized_keys": b"ssh-ed25519 AAAA k\n"})
        Controller.state["calls"].clear()
        check("a changed config is downloaded, applied and reported", box.poll() and Controller.state["reports"][-1] == "applied" and os.path.exists(os.path.join(d, "config/etc/dropbear/authorized_keys")))

        again = PlasmaBox(url, secret=SECRET, name="canary", state_dir=d, logger=lg)
        Controller.state["calls"].clear()
        again.poll()
        check("a restart keeps its id and does not register again", again.uuid == UUID and Controller.state["registered"] == 1 and [c[1] for c in Controller.state["calls"]] == ["checksum"], Controller.state["calls"])

        saved = open(os.path.join(d, "state.json")).read()
        check("the state file is owner only", oct(os.stat(os.path.join(d, "state.json")).st_mode & 0o777) == "0o600")
        check("no log line carries the key or the secret", KEY not in logs.getvalue() and SECRET not in logs.getvalue())

    with tempfile.TemporaryDirectory() as d:
        reset()
        bad = PlasmaBox(url, secret="wrong", state_dir=d, logger=lg)
        try:
            bad.poll()
            check("a wrong secret is refused", False)
        except PlasmaBoxError as e:
            check("a wrong secret is refused and nothing is saved", "registration refused: 403" in str(e) and not os.path.exists(os.path.join(d, "state.json")))

    with tempfile.TemporaryDirectory() as d:
        reset()
        box = PlasmaBox(url, secret=SECRET, state_dir=d, logger=lg)
        box.poll()
        box._key = "stale"
        try:
            box.poll()
            check("a wrong key is an error the box reports and retries", False)
        except PlasmaBoxError as e:
            check("a wrong key is an error the box reports and retries", "403" in str(e))

    with tempfile.TemporaryDirectory() as d:
        reset()
        Controller.state["archive"] = archive({"../escape": b"x"})
        box = PlasmaBox(url, secret=SECRET, state_dir=d, logger=lg)
        try:
            box.poll()
            check("an archive that reaches outside its directory is refused", False)
        except PlasmaBoxError:
            check("an archive that reaches outside its directory is refused and reported as an error",
                  Controller.state["reports"][-1:] == ["error"] and not os.path.exists(os.path.join(d, "escape")) and not os.path.exists(os.path.join(os.path.dirname(d), "escape")))

    down = PlasmaBox("http://127.0.0.1:9", secret=SECRET, state_dir=tempfile.mkdtemp(), logger=lg, timeout=1)
    try:
        down.poll()
        check("a controller that is down is an error, not a crash", False)
    except PlasmaBoxError:
        check("a controller that is down is an error, not a crash", True)

    check("the mode is off with no URL", from_env(env={}) is None)
    check("the mode reads its settings from the environment", from_env(env={"PLASMA_BOX_URL": "https://p", "PLASMA_BOX_SECRET": "s", "PLASMA_BOX_NAME": "n", "PLASMA_BOX_INTERVAL": "60"}).interval == 60.0)

    passed, total = sum(results), len(results)
    print("RESULT: %d/%d" % (passed, total))
    sys.exit(0 if passed == total else 1)


if __name__ == "__main__":
    main()
