"""Plasma box mode: Emberburn behaves as one network box that a Plasma controller manages.

It makes the same calls a real box's config agent makes, on the same cadence, so a Plasma controller (the old one, or the Go one behind
its front gate) can be exercised end to end with no real box at risk:

  register    POST /controller/register/                  once, with the organization's shared secret; the answer carries the
                                                           device id and key, kept in the state file so a restart does not register again
  update-info POST /controller/update-info/<id>/           model, OS and system, after registering
  checksum    GET  /controller/checksum/<id>/?key=         every interval
  download    GET  /controller/download-config/<id>/?key=  only when the checksum changed
  report      POST /controller/report-status/<id>/         "applied" once the config is unpacked, "error" if it cannot be

The "apply" step unpacks the downloaded archive into a directory under the state path. It never touches the host's own files, so the mode is
safe next to everything else Emberburn does. The mode is inert unless PLASMA_BOX_URL and PLASMA_BOX_SECRET are set (or the device already has
an id and key in the state file); it needs an organization's secret to exist, so it cannot be on by default.

Standard library only. No key or secret is ever written to a log line.
"""

import hashlib
import io
import json
import logging
import os
import tarfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_INTERVAL = 300
DEFAULT_BOOT_DELAY = 120
USER_AGENT = "emberburn-plasma-box"


class PlasmaBoxError(Exception):
    """A call to the controller failed in a way the box reports and retries."""


def _safe_members(tar):
    """Yield the archive's members, refusing anything that would land outside the target directory."""
    for m in tar.getmembers():
        name = m.name
        if name.startswith("/") or ".." in name.split("/") or not (m.isfile() or m.isdir()):
            raise PlasmaBoxError("archive member %r is not a plain file under the config directory" % name)
        yield m


class PlasmaBox:
    def __init__(self, url, secret=None, name="emberburn-box", mac="02:00:00:00:00:01", state_dir="/app/data/plasma-box",
                 interval=DEFAULT_INTERVAL, boot_delay=DEFAULT_BOOT_DELAY, model="Emberburn simulated box", os_name="Emberburn",
                 system="simulator", logger=None, timeout=15):
        self.url = url.rstrip("/")
        self.secret = secret
        self.name = name
        self.mac = mac
        self.state_dir = state_dir
        self.interval = interval
        self.boot_delay = boot_delay
        self.model, self.os_name, self.system = model, os_name, system
        self.log = logger or logging.getLogger("plasma_box")
        self.timeout = timeout
        self._stop = threading.Event()
        self._thread = None
        self.uuid = None
        self._key = None
        self.checksum = ""
        self.counters = {"register": 0, "update-info": 0, "checksum": 0, "download": 0, "report": 0, "errors": 0}
        self._load_state()

    # -- state

    @property
    def _state_path(self):
        return os.path.join(self.state_dir, "state.json")

    def _load_state(self):
        try:
            with open(self._state_path) as f:
                s = json.load(f)
            self.uuid, self._key, self.checksum = s.get("uuid"), s.get("key"), s.get("checksum", "")
        except FileNotFoundError:
            pass
        except (ValueError, OSError) as e:
            self.log.error("plasma-box: state file unreadable, starting as a new box: %s", e)

    def _save_state(self):
        os.makedirs(self.state_dir, exist_ok=True)
        tmp = self._state_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"uuid": self.uuid, "key": self._key, "checksum": self.checksum}, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self._state_path)

    # -- calls

    def _request(self, method, path, params=None, form=None):
        if params:
            path += "?" + urllib.parse.urlencode(params)
        data = urllib.parse.urlencode(form).encode() if form is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()
        except (urllib.error.URLError, OSError) as e:
            raise PlasmaBoxError("controller unreachable: %s" % e)

    def _note(self, call, status):
        # The path holds the device id and the query holds the key, so only the call name and the status are logged.
        self.log.info("plasma-box %s %s", call, status)

    def register(self):
        if not self.secret:
            raise PlasmaBoxError("no registration secret and no saved device")
        status, body = self._request("POST", "/controller/register/", form={
            "secret": self.secret, "name": self.name, "mac_address": self.mac, "backend": "netjsonconfig.OpenWrt",
            "model": self.model, "os": self.os_name, "system": self.system})
        self.counters["register"] += 1
        self._note("register", status)
        if status != 201:
            raise PlasmaBoxError("registration refused: %d" % status)
        fields = dict(line.split(": ", 1) for line in body.decode().splitlines() if ": " in line)
        if "uuid" not in fields or "key" not in fields:
            raise PlasmaBoxError("registration answer has no uuid and key")
        self.uuid, self._key = fields["uuid"], fields["key"]
        self.checksum = ""
        self._save_state()

    def update_info(self):
        status, _ = self._request("POST", "/controller/update-info/%s/" % self.uuid, form={
            "key": self._key, "model": self.model, "os": self.os_name, "system": self.system})
        self.counters["update-info"] += 1
        self._note("update-info", status)
        if status != 200:
            raise PlasmaBoxError("update-info refused: %d" % status)

    def _remote_checksum(self):
        status, body = self._request("GET", "/controller/checksum/%s/" % self.uuid, params={"key": self._key})
        self.counters["checksum"] += 1
        self._note("checksum", status)
        if status != 200:
            raise PlasmaBoxError("checksum refused: %d" % status)
        return body.decode().strip()

    def _download(self):
        status, body = self._request("GET", "/controller/download-config/%s/" % self.uuid, params={"key": self._key})
        self.counters["download"] += 1
        self._note("download-config", status)
        if status != 200:
            raise PlasmaBoxError("download refused: %d" % status)
        return body

    def _report(self, status_value):
        status, _ = self._request("POST", "/controller/report-status/%s/" % self.uuid, form={"key": self._key, "status": status_value})
        self.counters["report"] += 1
        self._note("report-status %s" % status_value, status)

    def _apply(self, archive):
        """Unpack the archive under <state>/config, replacing the previous one. Raises PlasmaBoxError for a bad archive."""
        target = os.path.join(self.state_dir, "config")
        staging = target + ".new"
        try:
            with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
                members = list(_safe_members(tar))
                os.makedirs(staging, exist_ok=True)
                for m in members:
                    tar.extract(m, staging, filter="data")
        except (tarfile.TarError, OSError, EOFError) as e:
            raise PlasmaBoxError("archive does not unpack: %s" % e)
        if os.path.isdir(target):
            old = target + ".old"
            if os.path.isdir(old):
                import shutil
                shutil.rmtree(old)
            os.replace(target, old)
        os.replace(staging, target)

    def poll(self):
        """One round, as a box does it: ask for the checksum, fetch and apply a changed config, report."""
        if not self.uuid:
            self.register()
            self.update_info()
        remote = self._remote_checksum()
        if remote == self.checksum:
            return False
        archive = self._download()
        if hashlib.md5(archive).hexdigest() != remote:
            self._report("error")
            raise PlasmaBoxError("downloaded archive does not hash to the checksum")
        try:
            self._apply(archive)
        except PlasmaBoxError:
            self._report("error")
            raise
        self.checksum = remote
        self._save_state()
        self._report("applied")
        return True

    # -- lifecycle

    def _run(self):
        if self._stop.wait(self.boot_delay):
            return
        while not self._stop.is_set():
            try:
                self.poll()
            except PlasmaBoxError as e:
                self.counters["errors"] += 1
                self.log.warning("plasma-box: %s", e)
            if self._stop.wait(self.interval):
                return

    def start(self):
        self._thread = threading.Thread(target=self._run, name="plasma-box", daemon=True)
        self._thread.start()
        self.log.info("plasma-box: started as %s, interval %ss", self.name, self.interval)

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def status(self):
        return {"registered": bool(self.uuid), "device": self.uuid, "checksum": self.checksum, "counters": dict(self.counters)}


def from_env(logger=None, env=None):
    """Build a PlasmaBox from PLASMA_BOX_* variables, or return None when the mode is not configured."""
    env = os.environ if env is None else env
    url = env.get("PLASMA_BOX_URL", "").strip()
    if not url:
        return None
    return PlasmaBox(
        url, secret=env.get("PLASMA_BOX_SECRET") or None, name=env.get("PLASMA_BOX_NAME", "emberburn-box"),
        mac=env.get("PLASMA_BOX_MAC", "02:00:00:00:00:01"), state_dir=env.get("PLASMA_BOX_STATE", "/app/data/plasma-box"),
        interval=float(env.get("PLASMA_BOX_INTERVAL", DEFAULT_INTERVAL)), boot_delay=float(env.get("PLASMA_BOX_BOOT_DELAY", DEFAULT_BOOT_DELAY)),
        logger=logger)


def start_from_env(logger=None, env=None):
    box = from_env(logger, env)
    if box is not None:
        box.start()
    return box
