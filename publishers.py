#!/usr/bin/env python3
"""
Data Publishers for OPC UA Server
Supports publishing tag data to multiple protocols: MQTT, REST API, WebSockets, etc.

Author: Your Friendly Neighborhood Engineer
License: EmberNet Source License Agreement 1.0 (LicenseRef-EmberNet-Source-1.0)
"""

import ast
import importlib
import inspect
import json
import logging
import operator
import re
import os
import secrets
import socket
import threading
import time
import requests  # For HTTP requests (Slack webhooks, etc.)
from abc import ABC, abstractmethod
from typing import Dict, Any, Optional, List, Tuple
import paho.mqtt.client as mqtt
from flask import Flask, jsonify, request
from urllib.parse import quote
from flask_cors import CORS

import embernet_signin
import protocols
from version import __version__

try:
    import pysparkplug as sparkplug
    SPARKPLUG_AVAILABLE = True
except ImportError:
    SPARKPLUG_AVAILABLE = False

try:
    from kafka import KafkaProducer
    KAFKA_AVAILABLE = True
except ImportError:
    KAFKA_AVAILABLE = False

try:
    import pika
    AMQP_AVAILABLE = True
except ImportError:
    AMQP_AVAILABLE = False

try:
    from websocket_server import WebsocketServer
    WEBSOCKET_AVAILABLE = True
except ImportError:
    WEBSOCKET_AVAILABLE = False

import struct
import asyncio

# pymodbus 3.16 deprecated the datastore classes this publisher was written against
# (ModbusSlaveContext, ModbusServerContext(slaves=...), device.setValues) and then
# dropped their methods, and moved ModbusDeviceIdentification to pymodbus.pdu.device.
# On 3.16 the old imports raised ImportError, MODBUS_AVAILABLE went False and the
# publisher never started, with only a "library not available" warning. It uses the
# SimDevice / SimData model and ModbusTcpServer.async_setValues now, which is the
# supported API (https://pymodbus.readthedocs.io/en/dev/source/upgrade_40.html).
# requirements.txt pins pymodbus to the range this was checked against.
try:
    from pymodbus.server import ModbusTcpServer
    from pymodbus.simulator import DataType, SimData, SimDevice
    from pymodbus.pdu.device import ModbusDeviceIdentification
    try:
        from pymodbus.pdu.device import ModbusControlBlock
    except ImportError:  # pymodbus 3.16 takes the identity on the SimDevice itself
        ModbusControlBlock = None
    MODBUS_AVAILABLE = True
except ImportError as _modbus_import_error:
    MODBUS_AVAILABLE = False
    MODBUS_IMPORT_ERROR = str(_modbus_import_error)

try:
    from opcua import Client as OPCUAClient
    from opcua import ua
    OPCUA_CLIENT_AVAILABLE = True
except ImportError:
    OPCUA_CLIENT_AVAILABLE = False

try:
    import graphene
    GRAPHQL_AVAILABLE = True
except ImportError:
    GRAPHQL_AVAILABLE = False

try:
    from influxdb_client import InfluxDBClient, Point, WritePrecision
    from influxdb_client.client.write_api import SYNCHRONOUS
    INFLUXDB_AVAILABLE = True
except ImportError:
    INFLUXDB_AVAILABLE = False

# Email and notification libraries (mostly built-in)
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from datetime import datetime, timedelta
from collections import deque

try:
    from twilio.rest import Client as TwilioClient
    TWILIO_AVAILABLE = True
except ImportError:
    TWILIO_AVAILABLE = False

try:
    from prometheus_client import Counter, Gauge, Histogram, Info, generate_latest, REGISTRY
    PROMETHEUS_AVAILABLE = True
except ImportError:
    PROMETHEUS_AVAILABLE = False

import sqlite3
import threading
import random
import re
import math
from typing import Callable


class ConnectionBackoff:
    """
    Paces retries against an endpoint that is not answering.

    A dead endpoint used to be retried at the scan rate — one attempt per tag,
    per scan, for as long as it stayed dead. This spaces the attempts out
    instead: `initial` seconds, doubling up to `maximum`, so a broker that is
    gone for an hour costs a couple of dozen attempts rather than a hundred
    thousand.

    The wait carries jitter because EmberBurn runs on a fleet of edge nodes
    pointed at the same broker. Without it, every gateway that lost that broker
    retries on the same tick and they all pile back on at the same instant when
    it returns.
    """

    def __init__(self, initial: float = 1.0, maximum: float = 60.0,
                 factor: float = 2.0, jitter: float = 0.2):
        self.initial = float(initial)
        self.maximum = float(maximum)
        self.factor = float(factor)
        self.jitter = float(jitter)
        self.failures = 0
        # Monotonic deadline for the next attempt. 0 means "try immediately",
        # which is what a freshly reset backoff should do.
        self._next_attempt = 0.0

    @property
    def delay(self) -> float:
        """The current wait between attempts, before jitter is applied."""
        if self.failures <= 0:
            return self.initial
        return min(self.initial * (self.factor ** (self.failures - 1)),
                   self.maximum)

    def ready(self) -> bool:
        """True once enough time has passed to try again."""
        return time.monotonic() >= self._next_attempt

    def fail(self) -> float:
        """Record a failed attempt, arm the next one, and return the wait."""
        self.failures += 1
        wait = self.delay
        if self.jitter:
            wait += wait * self.jitter * (random.random() * 2 - 1)
        wait = max(0.0, wait)
        self._next_attempt = time.monotonic() + wait
        return wait

    def reset(self):
        """Success, or a fresh outage — the next failure starts from scratch."""
        self.failures = 0
        self._next_attempt = 0.0


class ErrorThrottle:
    """
    Collapses a repeating error into one log line per state change.

    Every publisher exception used to get its own line. That is one line per
    tag, per scan: when a broker died during a 90-tag scan cycle it produced
    63,720 identical lines in half an hour, which buries the one line that
    explains what actually broke and keeps an edge node's CPU and disk busy
    doing it.

    So: log the first failure, stay quiet while nothing changes, emit a count
    every `summary_interval` so an ongoing outage stays visible, and log once
    more when it clears. A *different* message counts as a state change and is
    logged immediately — a target that goes from "connection refused" to
    "authentication failed" is telling you something new.

    Suppression is log-only. Callers still record their Prometheus error
    counters on every single failure, so the metrics stay exact no matter how
    quiet the logs get.
    """

    def __init__(self, logger: logging.Logger, summary_interval: float = 60.0):
        self.logger = logger
        self.summary_interval = float(summary_interval)
        self._state: Dict[str, Dict[str, Any]] = {}
        self._lock = threading.Lock()

    def record(self, key: str, message: str):
        """Note a failure against `key`, logging only when it is worth a line."""
        now = time.monotonic()

        with self._lock:
            state = self._state.get(key)

            if state is None or state["message"] != message:
                # A changed message earns its own line, but it is still the same
                # unbroken run of failures — carry the running total forward so
                # the recovery line reports what the outage really cost.
                total = state["total"] + 1 if state is not None else 1
                self._state[key] = {
                    "message": message,
                    "suppressed": 0,
                    "total": total,
                    "last_log": now,
                }
                self.logger.error(message)
                return

            state["suppressed"] += 1
            state["total"] += 1

            since = now - state["last_log"]
            if since < self.summary_interval:
                return

            suppressed = state["suppressed"]
            state["suppressed"] = 0
            state["last_log"] = now

        self.logger.error(
            f"{message} — still failing, {suppressed} further occurrence(s) "
            f"in the last {since:.0f}s"
        )

    def clear(self, key: str):
        """Note a success against `key`, logging recovery if it had been failing."""
        # Fast path: nothing is failing, which is the normal case and runs once
        # per tag per publisher per scan. Do not take the lock for it.
        if key not in self._state:
            return

        with self._lock:
            state = self._state.pop(key, None)

        if state is not None:
            self.logger.info(
                f"{key} recovered after {state['total']} consecutive error(s)"
            )


class DataPublisher(ABC):
    """Base class for all data publishers."""
    
    def __init__(self, config: Dict[str, Any], logger: Optional[logging.Logger] = None):
        """
        Initialize the data publisher.
        
        Args:
            config: Publisher-specific configuration
            logger: Logger instance
        """
        self.config = config
        self.enabled = config.get("enabled", False)
        self.logger = logger or logging.getLogger(self.__class__.__name__)
        self.running = False

        # Populated by OPCUAServer._setup_tag_metadata() before start_all().
        # Declared here so every publisher can rely on it existing: the server
        # used to discover targets by probing for 'tag_cache' or 'tags_data',
        # which silently skipped any publisher that happened to name its store
        # something else. GraphQL and Sparkplug B were both missed that way.
        self.tag_metadata: Dict[str, Any] = {}

        # Set by a publisher that is enabled but currently cannot deliver — a
        # Sparkplug link waiting on a dead broker, say. None means "delivering".
        #
        # publish_to_all needs this to tell a drop apart from a delivery, and it
        # cannot infer it: a paused publish returns instead of raising, so from
        # there it is indistinguishable from a successful one. 4.1.20 got that
        # wrong in both directions — every dropped tag was counted as a
        # published message, so a dead broker read as ~45 healthy messages a
        # second, and the first drop logged a "recovered" line.
        self.unavailable_reason: Optional[str] = None

    @abstractmethod
    def start(self):
        """Start the publisher."""
        pass
    
    @abstractmethod
    def stop(self):
        """Stop the publisher."""
        pass
    
    @abstractmethod
    def publish(self, tag_name: str, value: Any, timestamp: Optional[float] = None):
        """
        Publish a tag value.
        
        Args:
            tag_name: Name of the tag
            value: Tag value
            timestamp: Optional timestamp
        """
        pass


class MQTTPublisher(DataPublisher):
    """MQTT Publisher for tag data."""
    
    def __init__(self, config: Dict[str, Any], logger: Optional[logging.Logger] = None):
        super().__init__(config, logger)
        self.client = None
        self.connected = False
        
    def on_connect(self, client, userdata, flags, rc):
        """Callback for when the client receives a CONNACK response."""
        if rc == 0:
            self.connected = True
            self.logger.info("Connected to MQTT broker successfully")
            
            # Subscribe to command topics if configured
            command_topic = self.config.get("command_topic")
            if command_topic:
                client.subscribe(f"{command_topic}/#")
                self.logger.info(f"Subscribed to command topic: {command_topic}/#")
        else:
            self.logger.error(f"Failed to connect to MQTT broker, return code {rc}")
            self.connected = False
    
    def on_disconnect(self, client, userdata, rc):
        """Callback for when the client disconnects."""
        self.connected = False
        if rc != 0:
            self.logger.warning(f"Unexpected MQTT disconnection (rc={rc}). Attempting to reconnect...")
    
    def on_message(self, client, userdata, msg):
        """Callback for when a PUBLISH message is received."""
        try:
            topic = msg.topic
            payload = msg.payload.decode()
            self.logger.info(f"Received MQTT message on {topic}: {payload}")
            
            # Parse the command (could be used for write-back to OPC UA)
            # Format: command_topic/tag_name -> value
            if hasattr(self, 'command_callback'):
                tag_name = topic.split('/')[-1]
                self.command_callback(tag_name, payload)
                
        except Exception as e:
            self.logger.error(f"Error processing MQTT message: {e}")
    
    def start(self):
        """Start the MQTT publisher."""
        if not self.enabled:
            self.logger.info("MQTT publisher is disabled")
            return
        
        try:
            broker = self.config.get("broker", "localhost")
            port = self.config.get("port", 1883)
            client_id = self.config.get("client_id", "opcua_server")
            
            self.client = mqtt.Client(client_id=client_id)
            self.client.on_connect = self.on_connect
            self.client.on_disconnect = self.on_disconnect
            self.client.on_message = self.on_message
            
            # Set username/password if provided
            username = self.config.get("username")
            password = self.config.get("password")
            if username and password:
                self.client.username_pw_set(username, password)
            
            # Configure TLS if specified
            use_tls = self.config.get("use_tls", False)
            if use_tls:
                ca_certs = self.config.get("ca_certs")
                self.client.tls_set(ca_certs=ca_certs)
            
            self.logger.info(f"Connecting to MQTT broker at {broker}:{port}")
            self.client.connect(broker, port, keepalive=60)
            self.client.loop_start()
            self.running = True
            
        except Exception as e:
            self.logger.error(f"Failed to start MQTT publisher: {e}")
            self.running = False
    
    def stop(self):
        """Stop the MQTT publisher."""
        if self.client and self.running:
            self.client.loop_stop()
            self.client.disconnect()
            self.running = False
            self.logger.info("MQTT publisher stopped")
    
    def publish(self, tag_name: str, value: Any, timestamp: Optional[float] = None):
        """
        Publish tag value to MQTT.
        
        Args:
            tag_name: Name of the tag
            value: Tag value
            timestamp: Optional timestamp
        """
        if not self.enabled or not self.connected:
            return
        
        try:
            topic_prefix = self.config.get("topic_prefix", "opcua")
            topic = f"{topic_prefix}/{tag_name}"
            
            # Create payload
            payload_format = self.config.get("payload_format", "json")
            
            if payload_format == "json":
                payload_data = {
                    "tag": tag_name,
                    "value": value,
                    "timestamp": timestamp or time.time()
                }
                payload = json.dumps(payload_data)
            else:
                # Simple string format
                payload = str(value)
            
            qos = self.config.get("qos", 0)
            retain = self.config.get("retain", False)
            
            self.client.publish(topic, payload, qos=qos, retain=retain)
            self.logger.debug(f"Published to MQTT: {topic} = {payload}")
            
        except Exception as e:
            self.logger.error(f"Error publishing to MQTT: {e}")
    
    def set_command_callback(self, callback):
        """Set callback function for handling incoming commands."""
        self.command_callback = callback


_SECRET_KEY_MARKERS = ('password', 'token', 'secret', 'webhook_url', 'api_key', 'apikey')


def _redact_secrets(value):
    """
    Recursively replace credential-bearing values with a placeholder.

    Used before returning configuration over the unauthenticated REST API so a
    config export cannot leak broker passwords, InfluxDB tokens or Slack
    webhooks.
    """
    if isinstance(value, dict):
        redacted = {}
        for key, item in value.items():
            if any(marker in key.lower() for marker in _SECRET_KEY_MARKERS) and item:
                redacted[key] = '***REDACTED***'
            else:
                redacted[key] = _redact_secrets(item)
        return redacted
    if isinstance(value, list):
        return [_redact_secrets(item) for item in value]
    return value


class RingBufferLogHandler(logging.Handler):
    """
    Keeps the most recent log records in memory so the web UI can show them.

    EmberBurn logs to stdout only (see opcua_server.py), which is right for
    Kubernetes but means there is no file for the UI to read. This handler is
    what backs GET /api/logs.
    """

    def __init__(self, capacity: int = 500):
        super().__init__()
        self.records = deque(maxlen=capacity)

    def emit(self, record):
        try:
            self.records.append({
                "timestamp": record.created,
                "level": record.levelname,
                "logger": record.name,
                "message": self.format(record),
            })
        except Exception:
            # A logging handler must never raise into application code.
            self.handleError(record)


class RESTAPIPublisher(DataPublisher):
    """REST API Publisher for tag data."""

    # Methods that change server state and therefore require a token.
    _MUTATING_METHODS = frozenset({'POST', 'PUT', 'PATCH', 'DELETE'})

    # Header clients present the token in. Deliberately not 'Authorization':
    # there is no user identity here, only a shared deployment secret.
    _TOKEN_HEADER = 'X-EmberBurn-Token'

    def __init__(self, config: Dict[str, Any], logger: Optional[logging.Logger] = None):
        super().__init__(config, logger)
        self.app = Flask(__name__,
                        template_folder='templates',
                        static_folder='static')

        # CORS was previously wide open to every origin. Default to same-origin
        # (which is what the dashboard proxy needs) and let operators widen it.
        cors_origins = [
            origin.strip()
            for origin in os.getenv('EMBERBURN_CORS_ORIGINS', '').split(',')
            if origin.strip()
        ]
        if cors_origins:
            CORS(self.app, origins=cors_origins)
            self.logger.info(f"CORS restricted to: {', '.join(cors_origins)}")
        else:
            CORS(self.app, origins=[])

        self._setup_write_auth()

        self.server_thread = None
        self.tag_cache = {}
        self.write_callback = None
        self.delete_callback = None
        # Set by PublisherManager after all publishers are constructed (this
        # one is built before SQLitePersistencePublisher in initialize_publishers'
        # fixed order, so it cannot be handed a reference at __init__ time).
        # None when sqlite_persistence isn't enabled — the /history route
        # below reports that plainly rather than 500ing.
        self.sqlite_publisher = None
        # Registers a full tag definition — type, simulation model, persistence
        # — rather than just setting a value. See set_define_callback.
        self.define_callback = None
        self.persist_callback = None

        # Full gateway config, populated by PublisherManager. Distinct from
        # self.config, which holds only this publisher's own settings.
        self.runtime_config = None

        # Capture recent log output for the Config page's log viewer. Drop any
        # handler left by a previous instance so repeated construction (tests,
        # reconfiguration) does not stack duplicates on the root logger.
        root_logger = logging.getLogger()
        for handler in list(root_logger.handlers):
            if isinstance(handler, RingBufferLogHandler):
                root_logger.removeHandler(handler)

        self.log_buffer = RingBufferLogHandler()
        self.log_buffer.setFormatter(logging.Formatter('%(message)s'))
        root_logger.addHandler(self.log_buffer)

        # Register Web UI Blueprint
        try:
            from web_app import web_ui
            self.app.register_blueprint(web_ui)
            self.logger.info("EmberBurn Web UI registered")
        except ImportError as e:
            self.logger.warning(f"Web UI Blueprint not available: {e}")
        
        # Proxy-aware URL rewriting, gated on the DASHBOARD SAYING SO.
        #
        # The dashboard serves an app two ways, and they need opposite behaviour:
        #
        #   appgui subdomain   <svc>--<tenant>--<ns>--<port>.apps.embernet.ai
        #                      We are at our own root, absolute paths already
        #                      resolve, and rewriting here breaks every one.
        #   path proxy         /api/proxy?target=...  and  /api/appview?...
        #                      We are under the DASHBOARD's origin, so our
        #                      absolute paths resolve against it and 404. The
        #                      stylesheet never loads and the page paints as
        #                      unstyled HTML.
        #
        # 4.1.9 added this rewriting gated on X-Forwarded-For. 4.1.19 deleted it,
        # because that gate cannot tell the two routes apart -- Go's reverse
        # proxy sets X-Forwarded-For on BOTH -- so it was rewriting on the
        # subdomain too and the iframe rendered nothing. Deleting it fixed the
        # subdomain and silently broke the proxy route. The GATE was the bug; the
        # rewriting is still required on one of the two routes.
        #
        # X-Embernet-Proxy-Prefix is set by the dashboard ONLY on the routes that
        # serve us under its origin, and carries the exact prefix our URLs must
        # take. Absent means we are at our own root and nothing is touched.
        #
        # The prefix is no longer guessed from request.host. The old version
        # hardcoded "/api/proxy?target=http://{host}", which is a cross-repo pin
        # and is simply wrong for /api/appview, where our path travels in a query
        # parameter and therefore has to be percent-encoded.
        _ABS_URL_ATTR = re.compile(r"""\b(href|src)=("|')(/[^"']*)\2""")
        _ABS_URL_FETCH = re.compile(r"""\bfetch\((\s*)("|')(/[^"']*)\2""")

        @self.app.after_request
        def rewrite_proxy_urls(response):
            proxy_prefix = request.headers.get("X-Embernet-Proxy-Prefix")
            if not proxy_prefix:
                return response
            if not response.content_type or "text/html" not in response.content_type:
                return response
            # Streamed responses have no body to rewrite and touching them
            # raises; send_file() uses this.
            if response.direct_passthrough:
                return response

            # /api/appview carries our path in a query parameter, so it must be
            # percent-encoded. /api/proxy?target=<url> takes it inline.
            encode = proxy_prefix.endswith("path=")

            def wrap(path):
                return proxy_prefix + (quote(path, safe="") if encode else path)

            def _attr(m):
                return "%s=%s%s%s" % (m.group(1), m.group(2), wrap(m.group(3)), m.group(2))

            def _fetch(m):
                return "fetch(%s%s%s%s" % (m.group(1), m.group(2), wrap(m.group(3)), m.group(2))

            data = response.get_data(as_text=True)
            data = _ABS_URL_ATTR.sub(_attr, data)
            data = _ABS_URL_FETCH.sub(_fetch, data)
            response.set_data(data)
            return response

        # Setup API routes
        self.setup_routes()
    
    def setup_routes(self):
        """Setup Flask API routes."""
        
        @self.app.route('/api', methods=['GET'])
        @self.app.route('/', methods=['GET'])
        def index_redirect():
            """
            API index.

            Also registered at '/' as a fallback: when the web_ui blueprint is
            available it owns '/' and serves the dashboard, so this only answers
            there in API-only deployments. '/api' is the stable address for
            clients — the UI's Config page reads it for endpoint discovery.
            """
            # GraphQL runs on its own port, so it needs an absolute URL — but
            # build it from the requesting host, not "localhost", which is only
            # ever correct for a client running inside the container.
            graphql_host = request.host.split(':')[0]
            graphql_port = self.config.get("graphql_port", 5002)

            return jsonify({
                "message": "EmberBurn OPC UA Gateway API",
                "version": __version__,
                "endpoints": {
                    "ui": "/",
                    "tags": "/api/tags",
                    "publishers": "/api/publishers",
                    "alarms": "/api/alarms/active",
                    "graphql": f"http://{graphql_host}:{graphql_port}/graphql"
                }
            })
        
        @self.app.route('/api/tags', methods=['GET'])
        def get_all_tags():
            """Get all tag values."""
            return jsonify({
                "tags": self.tag_cache,
                "count": len(self.tag_cache)
            })
        
        @self.app.route('/api/tags/<path:tag_name>', methods=['GET'])
        def get_tag(tag_name):
            """Get a specific tag value."""
            if tag_name in self.tag_cache:
                return jsonify(self.tag_cache[tag_name])
            return jsonify({"error": "Tag not found"}), 404
        
        @self.app.route('/api/tags/<path:tag_name>/history', methods=['GET'])
        def get_tag_history_route(tag_name):
            """
            Historical values for one tag, from the SQLite persistence
            publisher (if configured) — this is the "pull" side of backfill:
            OPCUAServer.backfill_tag_history seeds the rows at startup, this
            is how a consumer (the dashboard) actually reads them back.

            Query params: start_time, end_time (ISO 8601), limit (default
            1000, matching SQLitePersistencePublisher.get_tag_history's own
            default — not re-decided here).
            """
            if self.sqlite_publisher is None:
                return jsonify({
                    "error": "History unavailable: sqlite_persistence publisher is not configured"
                }), 503

            start_time = request.args.get('start_time')
            end_time = request.args.get('end_time')
            limit = request.args.get('limit', default=1000, type=int)

            rows = self.sqlite_publisher.get_tag_history(
                tag_name, start_time=start_time, end_time=end_time, limit=limit
            )
            # get_tag_history orders DESC (most recent first, for LIMIT to cap
            # the RIGHT end of an open-ended query) — a chart wants
            # chronological order, so reverse here rather than change what an
            # existing, presumably-relied-upon method returns.
            samples = [
                {"tag_name": r[0], "value": r[1], "data_type": r[2], "timestamp": r[3]}
                for r in reversed(rows)
            ]
            return jsonify({"tag_name": tag_name, "count": len(samples), "samples": samples})

        @self.app.route('/api/tags/discovery', methods=['GET'])
        def discover_tags():
            """Discover all available tags with metadata."""
            try:
                # Get query parameters for filtering
                filter_type = request.args.get('type')  # Filter by data type
                search = request.args.get('search', '').lower()  # Search term
                category = request.args.get('category')  # Filter by category
                
                tags = []
                for tag_name, tag_data in self.tag_cache.items():
                    # Get metadata from tag_metadata if available
                    metadata = getattr(self, 'tag_metadata', {}).get(tag_name, {})
                    
                    # Build tag info
                    tag_info = {
                        'name': tag_name,
                        'value': tag_data.get('value'),
                        'timestamp': tag_data.get('timestamp'),
                        'type': metadata.get('type', 'unknown'),
                        'description': metadata.get('description', ''),
                        'units': metadata.get('units', ''),
                        'min': metadata.get('min'),
                        'max': metadata.get('max'),
                        'category': metadata.get('category', 'general'),
                        'quality': metadata.get('quality', 'good'),
                        'writable': metadata.get('writable', False),
                        'simulation_type': metadata.get('simulation_type')
                    }
                    
                    # Apply filters
                    if filter_type and tag_info['type'] != filter_type:
                        continue
                    if search and search not in tag_name.lower() and search not in tag_info.get('description', '').lower():
                        continue
                    if category and tag_info['category'] != category:
                        continue
                    
                    tags.append(tag_info)
                
                return jsonify({
                    'tags': tags,
                    'count': len(tags),
                    'total_tags': len(self.tag_cache)
                })
            except Exception as e:
                self.logger.error(f"Error in tag discovery: {e}")
                return jsonify({"error": str(e)}), 500
        
        @self.app.route('/api/tags/<path:tag_name>/metadata', methods=['GET'])
        def get_tag_metadata(tag_name):
            """Get detailed metadata for a specific tag."""
            if tag_name not in self.tag_cache:
                return jsonify({"error": "Tag not found"}), 404
            
            metadata = getattr(self, 'tag_metadata', {}).get(tag_name, {})
            tag_data = self.tag_cache[tag_name]
            
            return jsonify({
                'name': tag_name,
                'current_value': tag_data.get('value'),
                'timestamp': tag_data.get('timestamp'),
                'metadata': metadata
            })
        
        @self.app.route('/api/tags/categories', methods=['GET'])
        def get_tag_categories():
            """Get all tag categories."""
            categories = set()
            metadata_dict = getattr(self, 'tag_metadata', {})
            
            for tag_name in self.tag_cache.keys():
                metadata = metadata_dict.get(tag_name, {})
                category = metadata.get('category', 'general')
                categories.add(category)
            
            return jsonify({
                'categories': sorted(list(categories)),
                'count': len(categories)
            })
        
        @self.app.route('/api/tags/types', methods=['GET'])
        def get_tag_types():
            """Get all data types used by tags."""
            types = set()
            metadata_dict = getattr(self, 'tag_metadata', {})
            
            for tag_name in self.tag_cache.keys():
                metadata = metadata_dict.get(tag_name, {})
                tag_type = metadata.get('type', 'unknown')
                types.add(tag_type)
            
            return jsonify({
                'types': sorted(list(types)),
                'count': len(types)
            })
        
        @self.app.route('/api/tags/<path:tag_name>', methods=['POST', 'PUT'])
        def write_tag(tag_name):
            """Write a value to a tag."""
            try:
                data = request.get_json()
                value = data.get('value')
                
                if value is None:
                    return jsonify({"error": "No value provided"}), 400
                
                # Call write callback if set
                if self.write_callback:
                    success = self.write_callback(tag_name, value)
                    if success:
                        return jsonify({"success": True, "tag": tag_name, "value": value})
                    else:
                        return jsonify({"error": "Failed to write tag"}), 500
                        
                return jsonify({"error": "Write not supported"}), 501
                
            except Exception as e:
                self.logger.error(f"Error writing tag via API: {e}")
                return jsonify({"error": str(e)}), 500
        
        @self.app.route('/api/health', methods=['GET'])
        def health_check():
            """Health check endpoint."""
            return jsonify({
                "status": "healthy",
                "tags_count": len(self.tag_cache)
            })
        
        @self.app.route('/api/logs', methods=['GET'])
        def get_logs():
            """Return the most recent log records held in memory."""
            try:
                limit = min(int(request.args.get('limit', 200)), 500)
            except (TypeError, ValueError):
                limit = 200

            records = list(self.log_buffer.records)[-limit:]
            return jsonify({"logs": records, "count": len(records)})

        @self.app.route('/api/config', methods=['GET'])
        def get_config():
            """
            Return the running publisher configuration.

            Credential-bearing fields are redacted — this endpoint is
            unauthenticated, like the rest of the API.
            """
            return jsonify(_redact_secrets(self.runtime_config or {}))

        @self.app.route('/api/publishers', methods=['GET'])
        def get_publishers():
            """Get all publisher statuses."""
            # Query the manager on every request. This used to read a list
            # snapshotted once during start_all(), so toggling a publisher never
            # changed the ENABLED/DISABLED badge no matter how often the UI
            # re-polled.
            callback = getattr(self, '_statuses_callback', None)
            return jsonify({
                "publishers": callback() if callback else []
            })
        
        @self.app.route('/api/publishers/<publisher_name>/toggle', methods=['POST'])
        def toggle_publisher(publisher_name):
            """Toggle a publisher on/off."""
            # This will be handled by the PublisherManager
            callback = getattr(self, '_toggle_callback', None)
            if callback:
                success = callback(publisher_name)
                return jsonify({"success": success, "publisher": publisher_name})
            return jsonify({"error": "Toggle not supported"}), 501
        
        @self.app.route('/api/alarms/active', methods=['GET'])
        def get_active_alarms():
            """Get active alarms."""
            callback = getattr(self, '_alarms_callback', None)
            if callback:
                alarms = callback()
                return jsonify({"alarms": alarms})
            return jsonify({"alarms": []})
        
        @self.app.route('/metrics', methods=['GET'])
        def prometheus_metrics():
            """Prometheus metrics endpoint."""
            try:
                if PROMETHEUS_AVAILABLE:
                    metrics = generate_latest(REGISTRY)
                    return metrics, 200, {'Content-Type': 'text/plain; charset=utf-8'}
                else:
                    return jsonify({"error": "Prometheus client not installed"}), 501
            except Exception as e:
                self.logger.error(f"Error generating metrics: {e}")
                return jsonify({"error": str(e)}), 500

        # ── Tag Generator CRUD Endpoints ──

        @self.app.route('/api/tags/create', methods=['POST'])
        def create_tag():
            """
            Create a new OPC UA tag from a full definition.

            The request body is the tag definition: `name` plus whatever keys
            its `simulation_type` takes. Everything except `name` is passed
            through, so a new simulation model needs no change here.
            """
            try:
                data = request.get_json()
                name = data.get('name')
                if not name:
                    return jsonify({"error": "Tag name is required"}), 400

                if not self.define_callback:
                    return jsonify({"error": "Tag definition not supported"}), 501

                definition = self._tag_definition(data)
                if self.define_callback(name, definition):
                    return jsonify({
                        "success": True,
                        "tag": name,
                        "definition": definition,
                    })
                return jsonify({"error": "Failed to define tag on OPC UA server"}), 500
            except Exception as e:
                self.logger.error(f"Error creating tag: {e}")
                return jsonify({"error": str(e)}), 500

        @self.app.route('/api/tags/<path:tag_name>', methods=['DELETE'])
        def delete_tag(tag_name):
            """Delete a tag from the OPC UA address space and local caches."""
            try:
                if not self.delete_callback:
                    return jsonify({"error": "Delete not supported"}), 501

                # Remove from the address space first. Clearing only the local
                # caches is not enough — publish() repopulates tag_cache on the
                # next update cycle and the tag comes straight back.
                if not self.delete_callback(tag_name):
                    return jsonify({"error": "Tag not found"}), 404

                self.tag_cache.pop(tag_name, None)
                if hasattr(self, 'tag_metadata'):
                    self.tag_metadata.pop(tag_name, None)

                return jsonify({"success": True, "deleted": tag_name})
            except Exception as e:
                self.logger.error(f"Error deleting tag: {e}")
                return jsonify({"error": str(e)}), 500

        @self.app.route('/api/tags/bulk', methods=['POST'])
        def bulk_create_tags():
            """
            Create many tags in one request.

            This is how a site's tag list gets loaded: the list is the source of
            truth somewhere outside this app, and it is pushed in here. The
            runtime store is written once at the end rather than per tag, so
            importing 500 tags is one file write, not 500.
            """
            try:
                data = request.get_json()
                tags = data.get('tags', [])
                if not tags:
                    return jsonify({"error": "No tags provided"}), 400

                if not self.define_callback:
                    return jsonify({"error": "Tag definition not supported"}), 501

                created = []
                errors = []

                for tag_data in tags:
                    name = tag_data.get('name')
                    if not name:
                        errors.append({"error": "Missing name", "data": tag_data})
                        continue

                    definition = self._tag_definition(tag_data)
                    if self.define_callback(name, definition, persist=False):
                        created.append(name)
                    else:
                        errors.append({"name": name, "error": "Define failed"})

                # One durable write for the whole import. Tags defined above are
                # already live; this is what makes them outlive the pod.
                if created and self.persist_callback:
                    self.persist_callback()

                return jsonify({
                    "success": True,
                    "created": len(created),
                    "errors": len(errors),
                    "created_tags": created,
                    "error_details": errors
                })
            except Exception as e:
                self.logger.error(f"Error in bulk create: {e}")
                return jsonify({"error": str(e)}), 500

        @self.app.route('/api/tags/export', methods=['GET'])
        def export_tags():
            """Export all tags as JSON or CSV."""
            try:
                fmt = request.args.get('format', 'json')
                metadata_dict = getattr(self, 'tag_metadata', {})

                tags_list = []
                for tag_name, tag_data in self.tag_cache.items():
                    meta = metadata_dict.get(tag_name, {})
                    tags_list.append({
                        'name': tag_name,
                        'value': tag_data.get('value'),
                        'type': meta.get('type', 'unknown'),
                        'units': meta.get('units', ''),
                        'description': meta.get('description', ''),
                        'category': meta.get('category', 'general'),
                        'min': meta.get('min'),
                        'max': meta.get('max')
                    })

                if fmt == 'csv':
                    import io
                    import csv
                    output = io.StringIO()
                    writer = csv.DictWriter(output, fieldnames=['name', 'value', 'type', 'units', 'description', 'category', 'min', 'max'])
                    writer.writeheader()
                    writer.writerows(tags_list)
                    csv_content = output.getvalue()
                    return csv_content, 200, {
                        'Content-Type': 'text/csv',
                        'Content-Disposition': 'attachment; filename=tags_export.csv'
                    }
                else:
                    return jsonify({"tags": tags_list, "count": len(tags_list)})
            except Exception as e:
                self.logger.error(f"Error exporting tags: {e}")
                return jsonify({"error": str(e)}), 500
    
    def start(self):
        """Start the REST API server."""
        if not self.enabled:
            self.logger.info("REST API publisher is disabled")
            return
        
        try:
            host = self.config.get("host", "0.0.0.0")
            port = self.config.get("port", 5000)
            
            def run_server():
                self.app.run(host=host, port=port, debug=False, use_reloader=False)
            
            self.server_thread = threading.Thread(target=run_server, daemon=True)
            self.server_thread.start()
            self.running = True
            
            self.logger.info(f"REST API started on http://{host}:{port}")
            
        except Exception as e:
            self.logger.error(f"Failed to start REST API: {e}")
            self.running = False
    
    def stop(self):
        """Stop the REST API server."""
        # Flask doesn't have a clean shutdown in this mode
        # In production, use a proper WSGI server
        self.running = False
        self.logger.info("REST API publisher stopped")
    
    def publish(self, tag_name: str, value: Any, timestamp: Optional[float] = None):
        """
        Update tag cache for REST API.
        
        Args:
            tag_name: Name of the tag
            value: Tag value
            timestamp: Optional timestamp
        """
        if not self.enabled:
            return
        
        self.tag_cache[tag_name] = {
            "value": value,
            "timestamp": timestamp or time.time()
        }
    
    def _setup_write_auth(self):
        """
        Require a shared token on state-changing REST calls.

        Reads stay open because the Embernet Dashboard polls them continuously
        and there is no user session to authenticate against. Writes are gated.

        The UI is served by this same pod, so when EMBERBURN_UI_WRITES is true
        the token is injected into the page (see inject_ui_token) and the
        dashboard iframe keeps working with no login prompt. That necessarily
        means anyone who can load the page can also write — set
        EMBERBURN_UI_WRITES=false for an internet-reachable deployment, which
        makes the UI read-only while automation holding the token still works.
        """
        configured_key = os.getenv('EMBERBURN_API_KEY', '').strip()
        if configured_key:
            self.api_key = configured_key
        else:
            # Secure-by-default: without a configured key we still refuse
            # anonymous writes, using a per-pod random token. Writes then work
            # from the UI (which receives it) but not from external callers,
            # who need an explicitly configured key.
            self.api_key = secrets.token_urlsafe(32)
            self.logger.warning(
                "No EMBERBURN_API_KEY set — generated an ephemeral write token. "
                "External clients cannot write until you configure one."
            )

        self.ui_writes_enabled = os.getenv('EMBERBURN_UI_WRITES', 'true').lower() == 'true'
        if not self.ui_writes_enabled:
            self.logger.info("UI writes disabled — web UI is read-only")

        # EmberCORE sign-in (embernet_signin.py). With the dashboard's public key
        # configured, the UI is handed the write token only when the dashboard
        # vouches, in its signed assertion, for a person who may write. Without
        # the key nothing changes. A key that cannot be read is a startup error:
        # a check that is quietly off is worse than a pod that will not start.
        self.signin = embernet_signin.from_env()
        if self.signin:
            self.logger.info("EmberCORE sign-in on: the UI writes only for a person the dashboard says may")

        @self.app.before_request
        def require_write_token():
            if request.method not in self._MUTATING_METHODS:
                return None
            if not request.path.startswith('/api/'):
                return None

            presented = request.headers.get(self._TOKEN_HEADER, '')
            if presented and secrets.compare_digest(presented, self.api_key):
                return None

            self.logger.warning(
                f"Rejected unauthenticated {request.method} {request.path} "
                f"from {request.remote_addr}"
            )
            return jsonify({
                "error": "Unauthorized",
                "detail": f"Write requests require the {self._TOKEN_HEADER} header."
            }), 401

        @self.app.after_request
        def inject_ui_token(response):
            """
            Hand the write token to the UI it is served alongside.

            Only on HTML responses, and only when UI writes are enabled — with
            EMBERBURN_UI_WRITES=false the page never receives a token and the
            UI degrades to read-only on its own.
            """
            if not self.ui_writes_enabled:
                return response
            if not response.content_type or 'text/html' not in response.content_type:
                return response

            if self.signin and not self.signin.may_write(request.headers.get(self.signin.header, '')):
                # No good assertion for a writer: read-only, and no token left in
                # the browser by an earlier person who could write.
                if request.cookies.get('emberburn_write_token'):
                    response.delete_cookie('emberburn_write_token')
                return response

            response.set_cookie(
                'emberburn_write_token',
                self.api_key,
                httponly=False,   # config.js reads this to set the header
                samesite='Lax',
                secure=request.is_secure,
            )
            return response

    def set_write_callback(self, callback):
        """Set callback function for handling write requests."""
        self.write_callback = callback

    def set_delete_callback(self, callback):
        """Set callback used to remove a tag from the OPC UA address space."""
        self.delete_callback = callback

    def set_define_callback(self, callback):
        """
        Set callback used to register a full tag definition.

        `write_callback` only carries a value, so tags created through it were
        registered as un-simulated regardless of what the request asked for —
        the reason tag sets had to be hardcoded into the chart to do anything.
        `define_callback(name, definition, persist=True)` registers the type,
        the simulation model and writes the runtime store.
        """
        self.define_callback = callback

    def set_persist_callback(self, callback):
        """Set callback that flushes runtime tag definitions to disk."""
        self.persist_callback = callback

    # Keys the API owns rather than passes through to the tag definition.
    _NON_DEFINITION_KEYS = ("name",)

    def _tag_definition(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Build a tag definition from a request body.

        Everything except `name` is passed through verbatim. Simulation models
        each take their own keys — `on_seconds`, `driver_tag`, `drift_per_hour`
        and so on — and an allow-list here would silently drop the ones it had
        not been taught about, which is the failure mode that made the API
        useless for anything but a static value.

        `access` is translated to `writable` because the web UI sends the
        former and the rest of the app reads the latter.
        """
        definition = {
            key: value
            for key, value in data.items()
            if key not in self._NON_DEFINITION_KEYS
        }

        definition.setdefault("type", "float")
        definition.setdefault("simulate", False)
        if definition.get("simulate") and not definition.get("simulation_type"):
            definition["simulation_type"] = "random"

        if "access" in definition:
            definition["writable"] = definition.pop("access") == "readwrite"

        return definition


class SparkplugBPublisher(DataPublisher):
    """
    Sparkplug B Publisher for Ignition Edge and SCADA systems.

    Built on pysparkplug, which owns the protobuf encoding and the birth/death
    state machine — NBIRTH, DBIRTH, NDEATH, bdSeq and sequence numbering. Those
    are the parts of the spec that are easy to get subtly wrong, so they are
    deliberately not reimplemented here.

    Sparkplug requires every metric in a DDATA to have been declared in the
    preceding DBIRTH. EmberBurn discovers tags at runtime — the Tag Generator can
    create them after startup — so this publisher seeds its metric set from tag
    metadata at start() and re-births the device if a tag it has never seen shows
    up later. Rebirth is the spec's own mechanism for introducing new metrics.
    """

    # Sparkplug datatype for a declared tag type. Ints map to INT64 rather than
    # INT32 because OPC UA counters here are unbounded and would silently wrap.
    _DECLARED_TYPE_MAP = {
        "bool": "BOOLEAN",
        "int": "INT64",
        "float": "DOUBLE",
        "string": "STRING",
    }

    def __init__(self, config: Dict[str, Any], logger: Optional[logging.Logger] = None):
        super().__init__(config, logger)
        if not SPARKPLUG_AVAILABLE:
            self.logger.warning(
                "Sparkplug B library not available. Install with: pip install pysparkplug"
            )
            self.enabled = False
            return

        self.group_id = config.get("group_id", "Sparkplug B Devices")
        self.edge_node_id = config.get("edge_node_id", "OPC_UA_Gateway")
        self.device_id = config.get("device_id", "EdgeDevice")

        self.edge_node = None
        self.connected = False

        # Tag names already declared in a DBIRTH. A tag outside this set forces a
        # rebirth before its first DDATA.
        self._declared_tags = set()
        self._lock = threading.Lock()

        # Reconnect pacing. Both knobs are optional and default to something
        # sane, so the Helm chart's rendered config needs no new keys.
        self._backoff = ConnectionBackoff(
            initial=config.get("reconnect_initial_seconds", 1.0),
            maximum=config.get("reconnect_max_seconds", 60.0),
        )
        self._monitor_thread = None
        self._monitor_stop = threading.Event()
        self._declared_count = 0

        # Publishes skipped while the broker is down, reported once on recovery.
        # Bumped from the scan thread and read from the monitor thread without a
        # lock: the cost of a torn read is one slightly-off number in one log
        # line, which is not worth serialising the hot path for.
        self._dropped_while_down = 0

    def _datatype_for(self, tag_name: str, value: Any):
        """
        Resolve the Sparkplug datatype for a tag.

        Prefers the declared OPC UA type from tag metadata so a float tag that
        happens to hold a whole number is not published as an integer. Falls back
        to the Python type of the value.
        """
        declared = (self.tag_metadata.get(tag_name) or {}).get("type")
        name = self._DECLARED_TYPE_MAP.get(declared)

        if name is None:
            if isinstance(value, bool):
                name = "BOOLEAN"
            elif isinstance(value, int):
                name = "INT64"
            elif isinstance(value, float):
                name = "DOUBLE"
            else:
                name = "STRING"

        return getattr(sparkplug.DataType, name)

    def _coerce(self, value: Any, datatype) -> Any:
        """Coerce a value to match the datatype being declared for it."""
        if datatype == sparkplug.DataType.BOOLEAN:
            return bool(value)
        if datatype == sparkplug.DataType.INT64:
            return int(value)
        if datatype == sparkplug.DataType.DOUBLE:
            return float(value)
        return str(value)

    def _metric(self, tag_name: str, value: Any, timestamp: Optional[float] = None):
        """Build a Sparkplug metric for a tag."""
        datatype = self._datatype_for(tag_name, value)
        return sparkplug.Metric(
            timestamp=int((timestamp or time.time()) * 1000),
            name=tag_name,
            datatype=datatype,
            value=self._coerce(value, datatype),
        )

    def _seed_metrics(self):
        """
        Build the initial metric set for the DBIRTH from tag metadata.

        The server attaches tag_metadata before start_all(), so in practice every
        configured tag is declared in the first DBIRTH and no rebirth is needed
        during normal startup.
        """
        metrics = []
        for tag_name, meta in (self.tag_metadata or {}).items():
            declared = (meta or {}).get("type", "float")
            datatype = getattr(
                sparkplug.DataType,
                self._DECLARED_TYPE_MAP.get(declared, "STRING"),
            )
            metrics.append(
                sparkplug.Metric(
                    timestamp=int(time.time() * 1000),
                    name=tag_name,
                    datatype=datatype,
                    value=self._coerce(0, datatype),
                )
            )
            self._declared_tags.add(tag_name)
        return metrics

    def _birth_metrics(self):
        """
        The metric set for a DBIRTH, covering every tag this publisher declared.

        start() can seed from tag metadata alone, but a *reconnect* cannot: tags
        created at runtime after the first birth live in `_declared_tags` and
        never appear in metadata, and a DDATA naming a metric the newest DBIRTH
        left out is not legal Sparkplug. So the birth set is the union of both,
        or every runtime-created tag would silently stop being publishable the
        first time the broker blinked.
        """
        metrics = self._seed_metrics()
        declared = {metric.name for metric in metrics}

        for tag_name in sorted(self._declared_tags - declared):
            datatype = self._datatype_for(tag_name, 0)
            metrics.append(
                sparkplug.Metric(
                    timestamp=int(time.time() * 1000),
                    name=tag_name,
                    datatype=datatype,
                    value=self._coerce(0, datatype),
                )
            )

        return metrics

    def _rebirth(self, metrics):
        """
        Register the device, declaring `metrics` in a DBIRTH.

        A device id can only be registered once per edge node, so a rebirth means
        deregistering first. Deregistering also emits DDEATH, which is correct:
        consumers must discard the old metric set before the new DBIRTH arrives.
        """
        if self.device_id in self.edge_node.devices:
            self.edge_node.deregister(self.device_id)

        device = sparkplug.Device(device_id=self.device_id, metrics=metrics)
        self.edge_node.register(device)

    def _await_connection(self, timeout: float = 10.0) -> bool:
        """
        Block until the MQTT connection is actually established.

        connect() is non-blocking — it hands off to a background thread and
        returns immediately, so publishing straight afterwards fails with "the
        client is not currently connected". pysparkplug exposes no public
        readiness signal or on-connect hook, so poll its internal flag.
        """
        deadline = time.time() + timeout
        while time.time() < deadline:
            if getattr(self.edge_node, '_connected', False):
                return True
            time.sleep(0.1)
        return False

    def _teardown(self):
        """Best-effort disposal of the current edge node before rebuilding one."""
        edge_node = self.edge_node
        if edge_node is None:
            return

        try:
            edge_node.disconnect()
        except Exception as e:
            self.logger.debug(f"Sparkplug B teardown: {e}")
        finally:
            self.edge_node = None

    def _connect(self) -> bool:
        """
        Build the edge node and bring the broker connection up.

        Returns True once the link is live and the device has been born. Shared
        by start() and the reconnect monitor, so a broker that comes back gets
        the same NBIRTH/DBIRTH sequence a cold start does — consumers that saw
        our NDEATH hold the old metric set as stale until a fresh birth arrives.
        """
        broker = self.config.get("broker", "localhost")
        port = self.config.get("port", 1883)

        # Dispose of any previous edge node first. paho runs a network thread
        # per client and retries on its own, so rebuilding without this leaves
        # an orphan thread competing for the same client id — the broker then
        # evicts one session as the other connects, forever.
        self._teardown()

        #
        # The Helm chart renders this publisher's settings into a ConfigMap,
        # so a password in values.yaml would sit in plaintext in the cluster
        # and in git. Reading EMBERBURN_SPARKPLUG_* first lets the chart
        # inject them from a Kubernetes Secret via secretKeyRef — the same
        # existingSecret/passwordKey convention the Ignition-Edge-Pod chart
        # already uses — while the ConfigMap keeps only non-secret settings.
        # Falls back to config so a bare local run, and credentials set
        # through the runtime UI, keep working unchanged.
        username = (
            os.getenv("EMBERBURN_SPARKPLUG_USERNAME")
            or self.config.get("username")
            or None
        )
        password = (
            os.getenv("EMBERBURN_SPARKPLUG_PASSWORD")
            or self.config.get("password")
            or None
        )

        client = sparkplug.Client(
            client_id=f"{self.group_id}_{self.edge_node_id}",
            username=username,
            password=password,
        )

        metrics = self._birth_metrics()

        # EdgeNode owns the NBIRTH/NDEATH certificates and the MQTT will.
        self.edge_node = sparkplug.EdgeNode(
            group_id=self.group_id,
            edge_node_id=self.edge_node_id,
            metrics=metrics,
            client=client,
        )

        self.edge_node.connect(broker, port=port, keepalive=60)

        if not self._await_connection():
            self.connected = False
            self.running = False
            return False

        # DBIRTH declares the metric set this device will publish.
        self._rebirth(metrics)

        self.connected = True
        self.running = True
        self._declared_count = len(metrics)
        return True

    def start(self):
        """Start the Sparkplug B publisher."""
        if not self.enabled or not SPARKPLUG_AVAILABLE:
            if not SPARKPLUG_AVAILABLE:
                self.logger.warning("Sparkplug B publisher is disabled (library not available)")
            else:
                self.logger.info("Sparkplug B publisher is disabled")
            return

        broker = self.config.get("broker", "localhost")
        port = self.config.get("port", 1883)

        try:
            self.logger.info(f"Connecting to Sparkplug B broker at {broker}:{port}")
            if self._connect():
                self.logger.info(
                    f"Sparkplug B publisher started — {self.group_id}/{self.edge_node_id}/"
                    f"{self.device_id}, {self._declared_count} metric(s) declared"
                )
            else:
                self.logger.error(
                    f"Timed out connecting to Sparkplug B broker at {broker}:{port} "
                    "— will keep retrying with backoff"
                )
        except Exception as e:
            self.logger.error(f"Failed to start Sparkplug B publisher: {e}")
            self.connected = False
            self.running = False

        # The monitor starts whether or not that first connect worked. A broker
        # that is not up yet when EmberBurn boots is the same problem as one
        # that dies later, and neither should need a pod restart to recover —
        # which is exactly what it needed before, because nothing ever retried.
        self._start_monitor()

    def stop(self):
        """Stop the Sparkplug B publisher, emitting NDEATH."""
        self._stop_monitor()

        if not self.edge_node or not self.running:
            self.connected = False
            self.running = False
            return

        try:
            self.edge_node.disconnect()
            self.logger.info("Sparkplug B publisher stopped")
        except Exception as e:
            self.logger.warning(f"Error during Sparkplug B disconnect: {e}")
        finally:
            self.connected = False
            self.running = False

    # How often the monitor looks at the link. This is a cheap flag read, not a
    # reconnect attempt — the reconnects themselves are paced by the backoff.
    _MONITOR_TICK = 1.0

    def _start_monitor(self):
        """Start the connection monitor, unless it is already running."""
        if self._monitor_thread and self._monitor_thread.is_alive():
            return

        self._monitor_stop.clear()
        self._monitor_thread = threading.Thread(
            target=self._connection_monitor,
            name="sparkplug-connection-monitor",
            daemon=True,
        )
        self._monitor_thread.start()

    def _stop_monitor(self):
        """Signal the monitor to exit and wait briefly for it."""
        self._monitor_stop.set()

        thread = self._monitor_thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=5.0)

        self._monitor_thread = None

    def _broker_alive(self) -> bool:
        """
        Whether the MQTT socket is genuinely up, as against what we last believed.

        Deliberately NOT `edge_node._connected`. pysparkplug sets that in its
        on_connect callback and clears it only when *we* call disconnect(), so a
        broker that vanishes leaves it True forever — which is the whole bug:
        publish() trusted our own `connected` flag, that flag was never
        contradicted, and EmberBurn went on addressing a broker that had been
        gone for half an hour. paho's is_connected() tracks the socket itself.

        Falls back to pysparkplug's flag if those internals ever move, because
        the safe failure here is to keep publishing, not to refuse to.
        """
        edge_node = self.edge_node
        if edge_node is None:
            return False

        try:
            return bool(edge_node._client._client.is_connected())
        except AttributeError:
            return bool(getattr(edge_node, '_connected', False))

    def _connection_monitor(self):
        """
        Watch the broker link, pause publishing when it drops, bring it back.

        Logs on transitions only — one line when the link goes, one when it
        returns. Everything in between is counted rather than printed.
        """
        while not self._monitor_stop.is_set():
            try:
                if self.connected:
                    if not self._broker_alive():
                        self._suspend("broker connection lost")
                elif self._backoff.ready():
                    self._attempt_reconnect()
            except Exception as e:
                # The monitor must outlive anything thrown inside it; a dead
                # monitor means a gateway that never reconnects again.
                self.logger.debug(f"Sparkplug B connection monitor error: {e}")

            self._monitor_stop.wait(self._MONITOR_TICK)

    def _suspend(self, reason: str):
        """Mark the link down and stop publishing until the monitor restores it."""
        if not self.connected:
            return

        self.connected = False
        self.running = False
        self.unavailable_reason = reason
        self._backoff.reset()
        self._dropped_while_down = 0
        self.logger.warning(
            f"Sparkplug B {reason} — pausing publishes and reconnecting with "
            f"backoff (up to {self._backoff.maximum:.0f}s between attempts)"
        )

    def _attempt_reconnect(self):
        """One paced reconnect attempt. Quiet unless the state actually changes."""
        try:
            if self._broker_alive():
                # The client healed itself underneath us. It still needs a
                # birth: the broker delivered our NDEATH, so consumers are
                # holding the old metric set as stale until a DBIRTH lands.
                self._rebirth(self._birth_metrics())
                self._resume("connection restored")
                return

            if self._connect():
                self._resume("reconnected")
                return

            reason = "connection timed out"
        except Exception as e:
            reason = str(e)

        wait = self._backoff.fail()

        if self._backoff.failures == 1:
            self.logger.error(f"Sparkplug B reconnect failed: {reason}")
        else:
            self.logger.debug(
                f"Sparkplug B reconnect attempt {self._backoff.failures} failed: "
                f"{reason} (next in {wait:.0f}s)"
            )

    def _resume(self, how: str):
        """Mark the link healthy and report once what the outage cost."""
        attempts = self._backoff.failures
        dropped = self._dropped_while_down

        self.connected = True
        self.running = True
        self.unavailable_reason = None
        self._backoff.reset()
        self._dropped_while_down = 0

        self.logger.info(
            f"Sparkplug B {how} after {attempts} failed attempt(s) — "
            f"{dropped} publish(es) dropped while down"
        )

    def publish(self, tag_name: str, value: Any, timestamp: Optional[float] = None):
        """
        Publish a tag value as a Sparkplug B DDATA message.

        Args:
            tag_name: Name of the tag
            value: Tag value
            timestamp: Optional timestamp
        """
        if not self.enabled or not SPARKPLUG_AVAILABLE:
            return

        if not self.connected:
            # The broker is down and the monitor owns getting it back. Returning
            # here is the whole of the log-flood fix: this used to fall through
            # to update_device(), which threw and logged once per tag, per scan
            # — 35 lines a second for as long as the broker stayed dead.
            self._dropped_while_down += 1
            return

        try:
            metric = self._metric(tag_name, value, timestamp)

            with self._lock:
                is_new = tag_name not in self._declared_tags
                if is_new:
                    self._declared_tags.add(tag_name)

            if is_new:
                # A metric that was never declared cannot legally appear in DDATA.
                # Rebirth with the full known set so consumers stay in sync.
                self.logger.info(f"New tag {tag_name} — re-birthing Sparkplug device")
                self._rebirth([
                    self._metric(name, value if name == tag_name else 0, timestamp)
                    for name in sorted(self._declared_tags)
                ])

            self.edge_node.update_device(self.device_id, [metric])
            self.logger.debug(f"Published Sparkplug B DDATA: {tag_name} = {value}")

        except Exception as e:
            # A publish can fail because the broker just went away, or because
            # this one tag is bad. Tell them apart: if the link is gone, suspend
            # here rather than waiting for the monitor's next tick, so the rest
            # of this scan returns early instead of logging the same broker
            # death once for every remaining tag.
            if not self._broker_alive():
                self._suspend(f"publish failed and the broker is gone ({e})")
                self._dropped_while_down += 1
            else:
                self.logger.error(f"Error publishing to Sparkplug B: {e}")


class KafkaPublisher(DataPublisher):
    """Apache Kafka Publisher for enterprise streaming."""
    
    def __init__(self, config: Dict[str, Any], logger: Optional[logging.Logger] = None):
        super().__init__(config, logger)
        if not KAFKA_AVAILABLE:
            self.logger.warning("Kafka library not available. Install with: pip install kafka-python")
            self.enabled = False
            return
            
        self.producer = None
        
    def start(self):
        """Start the Kafka publisher."""
        if not self.enabled or not KAFKA_AVAILABLE:
            if not KAFKA_AVAILABLE:
                self.logger.warning("Kafka publisher is disabled (library not available)")
            else:
                self.logger.info("Kafka publisher is disabled")
            return
        
        try:
            bootstrap_servers = self.config.get("bootstrap_servers", ["localhost:9092"])
            
            # Convert string to list if needed
            if isinstance(bootstrap_servers, str):
                bootstrap_servers = [bootstrap_servers]
            
            self.producer = KafkaProducer(
                bootstrap_servers=bootstrap_servers,
                value_serializer=lambda v: json.dumps(v).encode('utf-8'),
                compression_type=self.config.get("compression", "gzip")
            )
            
            self.running = True
            self.logger.info(f"Kafka publisher started with brokers: {bootstrap_servers}")
            
        except Exception as e:
            self.logger.error(f"Failed to start Kafka publisher: {e}")
            self.running = False
    
    def stop(self):
        """Stop the Kafka publisher."""
        if self.producer and self.running:
            self.producer.flush()
            self.producer.close()
            self.running = False
            self.logger.info("Kafka publisher stopped")
    
    def publish(self, tag_name: str, value: Any, timestamp: Optional[float] = None):
        """
        Publish tag value to Kafka topic.
        
        Args:
            tag_name: Name of the tag
            value: Tag value
            timestamp: Optional timestamp
        """
        if not self.enabled or not self.running or not KAFKA_AVAILABLE:
            return
        
        try:
            topic = self.config.get("topic", "industrial-data")
            
            # Create message payload
            message = {
                "tag": tag_name,
                "value": value,
                "timestamp": timestamp or time.time()
            }
            
            # Include tag name as key for partitioning
            key = tag_name.encode('utf-8')
            
            self.producer.send(topic, value=message, key=key)
            self.logger.debug(f"Published to Kafka: {tag_name} = {value}")
            
        except Exception as e:
            self.logger.error(f"Error publishing to Kafka: {e}")


class AMQPPublisher(DataPublisher):
    """AMQP Publisher for RabbitMQ and other AMQP brokers."""
    
    def __init__(self, config: Dict[str, Any], logger: Optional[logging.Logger] = None):
        super().__init__(config, logger)
        if not AMQP_AVAILABLE:
            self.logger.warning("AMQP library not available. Install with: pip install pika")
            self.enabled = False
            return
            
        self.connection = None
        self.channel = None
        
    def start(self):
        """Start the AMQP publisher."""
        if not self.enabled or not AMQP_AVAILABLE:
            if not AMQP_AVAILABLE:
                self.logger.warning("AMQP publisher is disabled (library not available)")
            else:
                self.logger.info("AMQP publisher is disabled")
            return
        
        try:
            host = self.config.get("host", "localhost")
            port = self.config.get("port", 5672)
            username = self.config.get("username", "guest")
            password = self.config.get("password", "guest")
            vhost = self.config.get("virtual_host", "/")
            
            credentials = pika.PlainCredentials(username, password)
            parameters = pika.ConnectionParameters(
                host=host,
                port=port,
                virtual_host=vhost,
                credentials=credentials
            )
            
            self.connection = pika.BlockingConnection(parameters)
            self.channel = self.connection.channel()
            
            # Declare exchange
            exchange = self.config.get("exchange", "industrial.data")
            exchange_type = self.config.get("exchange_type", "topic")
            self.channel.exchange_declare(
                exchange=exchange,
                exchange_type=exchange_type,
                durable=True
            )
            
            self.running = True
            self.logger.info(f"AMQP publisher started on {host}:{port}")
            
        except Exception as e:
            self.logger.error(f"Failed to start AMQP publisher: {e}")
            self.running = False
    
    def stop(self):
        """Stop the AMQP publisher."""
        if self.connection and self.running:
            try:
                self.channel.close()
                self.connection.close()
            except Exception as e:
                self.logger.warning(f"Error closing AMQP connection: {e}")
            self.running = False
            self.logger.info("AMQP publisher stopped")
    
    def publish(self, tag_name: str, value: Any, timestamp: Optional[float] = None):
        """
        Publish tag value to AMQP exchange.
        
        Args:
            tag_name: Name of the tag
            value: Tag value
            timestamp: Optional timestamp
        """
        if not self.enabled or not self.running or not AMQP_AVAILABLE:
            return
        
        try:
            exchange = self.config.get("exchange", "industrial.data")
            routing_key = self.config.get("routing_key_prefix", "opcua") + "." + tag_name
            
            # Create message payload
            message = {
                "tag": tag_name,
                "value": value,
                "timestamp": timestamp or time.time()
            }
            
            self.channel.basic_publish(
                exchange=exchange,
                routing_key=routing_key,
                body=json.dumps(message),
                properties=pika.BasicProperties(
                    delivery_mode=2,  # Make message persistent
                    content_type='application/json'
                )
            )
            
            self.logger.debug(f"Published to AMQP: {routing_key} = {value}")
            
        except Exception as e:
            self.logger.error(f"Error publishing to AMQP: {e}")


class WebSocketPublisher(DataPublisher):
    """WebSocket Publisher for real-time browser updates."""
    
    def __init__(self, config: Dict[str, Any], logger: Optional[logging.Logger] = None):
        super().__init__(config, logger)
        if not WEBSOCKET_AVAILABLE:
            self.logger.warning("WebSocket library not available. Install with: pip install websocket-server")
            self.enabled = False
            return
            
        self.server = None
        self.server_thread = None
        self.clients = []
        
    def new_client(self, client, server):
        """Called when a new client connects."""
        self.clients.append(client)
        self.logger.info(f"New WebSocket client connected: {client['id']}")
    
    def client_left(self, client, server):
        """Called when a client disconnects."""
        if client in self.clients:
            self.clients.remove(client)
        self.logger.info(f"WebSocket client disconnected: {client['id']}")
    
    def start(self):
        """Start the WebSocket server."""
        if not self.enabled or not WEBSOCKET_AVAILABLE:
            if not WEBSOCKET_AVAILABLE:
                self.logger.warning("WebSocket publisher is disabled (library not available)")
            else:
                self.logger.info("WebSocket publisher is disabled")
            return
        
        try:
            host = self.config.get("host", "0.0.0.0")
            port = self.config.get("port", 9001)
            
            self.server = WebsocketServer(host=host, port=port)
            self.server.set_fn_new_client(self.new_client)
            self.server.set_fn_client_left(self.client_left)
            
            def run_server():
                self.server.run_forever()
            
            self.server_thread = threading.Thread(target=run_server, daemon=True)
            self.server_thread.start()
            self.running = True
            
            self.logger.info(f"WebSocket server started on ws://{host}:{port}")
            
        except Exception as e:
            self.logger.error(f"Failed to start WebSocket publisher: {e}")
            self.running = False
    
    def stop(self):
        """Stop the WebSocket server."""
        if self.server and self.running:
            self.server.shutdown()
            self.running = False
            self.logger.info("WebSocket publisher stopped")
    
    def publish(self, tag_name: str, value: Any, timestamp: Optional[float] = None):
        """
        Broadcast tag value to all connected WebSocket clients.
        
        Args:
            tag_name: Name of the tag
            value: Tag value
            timestamp: Optional timestamp
        """
        if not self.enabled or not self.running or not WEBSOCKET_AVAILABLE:
            return
        
        try:
            if not self.clients:
                return
            
            # Create message payload
            message = {
                "tag": tag_name,
                "value": value,
                "timestamp": timestamp or time.time()
            }
            
            message_json = json.dumps(message)
            
            # Broadcast to all connected clients
            for client in self.clients[:]:  # Use copy to avoid modification during iteration
                try:
                    self.server.send_message(client, message_json)
                except Exception:
                    # Remove disconnected clients
                    if client in self.clients:
                        self.clients.remove(client)
            
            self.logger.debug(f"Broadcast to {len(self.clients)} WebSocket clients: {tag_name} = {value}")
            
        except Exception as e:
            self.logger.error(f"Error publishing to WebSocket: {e}")


class ModbusTCPPublisher(DataPublisher):
    """MODBUS TCP Server Publisher for legacy industrial systems."""
    
    def __init__(self, config: Dict[str, Any], logger: Optional[logging.Logger] = None):
        super().__init__(config, logger)
        if not MODBUS_AVAILABLE:
            self.logger.warning(f"MODBUS library not available ({globals().get('MODBUS_IMPORT_ERROR', 'import failed')}). Install with: pip install pymodbus")
            self.enabled = False
            return
            
        self.server_thread = None
        self.server = None
        self._loop = None
        self.unit_id = 1
        self.tag_register_map = {}  # Maps tag names to register addresses
        self.register_tag_map = {}  # Maps register addresses to tag info
        self.next_register = 0
        
    def allocate_registers(self, tag_name: str, tag_type: str) -> int:
        """
        Allocate MODBUS registers for a tag.
        
        Args:
            tag_name: Name of the tag
            tag_type: Type of tag (int, float, bool, string)
            
        Returns:
            Starting register address
        """
        if tag_name in self.tag_register_map:
            return self.tag_register_map[tag_name]["start_register"]
        
        # Determine number of registers needed
        if tag_type == "float":
            num_registers = 2  # 32-bit float = 2 registers
        elif tag_type == "int":
            num_registers = 1  # 16-bit int = 1 register
        elif tag_type == "bool":
            num_registers = 1  # Boolean = 1 register (0 or 1)
        elif tag_type == "string":
            num_registers = 32  # Reserve 32 registers (64 bytes) for strings
        else:
            num_registers = 1
        
        start_register = self.next_register
        self.tag_register_map[tag_name] = {
            "start_register": start_register,
            "num_registers": num_registers,
            "type": tag_type
        }
        
        # Create reverse mapping for reading
        for i in range(num_registers):
            self.register_tag_map[start_register + i] = {
                "tag_name": tag_name,
                "offset": i,
                "type": tag_type
            }
        
        self.next_register += num_registers
        self.logger.debug(f"Allocated registers {start_register}-{start_register + num_registers - 1} for {tag_name} ({tag_type})")
        
        return start_register
    
    def start(self):
        """Start the MODBUS TCP server."""
        if not self.enabled or not MODBUS_AVAILABLE:
            if not MODBUS_AVAILABLE:
                self.logger.warning("MODBUS TCP publisher is disabled (library not available)")
            else:
                self.logger.info("MODBUS TCP publisher is disabled")
            return

        try:
            host = self.config.get("host", "0.0.0.0")
            port = self.config.get("port", 502)
            self.unit_id = int(self.config.get("unit_id", 1))

            # Initialize register mapping from config
            register_mapping = self.config.get("register_mapping", {})
            for tag_name, mapping in register_mapping.items():
                tag_type = mapping.get("type", "float")
                if "register" in mapping:
                    # Use explicit register assignment
                    start_reg = mapping["register"]
                    num_regs = 2 if tag_type == "float" else 1
                    self.tag_register_map[tag_name] = {
                        "start_register": start_reg,
                        "num_registers": num_regs,
                        "type": tag_type
                    }
                    self.next_register = max(self.next_register, start_reg + num_regs)

            # Device identification
            identity = ModbusDeviceIdentification()
            identity.VendorName = 'OPC UA Gateway'
            identity.ProductCode = 'OPCUA-MB'
            identity.VendorUrl = 'https://github.com/Embernet-ai/Emberburn'
            identity.ProductName = 'OPC UA to MODBUS Bridge'
            identity.ModelName = 'MODBUS TCP Server'
            identity.MajorMinorRevision = '1.0.0'

            # One device, 65535 registers (addresses 0 to 65534) initialised to 0. The
            # registers are shared: holding registers, input registers and coils all
            # read the same cells.
            # pymodbus 3.17 moved the identity from a SimDevice argument into the control block it takes as `mcb`;
            # 3.16 still takes `identity`. Ask the installed class which, so the range in requirements.txt keeps working.
            sim_args = dict(simdata=[SimData(0, count=65535, values=0, datatype=DataType.REGISTERS)])
            if "mcb" in inspect.signature(SimDevice.__init__).parameters and ModbusControlBlock is not None:
                sim_args["mcb"] = ModbusControlBlock(identity)
            else:
                sim_args["identity"] = identity
            device = SimDevice(self.unit_id, **sim_args)

            ready = threading.Event()
            failure: list = []

            def run_server():
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                self._loop = loop

                async def serve():
                    self.server = ModbusTcpServer(device, address=(host, port))
                    task = asyncio.ensure_future(self.server.serve_forever())
                    for _ in range(100):
                        if self.server.is_active():
                            break
                        if task.done():
                            task.result()
                        await asyncio.sleep(0.05)
                    ready.set()
                    await task

                try:
                    loop.run_until_complete(serve())
                except Exception as exc:  # port in use, bad address: say so instead of dying silently
                    failure.append(exc)
                    ready.set()
                finally:
                    loop.close()

            self.server_thread = threading.Thread(target=run_server, daemon=True)
            self.server_thread.start()
            ready.wait(10)
            if failure:
                raise failure[0]
            if self.server is None or not self.server.is_active():
                raise RuntimeError(f"the server did not start listening on {host}:{port}")
            self.running = True

            self.logger.info(f"MODBUS TCP server started on {host}:{port} (unit {self.unit_id})")
            self.logger.info(f"Allocated {self.next_register} MODBUS registers")

        except Exception as e:
            self.logger.error(f"Failed to start MODBUS TCP publisher: {e}")
            self.running = False

    def stop(self):
        """Stop the MODBUS TCP server."""
        if self.running:
            self.running = False
            if self._loop is not None and self.server is not None:
                try:
                    asyncio.run_coroutine_threadsafe(self.server.shutdown(), self._loop).result(5)
                except Exception as exc:
                    self.logger.debug(f"MODBUS TCP shutdown: {exc}")
            self.logger.info("MODBUS TCP publisher stopped")

    def value_to_registers(self, value: Any, tag_type: str) -> list:
        """
        Convert a value to MODBUS register values.
        
        Args:
            value: The value to convert
            tag_type: Type of the value
            
        Returns:
            List of register values (16-bit integers)
        """
        if tag_type == "float":
            # Convert float to 2 registers (32-bit IEEE 754)
            packed = struct.pack('>f', float(value))
            reg1, reg2 = struct.unpack('>HH', packed)
            return [reg1, reg2]
        
        elif tag_type == "int":
            # Convert int to 1 register (signed 16-bit)
            # Handle values outside 16-bit range
            int_value = int(value)
            if int_value > 32767:
                int_value = 32767
            elif int_value < -32768:
                int_value = -32768
            # Convert to unsigned for register storage
            reg_value = int_value & 0xFFFF
            return [reg_value]
        
        elif tag_type == "bool":
            # Convert bool to 1 register (0 or 1)
            return [1 if value else 0]
        
        elif tag_type == "string":
            # Convert string to registers (2 chars per register)
            str_value = str(value)[:64]  # Limit to 64 chars
            registers = []
            for i in range(0, len(str_value), 2):
                char1 = ord(str_value[i]) if i < len(str_value) else 0
                char2 = ord(str_value[i + 1]) if i + 1 < len(str_value) else 0
                registers.append((char1 << 8) | char2)
            # Pad to 32 registers
            while len(registers) < 32:
                registers.append(0)
            return registers
        
        return [0]
    
    def publish(self, tag_name: str, value: Any, timestamp: Optional[float] = None):
        """
        Update MODBUS registers with tag value.
        
        Args:
            tag_name: Name of the tag
            value: Tag value
            timestamp: Optional timestamp (not used in MODBUS)
        """
        if not self.enabled or not self.running or not MODBUS_AVAILABLE:
            return
        
        try:
            # Get or allocate registers for this tag
            if tag_name not in self.tag_register_map:
                # Auto-allocate if not in mapping
                tag_type = "float"  # Default to float
                if isinstance(value, bool):
                    tag_type = "bool"
                elif isinstance(value, int):
                    tag_type = "int"
                elif isinstance(value, str):
                    tag_type = "string"
                
                self.allocate_registers(tag_name, tag_type)
            
            tag_info = self.tag_register_map[tag_name]
            start_register = tag_info["start_register"]
            tag_type = tag_info["type"]
            
            # Convert value to register values
            register_values = self.value_to_registers(value, tag_type)
            
            # Update the registers in the datastore (function code 3 addresses the
            # shared register cells; the server's own loop applies the write)
            asyncio.run_coroutine_threadsafe(
                self.server.async_setValues(self.unit_id, 3, start_register, register_values), self._loop)

            self.logger.debug(f"Updated MODBUS registers {start_register}-{start_register + len(register_values) - 1}: {tag_name} = {value}")
            
        except Exception as e:
            self.logger.error(f"Error publishing to MODBUS: {e}")
    
    def get_register_map(self) -> Dict[str, Any]:
        """
        Get the current register mapping for documentation.
        
        Returns:
            Dictionary mapping tag names to register info
        """
        return self.tag_register_map.copy()


class AlarmsPublisher(DataPublisher):
    """
    Alarms & Notifications Publisher - Because sometimes things go wrong
    
    Monitors tag values against configurable thresholds and sends alerts via:
    - Email (SMTP)
    - Slack (Webhooks)
    - SMS (Twilio)
    - Logging (always enabled)
    
    Features:
    - Threshold-based alerting (>, <, ==, !=)
    - Priority levels (INFO, WARNING, CRITICAL)
    - On-delay (`delay_seconds`): the condition must hold this long before the
      alarm raises. Distinct from `debounce_seconds`, which only rate-limits
      notifications for an alarm that has already raised. Process alarms are
      almost always specified as a delay — "High-High -12 (10 min delay)" means
      a cold room dipping past the limit for one scan is not an alarm, it is a
      door being opened.
    - Alarm history
    - Multiple notification channels
    - Auto-clear when values return to normal

    Because at 3 AM, you want to know if the reactor temperature is getting spicy.
    """
    
    PRIORITY_INFO = "INFO"
    PRIORITY_WARNING = "WARNING"
    PRIORITY_CRITICAL = "CRITICAL"
    
    def __init__(self, config: Dict[str, Any], logger: Optional[logging.Logger] = None):
        """
        Initialize the alarms publisher.
        
        Config structure:
        {
            "enabled": true,
            "rules": [
                {
                    "name": "High Temperature",
                    "tag": "Temperature",
                    "condition": ">",
                    "threshold": 25.0,
                    "priority": "CRITICAL",
                    "delay_seconds": 600,
                    "debounce_seconds": 60,
                    "message": "Temperature is too high!"
                }
            ],
            "notifications": {
                "email": {...},
                "slack": {...},
                "sms": {...}
            },
            "history_size": 1000
        }
        """
        super().__init__(config, logger)
        
        self.rules = config.get("rules", [])
        self.notifications_config = config.get("notifications", {})
        self.history_size = config.get("history_size", 1000)
        
        # Active alarms tracking
        self.active_alarms = {}  # tag_name -> alarm_info
        self.alarm_history = deque(maxlen=self.history_size)

        # rule_key -> timestamp the condition was first seen, for on-delay.
        # Cleared the moment the condition stops holding, so the delay always
        # measures one continuous excursion rather than an accumulation.
        self.pending_alarms = {}

        # Last notification time per rule (for debouncing)
        self.last_notification = {}  # rule_name -> timestamp
        
        # Parse rules
        self.parsed_rules = []
        for rule in self.rules:
            self.parsed_rules.append({
                "name": rule.get("name", "Unnamed Rule"),
                "tag": rule.get("tag"),
                "condition": rule.get("condition", ">"),
                "threshold": rule.get("threshold"),
                "priority": rule.get("priority", self.PRIORITY_WARNING),
                "delay_seconds": float(rule.get("delay_seconds", 0)),
                "debounce_seconds": rule.get("debounce_seconds", 60),
                "message": rule.get("message", "Alarm triggered"),
                "auto_clear": rule.get("auto_clear", True),
                "channels": rule.get("channels", ["log"])  # log, email, slack, sms
            })
        
        self.logger.info(f"Alarms publisher initialized with {len(self.parsed_rules)} rules")
    
    def start(self):
        """Start the alarms publisher."""
        if not self.enabled:
            self.logger.info("Alarms publisher is disabled")
            return
        
        self.running = True
        self.logger.info(f"Alarms publisher started - monitoring {len(self.parsed_rules)} rules")
    
    def stop(self):
        """Stop the alarms publisher."""
        self.running = False
        self.logger.info("Alarms publisher stopped")
    
    def publish(self, tag_name: str, value: Any, timestamp: Optional[float] = None):
        """
        Check tag value against alarm rules.
        
        Args:
            tag_name: Name of the tag
            value: Tag value
            timestamp: Optional timestamp
        """
        if not self.enabled or not self.running:
            return

        # `or` would treat a legitimate 0.0 as absent. Harmless where a
        # timestamp is only recorded for display, not where it is subtracted to
        # measure an on-delay.
        now = timestamp if timestamp is not None else time.time()

        # Check each rule that applies to this tag
        for rule in self.parsed_rules:
            if rule["tag"] != tag_name:
                continue

            # Evaluate condition
            triggered = self._evaluate_condition(value, rule["condition"], rule["threshold"])

            rule_key = f"{rule['name']}_{tag_name}"

            if triggered:
                # Alarm condition met
                if rule_key not in self.active_alarms:
                    delay = rule["delay_seconds"]
                    if delay > 0:
                        first_seen = self.pending_alarms.setdefault(rule_key, now)
                        if now - first_seen < delay:
                            # Still inside the on-delay — not an alarm yet.
                            continue
                    self.pending_alarms.pop(rule_key, None)
                    # New alarm
                    self._trigger_alarm(rule, tag_name, value, timestamp)
                else:
                    # Alarm already active, just update value
                    self.active_alarms[rule_key]["last_value"] = value
                    self.active_alarms[rule_key]["last_update"] = now
            else:
                # Alarm condition not met — the excursion ended, so any part-way
                # on-delay is abandoned rather than resumed on the next dip.
                self.pending_alarms.pop(rule_key, None)
                if rule_key in self.active_alarms and rule["auto_clear"]:
                    # Clear alarm
                    self._clear_alarm(rule, tag_name, value, timestamp)
    
    def _evaluate_condition(self, value: Any, condition: str, threshold: Any) -> bool:
        """Evaluate if value meets alarm condition."""
        try:
            if condition == ">":
                return float(value) > float(threshold)
            elif condition == ">=":
                return float(value) >= float(threshold)
            elif condition == "<":
                return float(value) < float(threshold)
            elif condition == "<=":
                return float(value) <= float(threshold)
            elif condition == "==":
                return value == threshold
            elif condition == "!=":
                return value != threshold
            else:
                self.logger.warning(f"Unknown condition: {condition}")
                return False
        except (ValueError, TypeError) as e:
            self.logger.error(f"Error evaluating condition: {e}")
            return False
    
    def _trigger_alarm(self, rule: Dict, tag_name: str, value: Any, timestamp: Optional[float]):
        """Trigger a new alarm."""
        rule_key = f"{rule['name']}_{tag_name}"
        # Subtracted below for the debounce window — see publish().
        now = timestamp if timestamp is not None else time.time()

        # Check debounce
        if rule_key in self.last_notification:
            time_since_last = now - self.last_notification[rule_key]
            if time_since_last < rule["debounce_seconds"]:
                self.logger.debug(f"Alarm {rule_key} debounced ({time_since_last:.1f}s < {rule['debounce_seconds']}s)")
                return
        
        # Create alarm record
        alarm = {
            "rule_name": rule["name"],
            "tag": tag_name,
            "priority": rule["priority"],
            "message": rule["message"],
            "condition": f"{rule['condition']} {rule['threshold']}",
            "triggered_value": value,
            "last_value": value,
            "triggered_at": now,
            "last_update": now,
            "cleared_at": None,
            "status": "ACTIVE"
        }
        
        self.active_alarms[rule_key] = alarm
        self.alarm_history.append(alarm.copy())
        
        # Send notifications
        self._send_notifications(alarm, rule["channels"])
        
        self.last_notification[rule_key] = now
        
        # Log
        priority_emoji = {"INFO": "ℹ️", "WARNING": "⚠️", "CRITICAL": "🚨"}
        emoji = priority_emoji.get(rule["priority"], "⚠️")
        self.logger.warning(
            f"{emoji} ALARM TRIGGERED: {rule['name']} - {tag_name}={value} {rule['condition']} {rule['threshold']} - {rule['message']}"
        )
    
    def _clear_alarm(self, rule: Dict, tag_name: str, value: Any, timestamp: Optional[float]):
        """Clear an active alarm."""
        rule_key = f"{rule['name']}_{tag_name}"
        now = timestamp if timestamp is not None else time.time()

        alarm = self.active_alarms[rule_key]
        alarm["status"] = "CLEARED"
        alarm["cleared_at"] = now
        alarm["cleared_value"] = value
        
        # Update history
        self.alarm_history.append(alarm.copy())
        
        # Remove from active
        del self.active_alarms[rule_key]
        
        # Log
        self.logger.info(
            f"✅ ALARM CLEARED: {rule['name']} - {tag_name}={value} (was {alarm['triggered_value']})"
        )
        
        # Optionally send clear notification
        if "clear" in rule.get("channels", []):
            clear_alarm = alarm.copy()
            clear_alarm["message"] = f"CLEARED: {rule['message']}"
            self._send_notifications(clear_alarm, rule["channels"])
    
    def _send_notifications(self, alarm: Dict, channels: list):
        """Send alarm notifications to configured channels."""
        for channel in channels:
            if channel == "log":
                # Already logged
                pass
            elif channel == "email":
                self._send_email(alarm)
            elif channel == "slack":
                self._send_slack(alarm)
            elif channel == "sms":
                self._send_sms(alarm)
    
    def _send_email(self, alarm: Dict):
        """Send email notification."""
        email_config = self.notifications_config.get("email", {})
        if not email_config.get("enabled", False):
            return
        
        try:
            smtp_server = email_config.get("smtp_server", "localhost")
            smtp_port = email_config.get("smtp_port", 587)
            username = email_config.get("username", "")
            password = email_config.get("password", "")
            from_addr = email_config.get("from", "opcua@fireball.local")
            to_addrs = email_config.get("to", [])
            
            if not to_addrs:
                return
            
            # Create message
            msg = MIMEMultipart()
            msg["From"] = from_addr
            msg["To"] = ", ".join(to_addrs)
            msg["Subject"] = f"[{alarm['priority']}] {alarm['rule_name']} - {alarm['tag']}"
            
            body = f"""
            Alarm: {alarm['rule_name']}
            Priority: {alarm['priority']}
            Tag: {alarm['tag']}
            Value: {alarm['triggered_value']}
            Condition: {alarm['condition']}
            Message: {alarm['message']}
            Time: {datetime.fromtimestamp(alarm['triggered_at']).strftime('%Y-%m-%d %H:%M:%S')}
            Status: {alarm['status']}
            """
            
            msg.attach(MIMEText(body, "plain"))
            
            # Send
            with smtplib.SMTP(smtp_server, smtp_port) as server:
                if username and password:
                    server.starttls()
                    server.login(username, password)
                server.send_message(msg)
            
            self.logger.info(f"Email notification sent for alarm: {alarm['rule_name']}")
            
        except Exception as e:
            self.logger.error(f"Error sending email notification: {e}")
    
    def _send_slack(self, alarm: Dict):
        """Send Slack notification via webhook."""
        slack_config = self.notifications_config.get("slack", {})
        if not slack_config.get("enabled", False):
            return
        
        try:
            webhook_url = slack_config.get("webhook_url")
            if not webhook_url:
                return
            
            # Priority colors
            color_map = {
                "INFO": "#36a64f",
                "WARNING": "#ff9900",
                "CRITICAL": "#ff0000"
            }
            
            # Create Slack message
            payload = {
                "attachments": [
                    {
                        "color": color_map.get(alarm["priority"], "#808080"),
                        "title": f"[{alarm['priority']}] {alarm['rule_name']}",
                        "text": alarm["message"],
                        "fields": [
                            {"title": "Tag", "value": alarm["tag"], "short": True},
                            {"title": "Value", "value": str(alarm["triggered_value"]), "short": True},
                            {"title": "Condition", "value": alarm["condition"], "short": True},
                            {"title": "Status", "value": alarm["status"], "short": True}
                        ],
                        "footer": "OPC UA Alarm System",
                        "ts": int(alarm["triggered_at"])
                    }
                ]
            }
            
            response = requests.post(webhook_url, json=payload, timeout=5)
            response.raise_for_status()
            
            self.logger.info(f"Slack notification sent for alarm: {alarm['rule_name']}")
            
        except Exception as e:
            self.logger.error(f"Error sending Slack notification: {e}")
    
    def _send_sms(self, alarm: Dict):
        """Send SMS notification via Twilio."""
        if not TWILIO_AVAILABLE:
            self.logger.warning("Twilio library not available for SMS notifications")
            return
        
        sms_config = self.notifications_config.get("sms", {})
        if not sms_config.get("enabled", False):
            return
        
        try:
            account_sid = sms_config.get("account_sid")
            auth_token = sms_config.get("auth_token")
            from_number = sms_config.get("from_number")
            to_numbers = sms_config.get("to_numbers", [])
            
            if not all([account_sid, auth_token, from_number, to_numbers]):
                return
            
            client = TwilioClient(account_sid, auth_token)
            
            message_body = f"[{alarm['priority']}] {alarm['rule_name']}: {alarm['tag']}={alarm['triggered_value']} {alarm['condition']}. {alarm['message']}"
            
            for to_number in to_numbers:
                client.messages.create(
                    body=message_body,
                    from_=from_number,
                    to=to_number
                )
            
            self.logger.info(f"SMS notification sent for alarm: {alarm['rule_name']}")
            
        except Exception as e:
            self.logger.error(f"Error sending SMS notification: {e}")
    
    def get_active_alarms(self) -> list:
        """Get list of currently active alarms."""
        return list(self.active_alarms.values())
    
    def get_alarm_history(self, limit: int = 100) -> list:
        """Get alarm history."""
        history_list = list(self.alarm_history)
        return history_list[-limit:] if limit else history_list
    
    def acknowledge_alarm(self, rule_name: str, tag_name: str, user: str = "system"):
        """Acknowledge an active alarm (doesn't clear it, just marks as acknowledged)."""
        rule_key = f"{rule_name}_{tag_name}"
        if rule_key in self.active_alarms:
            self.active_alarms[rule_key]["acknowledged"] = True
            self.active_alarms[rule_key]["acknowledged_by"] = user
            self.active_alarms[rule_key]["acknowledged_at"] = time.time()
            self.logger.info(f"Alarm acknowledged by {user}: {rule_name} - {tag_name}")
            return True
        return False


class InfluxDBPublisher(DataPublisher):
    """
    InfluxDB Publisher - Time-series database storage
    
    Writes tag data to InfluxDB for:
    - Historical data storage
    - Trend analysis
    - Grafana dashboards
    - Long-term data retention
    - Analytics and reporting
    
    Because sometimes you need to know what happened last Tuesday at 3:47 PM.
    And because "if it's not in the database, it didn't happen."
    """
    
    def __init__(self, config: Dict[str, Any], logger: Optional[logging.Logger] = None):
        """
        Initialize the InfluxDB publisher.
        
        Config structure:
        {
            "enabled": true,
            "url": "http://localhost:8086",
            "token": "your-influx-token",
            "org": "fireball-industries",
            "bucket": "industrial-data",
            "measurement": "opcua_tags",
            "batch_size": 100,
            "flush_interval": 1000  // milliseconds
        }
        """
        super().__init__(config, logger)
        
        if not INFLUXDB_AVAILABLE:
            self.logger.warning("InfluxDB client library not available. Install with: pip install influxdb-client")
            self.enabled = False
            return
        
        self.url = config.get("url", "http://localhost:8086")
        self.token = config.get("token", "")
        self.org = config.get("org", "fireball-industries")
        self.bucket = config.get("bucket", "industrial-data")
        self.measurement = config.get("measurement", "opcua_tags")
        self.batch_size = config.get("batch_size", 100)
        self.flush_interval = config.get("flush_interval", 1000)

        # device_id/protocol: how a downstream consumer (e.g. the Embernet
        # dashboard's /api/device/task-metrics) tells one simulated device's
        # points apart from another's. Precedence: explicit config value,
        # then EMBERBURN_DEVICE_ID (set per-deployment when running one
        # Emberburn instance per device — a shared config with a hardcoded
        # device_id would make every instance report under the same
        # identity), then the pod/container hostname, unique per instance
        # in any Kubernetes Deployment/StatefulSet with no extra wiring.
        self.device_id = config.get("device_id") or os.environ.get("EMBERBURN_DEVICE_ID") or socket.gethostname()
        self.protocol = config.get("protocol", "emberburn")

        self.client = None
        self.write_api = None

        # Additional tags to add to each point
        self.global_tags = config.get("tags", {})
        
    def start(self):
        """Start the InfluxDB publisher."""
        if not self.enabled or not INFLUXDB_AVAILABLE:
            if not INFLUXDB_AVAILABLE:
                self.logger.warning("InfluxDB publisher is disabled (library not available)")
            else:
                self.logger.info("InfluxDB publisher is disabled")
            return
        
        try:
            # Create InfluxDB client
            self.client = InfluxDBClient(
                url=self.url,
                token=self.token,
                org=self.org
            )
            
            # Create write API with batching
            self.write_api = self.client.write_api(
                write_options=SYNCHRONOUS
            )
            
            # Test connection by pinging
            health = self.client.health()
            if health.status == "pass":
                self.logger.info(f"InfluxDB publisher started: {self.url} -> {self.bucket}")
                self.running = True
            else:
                self.logger.error(f"InfluxDB health check failed: {health.message}")
                self.enabled = False
                
        except Exception as e:
            self.logger.error(f"Failed to start InfluxDB publisher: {e}")
            self.enabled = False
    
    def stop(self):
        """Stop the InfluxDB publisher."""
        if self.write_api:
            try:
                self.write_api.close()
                self.logger.debug("InfluxDB write API closed")
            except Exception as e:
                self.logger.error(f"Error closing InfluxDB write API: {e}")
        
        if self.client:
            try:
                self.client.close()
                self.logger.info("InfluxDB publisher stopped")
            except Exception as e:
                self.logger.error(f"Error closing InfluxDB client: {e}")
        
        self.running = False
    
    def publish(self, tag_name: str, value: Any, timestamp: Optional[float] = None):
        """
        Write tag value to InfluxDB.
        
        Args:
            tag_name: Name of the tag
            value: Tag value
            timestamp: Optional timestamp (uses current time if not provided)
        """
        if not self.enabled or not self.running or not INFLUXDB_AVAILABLE:
            return
        
        try:
            # Create point
            point = Point(self.measurement)

            # "tag" kept for existing consumers of this publisher; "tag_name"
            # added alongside it because that's the key a downstream reader
            # (e.g. the Embernet dashboard's tsdb.QueryDeviceMetrics) actually
            # filters on — same value, two keys, so nobody already reading
            # "tag" breaks.
            point.tag("tag", tag_name)
            point.tag("tag_name", tag_name)
            point.tag("device_id", self.device_id)
            point.tag("protocol", self.protocol)

            # Add global tags
            for tag_key, tag_value in self.global_tags.items():
                point.tag(tag_key, tag_value)
            
            # Add value as field (type-specific)
            if isinstance(value, bool):
                point.field("value_bool", value)
                point.field("value", 1 if value else 0)  # Numeric representation
            elif isinstance(value, int):
                point.field("value_int", value)
                point.field("value", float(value))
            elif isinstance(value, float):
                point.field("value_float", value)
                point.field("value", value)
            elif isinstance(value, str):
                point.field("value_string", value)
                # Try to parse as number for graphing
                try:
                    point.field("value", float(value))
                except (ValueError, TypeError):
                    pass
            else:
                point.field("value_string", str(value))
            
            # Set timestamp
            if timestamp:
                # Convert to nanoseconds (InfluxDB native precision)
                point.time(int(timestamp * 1e9), WritePrecision.NS)
            
            # Write to InfluxDB
            self.write_api.write(bucket=self.bucket, org=self.org, record=point)
            
            self.logger.debug(f"Wrote to InfluxDB: {tag_name} = {value}")
            
        except Exception as e:
            self.logger.error(f"Error writing to InfluxDB: {e}")


class GraphQLPublisher(DataPublisher):
    """
    GraphQL API Publisher - Modern query interface
    
    Provides a GraphQL endpoint for querying tag data with advanced features:
    - Flexible queries (get specific fields you need)
    - Real-time subscriptions (future)
    - Typed schema with introspection
    - Query batching
    - Filtering and pagination
    
    GraphQL is like REST API but you're in control of exactly what data you get back.
    No more over-fetching, no more under-fetching. Just vibes.
    """
    
    def __init__(self, config: Dict[str, Any], logger: Optional[logging.Logger] = None):
        """
        Initialize the GraphQL publisher.
        
        Config structure:
        {
            "enabled": true,
            "host": "0.0.0.0",
            "port": 5002,
            "graphiql": false, // GraphiQL IDE — needs internet, see below
            "cors_enabled": true
        }
        """
        super().__init__(config, logger)
        
        if not GRAPHQL_AVAILABLE:
            self.logger.warning("GraphQL libraries not available. Install with: pip install graphene")
            self.enabled = False
            return

        self.app = Flask(__name__)
        if config.get("cors_enabled", True):
            CORS(self.app)

        self.tags_data = {}  # In-memory tag storage
        self.server_thread = None

        # Build GraphQL schema
        self._setup_schema()

        # Add GraphQL endpoint
        host = config.get("host", "0.0.0.0")
        port = config.get("port", 5002)
        # Defaults off: the IDE loads React and GraphiQL from a public CDN, which
        # is unreachable in the air-gapped clusters EmberBurn ships into. The
        # GraphQL API itself has no external dependency — only the IDE does.
        graphiql = config.get("graphiql", False)

        self._setup_routes(graphiql)

        self.logger.info(f"GraphQL publisher initialized on http://{host}:{port}/graphql")
        if graphiql:
            self.logger.info(f"GraphiQL IDE available at http://{host}:{port}/graphql")
    
    def _setup_schema(self):
        """Setup GraphQL schema with types and queries."""

        # Resolvers close over the publisher rather than reading class attributes
        # off Query: graphene hands the resolver the *root value* (None for
        # top-level queries), so `self.tags_data` inside a resolver would never
        # find the data. The closure also picks up tag_metadata, which the server
        # attaches to the publisher after __init__ has already run.
        publisher = self

        # Define Tag type
        class TagType(graphene.ObjectType):
            name = graphene.String(description="Tag name")
            value = graphene.Field(
                graphene.String,
                description="Tag value (can be string, float, int, or bool)"
            )
            type = graphene.String(description="Data type of the tag")
            timestamp = graphene.Float(description="Last update timestamp")
            description = graphene.String(description="Tag description")
            units = graphene.String(description="Engineering units")
            min_value = graphene.Float(description="Minimum value")
            max_value = graphene.Float(description="Maximum value")
            category = graphene.String(description="Tag category")
            quality = graphene.String(description="Tag quality (good, bad, uncertain)")
            writable = graphene.Boolean(description="Whether tag is writable")
            simulation_type = graphene.String(description="Simulation type if simulated")
            
            def resolve_value(self, info):
                # Return value as string for generic handling
                return str(self.value) if self.value is not None else None
        
        # Define Statistics type
        class TagStatsType(graphene.ObjectType):
            count = graphene.Int(description="Total number of tags")
            tags = graphene.List(graphene.String, description="List of tag names")

        def build_tag(name, tag_data):
            """Assemble a TagType from stored tag data plus any known metadata."""
            metadata = getattr(publisher, 'tag_metadata', {}).get(name, {})
            return TagType(
                name=name,
                value=tag_data.get('value'),
                type=metadata.get('type', tag_data.get('type', 'unknown')),
                timestamp=tag_data.get('timestamp'),
                description=metadata.get('description', ''),
                units=metadata.get('units', ''),
                min_value=metadata.get('min'),
                max_value=metadata.get('max'),
                category=metadata.get('category', 'general'),
                quality=metadata.get('quality', 'good'),
                writable=metadata.get('writable', False),
                simulation_type=metadata.get('simulation_type')
            )

        # Define Query type
        class Query(graphene.ObjectType):
            # Get single tag
            tag = graphene.Field(
                TagType,
                name=graphene.String(required=True, description="Tag name to query"),
                description="Query a single tag by name"
            )
            
            # Get all tags
            tags = graphene.List(
                TagType,
                filter=graphene.String(description="Filter tags by name pattern"),
                description="Query all tags, optionally filtered"
            )
            
            # Get tag statistics
            stats = graphene.Field(
                TagStatsType,
                description="Get statistics about available tags"
            )
            
            def resolve_tag(root, info, name):
                """Resolve single tag query."""
                tag_data = publisher.tags_data.get(name)
                if tag_data is None:
                    return None
                return build_tag(name, tag_data)

            def resolve_tags(root, info, filter=None):
                """Resolve all tags query with optional filtering."""
                tags = []
                # Snapshot the dict: publish() writes to it from the polling
                # thread, which would otherwise resize it mid-iteration.
                for name, tag_data in list(publisher.tags_data.items()):
                    # Apply filter if provided
                    if filter and filter.lower() not in name.lower():
                        continue

                    tags.append(build_tag(name, tag_data))
                return tags

            def resolve_stats(root, info):
                """Resolve stats query."""
                return TagStatsType(
                    count=len(publisher.tags_data),
                    tags=list(publisher.tags_data.keys())
                )

        # Create schema
        self.schema = graphene.Schema(query=Query)

    def _setup_routes(self, graphiql: bool):
        """
        Register the /graphql endpoint.

        Hand-rolled over graphene's schema.execute() rather than a view library:
        flask-graphql is unmaintained and pins graphql-core<3, which cannot
        coexist with graphene 3.

        Args:
            graphiql: Serve the GraphiQL IDE for plain browser GETs
        """

        @self.app.route('/graphql', methods=['GET', 'POST'])
        def graphql_endpoint():
            """Execute a GraphQL query and return the JSON result."""
            payload = request.get_json(silent=True) or {}
            query = payload.get('query') or request.args.get('query')

            # A browser hitting /graphql with no query gets the IDE, matching
            # what flask-graphql used to serve here.
            if not query:
                if request.method == 'GET' and graphiql:
                    return self._graphiql_html()
                return jsonify({"errors": [{"message": "Must provide query string."}]}), 400

            try:
                result = self.schema.execute(
                    query,
                    variables=payload.get('variables'),
                    operation_name=payload.get('operationName') or request.args.get('operationName')
                )
            except Exception as e:
                self.logger.error(f"Error executing GraphQL query: {e}")
                return jsonify({"errors": [{"message": str(e)}]}), 500

            response = {}
            if result.errors:
                for error in result.errors:
                    self.logger.warning(f"GraphQL query error: {error}")
                response["errors"] = [
                    error.formatted if hasattr(error, 'formatted') else {"message": str(error)}
                    for error in result.errors
                ]
            if result.data is not None:
                response["data"] = result.data

            # Partial results still return 200; only a total failure is a 400.
            status = 400 if result.errors and result.data is None else 200
            return jsonify(response), status

    def _graphiql_html(self) -> str:
        """
        Render the GraphiQL IDE page.

        Opt-in only ("graphiql": true) because these assets come from a public
        CDN. In an air-gapped cluster the page loads but stays blank — the API
        keeps working regardless. Vendoring GraphiQL would add ~1MB to the image
        for a developer convenience, so it is left as a deliberate opt-in.
        """
        return """<!DOCTYPE html>
<html>
  <head>
    <title>GraphiQL - Emberburn</title>
    <style>body { height: 100vh; margin: 0; } #graphiql { height: 100vh; }</style>
    <link rel="stylesheet" href="https://unpkg.com/graphiql@3.0.9/graphiql.min.css" />
  </head>
  <body>
    <div id="graphiql">Loading GraphiQL...</div>
    <script crossorigin src="https://unpkg.com/react@18/umd/react.production.min.js"></script>
    <script crossorigin src="https://unpkg.com/react-dom@18/umd/react-dom.production.min.js"></script>
    <script crossorigin src="https://unpkg.com/graphiql@3.0.9/graphiql.min.js"></script>
    <script>
      const root = ReactDOM.createRoot(document.getElementById('graphiql'));
      root.render(
        React.createElement(GraphiQL, {
          fetcher: GraphiQL.createFetcher({ url: window.location.pathname })
        })
      );
    </script>
  </body>
</html>"""


    def start(self):
        """Start the GraphQL API server."""
        if not self.enabled or not GRAPHQL_AVAILABLE:
            if not GRAPHQL_AVAILABLE:
                self.logger.warning("GraphQL publisher is disabled (libraries not available)")
            else:
                self.logger.info("GraphQL publisher is disabled")
            return
        
        try:
            host = self.config.get("host", "0.0.0.0")
            port = self.config.get("port", 5002)
            
            def run_server():
                self.app.run(host=host, port=port, debug=False, use_reloader=False)
            
            self.server_thread = threading.Thread(target=run_server, daemon=True)
            self.server_thread.start()
            
            self.logger.info(f"GraphQL API server started on http://{host}:{port}/graphql")
            
        except Exception as e:
            self.logger.error(f"Failed to start GraphQL publisher: {e}")
    
    def stop(self):
        """Stop the GraphQL API server."""
        # Flask doesn't have a graceful shutdown in this mode
        # The daemon thread will stop when the main process stops
        self.logger.info("GraphQL publisher stopped")
    
    def publish(self, tag_name: str, value: Any, timestamp: Optional[float] = None):
        """
        Update tag value in GraphQL data store.
        
        Args:
            tag_name: Name of the tag
            value: Tag value
            timestamp: Optional timestamp
        """
        if not self.enabled or not GRAPHQL_AVAILABLE:
            return
        
        # Determine type
        value_type = type(value).__name__
        
        # Store tag data
        self.tags_data[tag_name] = {
            "value": value,
            "type": value_type,
            "timestamp": timestamp or time.time()
        }


class OPCUAClientPublisher(DataPublisher):
    """
    OPC UA Client Publisher - Push data to other OPC UA servers
    
    This publisher acts as an OPC UA client and writes tag values to
    nodes on remote OPC UA servers. Useful for pushing data to:
    - Ignition's OPC UA server
    - KEPServerEX
    - Other OPC UA servers in the network
    - Historian systems with OPC UA interfaces
    
    Features:
    - Auto-connect and reconnect on disconnection
    - Node browsing and creation
    - Multiple server support
    - Username/password authentication
    - Certificate-based security (if configured)
    - Automatic namespace handling
    """
    
    def __init__(self, config: Dict[str, Any], logger: Optional[logging.Logger] = None):
        """
        Initialize the OPC UA Client publisher.
        
        Config structure:
        {
            "enabled": true,
            "servers": [
                {
                    "url": "opc.tcp://remote-server:4840",
                    "name": "Ignition Server",
                    "username": "admin",  # Optional
                    "password": "password",  # Optional
                    "namespace": 2,  # Namespace index for creating nodes
                    "base_node": "ns=2;s=Gateway/",  # Base node path
                    "auto_create_nodes": true,  # Create nodes if they don't exist
                    "node_mapping": {  # Optional: map tag names to specific node IDs
                        "Temperature": "ns=2;s=Gateway/Temperature",
                        "Pressure": "ns=2;s=Gateway/Pressure"
                    }
                }
            ],
            "reconnect_interval": 5  # Seconds between reconnection attempts
        }
        """
        super().__init__(config, logger)
        
        if not OPCUA_CLIENT_AVAILABLE:
            self.logger.warning("OPC UA Client library not available. Install with: pip install opcua")
            self.enabled = False
            return
        
        self.servers_config = config.get("servers", [])
        self.reconnect_interval = config.get("reconnect_interval", 5)
        
        # Track client connections
        self.clients = {}  # server_name -> {"client": OPCUAClient, "connected": bool, "nodes": {}}
        self.running = False
        self.reconnect_thread = None
        # Per-server reconnect pacing. `reconnect_interval` stays the first
        # wait, so a configured value keeps meaning what it always did; the
        # backoff only adds a ceiling for a server that is not coming back.
        self._backoffs = {}
        
        self.logger.info(f"OPC UA Client publisher initialized with {len(self.servers_config)} server(s)")
    
    def start(self):
        """Start the OPC UA client publisher."""
        if not self.enabled:
            return
        
        self.running = True
        
        # Connect to all configured servers
        for server_config in self.servers_config:
            self._connect_to_server(server_config)
        
        # Start reconnection thread
        self.reconnect_thread = threading.Thread(target=self._reconnect_loop, daemon=True)
        self.reconnect_thread.start()
        
        self.logger.info("OPC UA Client publisher started")
    
    def stop(self):
        """Stop the OPC UA client publisher."""
        if not self.enabled:
            return
        
        self.running = False
        
        # Disconnect all clients
        for server_name, client_info in self.clients.items():
            try:
                if client_info["connected"]:
                    client_info["client"].disconnect()
                    self.logger.info(f"Disconnected from OPC UA server: {server_name}")
            except Exception as e:
                self.logger.error(f"Error disconnecting from {server_name}: {e}")
        
        self.clients.clear()
        self.logger.info("OPC UA Client publisher stopped")
    
    def _refresh_availability(self):
        """
        Recompute whether this publisher can deliver anything at all.

        publish() skips servers that are down and returns normally, so with
        every server down it drops every value while looking exactly like a
        successful publish from the manager's side. Same trap as Sparkplug.
        """
        if not self.clients:
            self.unavailable_reason = None
            return

        live = [name for name, info in self.clients.items() if info["connected"]]
        if live:
            self.unavailable_reason = None
        else:
            self.unavailable_reason = (
                f"no OPC UA server reachable ({len(self.clients)} configured)"
            )

    def _backoff_for(self, server_name: str) -> ConnectionBackoff:
        """Reconnect pacing for one server, created on first use."""
        backoff = self._backoffs.get(server_name)
        if backoff is None:
            backoff = ConnectionBackoff(
                initial=self.reconnect_interval,
                maximum=self.config.get("reconnect_max_seconds", 60.0),
            )
            self._backoffs[server_name] = backoff
        return backoff

    def _connect_to_server(self, server_config: Dict[str, Any]) -> bool:
        """
        Connect to a single OPC UA server.

        Returns True on success. A failure is logged once per outage rather than
        once per attempt: this is driven by the reconnect loop, which used to
        log an info line and an error line on every pass, so a server that was
        never coming back cost two lines every five seconds indefinitely.

        Args:
            server_config: Server configuration dictionary
        """
        server_name = server_config.get("name", server_config["url"])
        url = server_config["url"]
        backoff = self._backoff_for(server_name)

        try:
            client = OPCUAClient(url)
            
            # Set authentication if provided
            if server_config.get("username") and server_config.get("password"):
                client.set_user(server_config["username"])
                client.set_password(server_config["password"])
            
            # Connect
            client.connect()
            
            # Store client info
            self.clients[server_name] = {
                "client": client,
                "connected": True,
                "config": server_config,
                "nodes": {},  # tag_name -> node object cache
                "root": client.get_root_node(),
                "objects": client.get_objects_node()
            }
            
            if backoff.failures:
                self.logger.info(
                    f"Reconnected to OPC UA server: {server_name} ({url}) after "
                    f"{backoff.failures} failed attempt(s)"
                )
            else:
                self.logger.info(f"Connected to OPC UA server: {server_name} ({url})")

            backoff.reset()
            self._refresh_availability()
            return True

        except Exception as e:
            wait = backoff.fail()

            if backoff.failures == 1:
                self.logger.error(f"Failed to connect to {server_name}: {e}")
            else:
                self.logger.debug(
                    f"OPC UA reconnect attempt {backoff.failures} to {server_name} "
                    f"failed: {e} (next in {wait:.0f}s)"
                )

            self.clients[server_name] = {
                "client": None,
                "connected": False,
                "config": server_config,
                "nodes": {}
            }
            self._refresh_availability()
            return False

    # How often the loop looks for work. Whether any given server is actually
    # retried on a pass is decided by its own backoff, not by this tick.
    _RECONNECT_TICK = 1.0

    def _reconnect_loop(self):
        """
        Background thread to reconnect to disconnected servers.

        Attempts are paced per server by ConnectionBackoff. This used to retry
        every disconnected server on a flat five-second interval forever, which
        is the same defect that made a dead Sparkplug broker so expensive: a
        constant retry rate against something that is not coming back.
        """
        while self.running:
            time.sleep(self._RECONNECT_TICK)

            for server_name, client_info in list(self.clients.items()):
                if client_info["connected"]:
                    continue
                if not self._backoff_for(server_name).ready():
                    continue

                self._connect_to_server(client_info["config"])
    
    def _get_or_create_node(self, client_info: Dict[str, Any], tag_name: str):
        """
        Get or create an OPC UA node for a tag.
        
        Args:
            client_info: Client information dictionary
            tag_name: Tag name
            
        Returns:
            Node object or None
        """
        # Check cache first
        if tag_name in client_info["nodes"]:
            return client_info["nodes"][tag_name]
        
        config = client_info["config"]
        client = client_info["client"]
        
        # Check for explicit node mapping
        node_mapping = config.get("node_mapping", {})
        if tag_name in node_mapping:
            node_id = node_mapping[tag_name]
            try:
                node = client.get_node(node_id)
                client_info["nodes"][tag_name] = node
                return node
            except Exception as e:
                self.logger.error(f"Failed to get mapped node {node_id}: {e}")
                return None
        
        # Build node path from base_node + tag_name
        base_node = config.get("base_node", "")
        if base_node:
            node_id = f"{base_node}{tag_name}"
        else:
            namespace = config.get("namespace", 2)
            node_id = f"ns={namespace};s={tag_name}"
        
        try:
            # Try to get existing node
            node = client.get_node(node_id)
            # Verify it exists by reading a value (will throw if doesn't exist)
            _ = node.get_browse_name()
            client_info["nodes"][tag_name] = node
            return node
        except Exception:
            # Node doesn't exist
            if config.get("auto_create_nodes", False):
                try:
                    # Create a new variable node
                    objects = client_info["objects"]
                    namespace = config.get("namespace", 2)
                    
                    # Create the variable
                    node = objects.add_variable(namespace, tag_name, 0.0)
                    node.set_writable()
                    
                    client_info["nodes"][tag_name] = node
                    self.logger.info(f"Created new node: {node_id}")
                    return node
                except Exception as e:
                    self.logger.error(f"Failed to create node {node_id}: {e}")
                    return None
            else:
                self.logger.warning(f"Node {node_id} not found and auto_create_nodes is disabled")
                return None
    
    def publish(self, tag_name: str, value: Any, timestamp: Optional[float] = None):
        """
        Publish tag value to all connected OPC UA servers.
        
        Args:
            tag_name: Name of the tag
            value: Tag value
            timestamp: Optional timestamp (currently not used)
        """
        if not self.enabled:
            return
        
        for server_name, client_info in self.clients.items():
            if not client_info["connected"]:
                continue
            
            try:
                # Get or create the node
                node = self._get_or_create_node(client_info, tag_name)
                if not node:
                    continue
                
                # Convert Python types to OPC UA DataValue
                if isinstance(value, bool):
                    ua_value = ua.DataValue(ua.Variant(value, ua.VariantType.Boolean))
                elif isinstance(value, int):
                    ua_value = ua.DataValue(ua.Variant(value, ua.VariantType.Int32))
                elif isinstance(value, float):
                    ua_value = ua.DataValue(ua.Variant(value, ua.VariantType.Double))
                elif isinstance(value, str):
                    ua_value = ua.DataValue(ua.Variant(value, ua.VariantType.String))
                else:
                    ua_value = ua.DataValue(ua.Variant(str(value), ua.VariantType.String))
                
                # Write the value
                node.set_value(ua_value)
                self.logger.debug(f"Wrote {tag_name}={value} to {server_name}")
                
            except Exception as e:
                self.logger.error(f"Error writing {tag_name} to {server_name}: {e}")
                # Mark as disconnected on error
                client_info["connected"] = False
                self._refresh_availability()


class PrometheusPublisher(DataPublisher):
    """
    Prometheus Metrics Publisher - Operational monitoring
    
    Exposes operational metrics for:
    - Tag update counts
    - Publisher health status
    - Message throughput
    - Error rates
    - System uptime
    
    Because if you're not monitoring it, it's not in production.
    And because "trust but verify" applies to industrial systems too.
    """
    
    def __init__(self, config: Dict[str, Any], logger: Optional[logging.Logger] = None):
        """
        Initialize the Prometheus publisher.
        
        Config structure:
        {
            "enabled": true,
            "port": 9090,
            "include_publisher_metrics": true,
            "include_tag_metrics": true
        }
        """
        super().__init__(config, logger)
        
        if not PROMETHEUS_AVAILABLE:
            self.logger.warning("Prometheus client library not available. Install with: pip install prometheus-client")
            self.enabled = False
            return
        
        self.port = config.get("port", 9090)
        self.include_publisher_metrics = config.get("include_publisher_metrics", True)
        self.include_tag_metrics = config.get("include_tag_metrics", True)
        
        # Create metrics
        self._create_metrics()
        
        # Track start time for uptime
        self.start_time = time.time()
        
    def _create_metrics(self):
        """Create Prometheus metrics."""
        # System metrics
        self.system_info = Info('emberburn_system', 'EmberBurn system information')
        self.system_uptime = Gauge('emberburn_uptime_seconds', 'System uptime in seconds')
        
        # Tag metrics
        self.tags_total = Gauge('emberburn_tags_total', 'Total number of tags')
        self.tag_updates_total = Counter('emberburn_tag_updates_total', 'Total tag updates', ['tag_name'])
        self.tag_update_errors = Counter('emberburn_tag_update_errors_total', 'Tag update errors', ['tag_name'])
        self.tag_value = Gauge('emberburn_tag_value', 'Current tag value (numeric only)', ['tag_name'])
        
        # Publisher metrics
        self.publishers_total = Gauge('emberburn_publishers_total', 'Total number of publishers')
        self.publishers_enabled = Gauge('emberburn_publishers_enabled', 'Number of enabled publishers')
        self.publisher_health = Gauge('emberburn_publisher_health', 'Publisher health status (1=healthy, 0=unhealthy)', ['publisher_name'])
        self.publisher_messages_sent = Counter('emberburn_publisher_messages_total', 'Messages sent by publisher', ['publisher_name'])
        self.publisher_errors = Counter('emberburn_publisher_errors_total', 'Publisher errors', ['publisher_name'])
        
        # Performance metrics
        self.publish_duration = Histogram('emberburn_publish_duration_seconds', 'Time spent publishing', ['publisher_name'])
        
        # Alarm metrics
        self.alarms_active = Gauge('emberburn_alarms_active', 'Number of active alarms')
        self.alarms_critical = Gauge('emberburn_alarms_critical', 'Number of critical alarms')
        self.alarms_warning = Gauge('emberburn_alarms_warning', 'Number of warning alarms')
        self.alarms_triggered = Counter('emberburn_alarms_triggered_total', 'Total alarms triggered', ['alarm_name', 'priority'])
        
        # Set system info
        self.system_info.info({
            'version': '1.0',
            'platform': 'emberburn',
            'protocols': '13'  # 12 protocols + Prometheus
        })
        
    def start(self):
        """Start the Prometheus publisher."""
        if not self.enabled:
            self.logger.info("Prometheus publisher is disabled")
            return
        
        try:
            # Metrics are exposed via the /metrics endpoint in REST API
            # No separate server needed
            self.logger.info(f"Prometheus metrics available at /metrics endpoint")
            
        except Exception as e:
            self.logger.error(f"Failed to start Prometheus publisher: {e}")
            self.enabled = False
    
    def stop(self):
        """Stop the Prometheus publisher."""
        self.logger.info("Prometheus publisher stopped")
    
    def publish(self, tag_name: str, value: Any, timestamp: Optional[float] = None):
        """
        Update tag metrics.
        
        Args:
            tag_name: Name of the tag
            value: Tag value
            timestamp: Optional timestamp
        """
        if not self.enabled:
            return
        
        try:
            # Increment tag update counter
            self.tag_updates_total.labels(tag_name=tag_name).inc()
            
            # Update tag value gauge (if numeric)
            if isinstance(value, (int, float)):
                self.tag_value.labels(tag_name=tag_name).set(value)
        
        except Exception as e:
            self.logger.error(f"Error updating tag metrics: {e}")
            self.tag_update_errors.labels(tag_name=tag_name).inc()
    
    def update_system_metrics(self, tags_count: int):
        """Update system-level metrics."""
        if not self.enabled:
            return
        
        try:
            self.tags_total.set(tags_count)
            self.system_uptime.set(time.time() - self.start_time)
        except Exception as e:
            self.logger.error(f"Error updating system metrics: {e}")
    
    def update_publisher_metrics(self, publishers: list):
        """Update publisher health metrics."""
        if not self.enabled:
            return
        
        try:
            self.publishers_total.set(len(publishers))
            enabled_count = sum(1 for p in publishers if p.get('enabled', False))
            self.publishers_enabled.set(enabled_count)
            
            # Update individual publisher health
            for pub in publishers:
                name = pub.get('name', 'unknown')
                health = 1 if pub.get('enabled', False) else 0
                self.publisher_health.labels(publisher_name=name).set(health)
        
        except Exception as e:
            self.logger.error(f"Error updating publisher metrics: {e}")
    
    def update_alarm_metrics(self, alarms: list):
        """Update alarm metrics."""
        if not self.enabled:
            return
        
        try:
            self.alarms_active.set(len(alarms))
            
            critical_count = sum(1 for a in alarms if a.get('priority') == 'CRITICAL')
            warning_count = sum(1 for a in alarms if a.get('priority') == 'WARNING')
            
            self.alarms_critical.set(critical_count)
            self.alarms_warning.set(warning_count)
        
        except Exception as e:
            self.logger.error(f"Error updating alarm metrics: {e}")
    
    def record_publisher_message(self, publisher_name: str):
        """Record a message sent by a publisher."""
        if not self.enabled:
            return

        try:
            self.publisher_messages_sent.labels(publisher_name=publisher_name).inc()
        except Exception as e:
            self.logger.error(f"Error recording publisher message: {e}")

    def record_publish_duration(self, publisher_name: str, seconds: float):
        """Record how long one publisher took to publish a single tag."""
        if not self.enabled:
            return

        try:
            self.publish_duration.labels(publisher_name=publisher_name).observe(seconds)
        except Exception as e:
            self.logger.error(f"Error recording publish duration: {e}")
    
    def record_publisher_error(self, publisher_name: str):
        """Record a publisher error."""
        if not self.enabled:
            return
        
        try:
            self.publisher_errors.labels(publisher_name=publisher_name).inc()
        except Exception as e:
            self.logger.error(f"Error recording publisher error: {e}")
    
    def record_alarm_triggered(self, alarm_name: str, priority: str):
        """Record an alarm being triggered."""
        if not self.enabled:
            return
        
        try:
            self.alarms_triggered.labels(alarm_name=alarm_name, priority=priority).inc()
        except Exception as e:
            self.logger.error(f"Error recording alarm trigger: {e}")


class SQLitePersistencePublisher(DataPublisher):
    """
    SQLite Persistence Publisher - Local data storage with historical tag values and audit logging.
    
    Features:
    - Historical tag value storage with timestamps
    - Audit logging for system events
    - Configurable retention policies
    - Automatic database cleanup
    - Thread-safe operations
    - Query API for historical data
    """
    
    def __init__(self, config: Dict[str, Any], logger: Optional[logging.Logger] = None):
        """Initialize SQLite persistence publisher."""
        super().__init__(config, logger)
        self.db_path = self.config.get("db_path", "emberburn_data.db")
        self.retention_days = self.config.get("retention_days", 30)
        self.batch_size = self.config.get("batch_size", 100)
        self.enable_tag_history = self.config.get("enable_tag_history", True)
        self.enable_audit_log = self.config.get("enable_audit_log", True)
        self.auto_vacuum = self.config.get("auto_vacuum", True)
        
        self.connection = None
        self.db_lock = threading.Lock()
        self.write_buffer = []
        self.audit_buffer = []
        
    def start(self):
        """Start the SQLite publisher and initialize database."""
        try:
            self._init_database()
            self.enabled = True
            self.logger.info(f"SQLite persistence started (database: {self.db_path})")
            self._log_audit_event("system", "SQLitePersistence", "Publisher started", "info")
        except Exception as e:
            self.logger.error(f"Failed to start SQLite persistence: {e}")
            self.enabled = False
    
    def stop(self):
        """Stop the SQLite publisher and flush buffers."""
        try:
            self._flush_buffers()
            self._log_audit_event("system", "SQLitePersistence", "Publisher stopped", "info")
            
            if self.connection:
                self.connection.close()
                self.connection = None
            
            self.enabled = False
            self.logger.info("SQLite persistence stopped")
        except Exception as e:
            self.logger.error(f"Error stopping SQLite persistence: {e}")
    
    def publish(self, tag_name: str, value: Any, timestamp: Optional[float] = None):
        """
        Publish tag value to SQLite database.

        FIXED: this used to be publish(self, tag_name, value, data_type) —
        a different signature from every other publisher, which
        PublisherManager.publish_to_all calls uniformly as
        publish(tag_name, value, timestamp) for all of them. The mismatch was
        silent: the timestamp FLOAT landed in the data_type STRING column,
        so every live-ticked row (backfilled rows are unaffected — they go
        through seed_history, which was never on this path) recorded its
        data_type as something like "1789106565.284", not "float"/"int"/etc.
        Found by actually reading history back and noticing the data_type
        column was garbage, not by inspection alone.

        Args:
            tag_name: Name of the tag
            value: Tag value
            timestamp: Unix timestamp (seconds); defaults to now if not given,
                       matching every other publisher's contract
        """
        if not self.enabled or not self.enable_tag_history:
            return

        try:
            # The real declared type, not type(value).__name__ — an int-typed
            # tag whose current value happens to be a Python float (e.g. an
            # unset default) would otherwise record the wrong thing.
            meta = (self.tag_metadata or {}).get(tag_name, {})
            data_type = meta.get("type", type(value).__name__)

            value_str = str(value)
            ts = datetime.fromtimestamp(timestamp).isoformat() if timestamp is not None else datetime.now().isoformat()

            # Add to write buffer
            self.write_buffer.append((tag_name, value_str, data_type, ts))
            
            # Flush if batch size reached
            if len(self.write_buffer) >= self.batch_size:
                self._flush_tag_history()
            
        except Exception as e:
            self.logger.error(f"Error publishing to SQLite: {e}")
    
    def _init_database(self):
        """Initialize SQLite database and create tables."""
        with self.db_lock:
            self.connection = sqlite3.connect(self.db_path, check_same_thread=False)
            cursor = self.connection.cursor()
            
            # Tag history table
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS tag_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tag_name TEXT NOT NULL,
                    value TEXT NOT NULL,
                    data_type TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            ''')
            
            # Create indexes for performance
            cursor.execute('''
                CREATE INDEX IF NOT EXISTS idx_tag_history_tag_name 
                ON tag_history(tag_name)
            ''')
            
            cursor.execute('''
                CREATE INDEX IF NOT EXISTS idx_tag_history_timestamp 
                ON tag_history(timestamp DESC)
            ''')
            
            cursor.execute('''
                CREATE INDEX IF NOT EXISTS idx_tag_history_created_at 
                ON tag_history(created_at DESC)
            ''')
            
            # Audit log table
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL,
                    event_source TEXT NOT NULL,
                    event_details TEXT,
                    severity TEXT DEFAULT 'info',
                    user TEXT,
                    timestamp TEXT NOT NULL,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            ''')
            
            cursor.execute('''
                CREATE INDEX IF NOT EXISTS idx_audit_log_event_type 
                ON audit_log(event_type)
            ''')
            
            cursor.execute('''
                CREATE INDEX IF NOT EXISTS idx_audit_log_timestamp 
                ON audit_log(timestamp DESC)
            ''')
            
            cursor.execute('''
                CREATE INDEX IF NOT EXISTS idx_audit_log_severity 
                ON audit_log(severity)
            ''')
            
            # System events table
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS system_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL,
                    message TEXT NOT NULL,
                    severity TEXT DEFAULT 'info',
                    details TEXT,
                    timestamp TEXT NOT NULL,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            ''')
            
            cursor.execute('''
                CREATE INDEX IF NOT EXISTS idx_system_events_timestamp 
                ON system_events(timestamp DESC)
            ''')
            
            cursor.execute('''
                CREATE INDEX IF NOT EXISTS idx_system_events_severity 
                ON system_events(severity)
            ''')
            
            # Publisher statistics table
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS publisher_stats (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    publisher_name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    messages_sent INTEGER DEFAULT 0,
                    errors INTEGER DEFAULT 0,
                    last_message TEXT,
                    timestamp TEXT NOT NULL,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            ''')
            
            cursor.execute('''
                CREATE INDEX IF NOT EXISTS idx_publisher_stats_publisher 
                ON publisher_stats(publisher_name, timestamp DESC)
            ''')
            
            self.connection.commit()
            
            # Auto-vacuum if enabled
            if self.auto_vacuum:
                cursor.execute("PRAGMA auto_vacuum = FULL")
                cursor.execute("VACUUM")
            
            self.logger.info(f"SQLite database initialized at {self.db_path}")
    
    def _flush_tag_history(self):
        """Flush tag history buffer to database."""
        if not self.write_buffer:
            return
        
        try:
            with self.db_lock:
                cursor = self.connection.cursor()
                cursor.executemany(
                    'INSERT INTO tag_history (tag_name, value, data_type, timestamp) VALUES (?, ?, ?, ?)',
                    self.write_buffer
                )
                self.connection.commit()
                self.logger.debug(f"Flushed {len(self.write_buffer)} tag history records")
                self.write_buffer.clear()
        except Exception as e:
            self.logger.error(f"Error flushing tag history: {e}")
    
    def seed_history(self, rows):
        """
        Bulk-insert historical tag_history rows with EXPLICIT timestamps.

        `publish()` above always stamps `datetime.now()` — correct for live
        ticks, useless for backfill, which by definition writes rows whose
        timestamp is not "now". This bypasses the write_buffer entirely
        (backfill runs once, at startup, as a single batch — batching it
        through the same buffer used for the live trickle would only delay
        it behind whatever batch_size/flush timing the live path uses) and
        commits directly.

        Args:
            rows: iterable of (tag_name, value, data_type, timestamp) tuples,
                  timestamp as an ISO-format string. Caller is responsible for
                  producing whatever timestamps it actually wants stored —
                  this does not stamp anything itself.
        """
        if not self.enabled or not self.enable_tag_history or not rows:
            return

        try:
            with self.db_lock:
                cursor = self.connection.cursor()
                cursor.executemany(
                    'INSERT INTO tag_history (tag_name, value, data_type, timestamp) VALUES (?, ?, ?, ?)',
                    [(tag_name, str(value), data_type, timestamp) for tag_name, value, data_type, timestamp in rows]
                )
                self.connection.commit()
                self.logger.info(f"Seeded {len(rows)} backfilled tag_history rows")
        except Exception as e:
            self.logger.error(f"Error seeding tag history: {e}")

    def _flush_audit_log(self):
        """Flush audit log buffer to database."""
        if not self.audit_buffer:
            return
        
        try:
            with self.db_lock:
                cursor = self.connection.cursor()
                cursor.executemany(
                    'INSERT INTO audit_log (event_type, event_source, event_details, severity, user, timestamp) VALUES (?, ?, ?, ?, ?, ?)',
                    self.audit_buffer
                )
                self.connection.commit()
                self.logger.debug(f"Flushed {len(self.audit_buffer)} audit log records")
                self.audit_buffer.clear()
        except Exception as e:
            self.logger.error(f"Error flushing audit log: {e}")
    
    def _flush_buffers(self):
        """Flush all buffers to database."""
        self._flush_tag_history()
        self._flush_audit_log()
    
    def _log_audit_event(self, event_type: str, event_source: str, event_details: str, 
                        severity: str = "info", user: str = None):
        """
        Log an audit event.
        
        Args:
            event_type: Type of event (system, tag, publisher, alarm, user)
            event_source: Source of the event
            event_details: Details of the event
            severity: Severity level (info, warning, error, critical)
            user: User who triggered the event (optional)
        """
        if not self.enabled or not self.enable_audit_log:
            return
        
        try:
            timestamp = datetime.now().isoformat()
            self.audit_buffer.append((event_type, event_source, event_details, severity, user, timestamp))
            
            # Flush if batch size reached
            if len(self.audit_buffer) >= self.batch_size:
                self._flush_audit_log()
        except Exception as e:
            self.logger.error(f"Error logging audit event: {e}")
    
    def log_system_event(self, event_type: str, message: str, severity: str = "info", details: str = None):
        """
        Log a system event.
        
        Args:
            event_type: Type of event (startup, shutdown, error, etc.)
            message: Event message
            severity: Severity level
            details: Additional details (optional)
        """
        if not self.enabled:
            return
        
        try:
            timestamp = datetime.now().isoformat()
            with self.db_lock:
                cursor = self.connection.cursor()
                cursor.execute(
                    'INSERT INTO system_events (event_type, message, severity, details, timestamp) VALUES (?, ?, ?, ?, ?)',
                    (event_type, message, severity, details, timestamp)
                )
                self.connection.commit()
        except Exception as e:
            self.logger.error(f"Error logging system event: {e}")
    
    def log_publisher_stats(self, publisher_name: str, status: str, messages_sent: int = 0, 
                           errors: int = 0, last_message: str = None):
        """
        Log publisher statistics.
        
        Args:
            publisher_name: Name of the publisher
            status: Current status
            messages_sent: Number of messages sent
            errors: Number of errors
            last_message: Last message sent
        """
        if not self.enabled:
            return
        
        try:
            timestamp = datetime.now().isoformat()
            with self.db_lock:
                cursor = self.connection.cursor()
                cursor.execute(
                    'INSERT INTO publisher_stats (publisher_name, status, messages_sent, errors, last_message, timestamp) VALUES (?, ?, ?, ?, ?, ?)',
                    (publisher_name, status, messages_sent, errors, last_message, timestamp)
                )
                self.connection.commit()
        except Exception as e:
            self.logger.error(f"Error logging publisher stats: {e}")
    
    def cleanup_old_data(self):
        """Clean up data older than retention period."""
        if not self.enabled:
            return
        
        try:
            cutoff_date = (datetime.now() - timedelta(days=self.retention_days)).isoformat()
            
            with self.db_lock:
                cursor = self.connection.cursor()
                
                # Clean up tag history
                cursor.execute('DELETE FROM tag_history WHERE timestamp < ?', (cutoff_date,))
                tag_deleted = cursor.rowcount
                
                # Clean up audit log
                cursor.execute('DELETE FROM audit_log WHERE timestamp < ?', (cutoff_date,))
                audit_deleted = cursor.rowcount
                
                # Clean up system events
                cursor.execute('DELETE FROM system_events WHERE timestamp < ?', (cutoff_date,))
                events_deleted = cursor.rowcount
                
                # Clean up publisher stats
                cursor.execute('DELETE FROM publisher_stats WHERE timestamp < ?', (cutoff_date,))
                stats_deleted = cursor.rowcount
                
                self.connection.commit()
                
                if self.auto_vacuum:
                    cursor.execute("VACUUM")
                
                self.logger.info(
                    f"Cleaned up old data: {tag_deleted} tag records, {audit_deleted} audit records, "
                    f"{events_deleted} system events, {stats_deleted} publisher stats"
                )
                
                self._log_audit_event("system", "SQLitePersistence", 
                                     f"Cleaned up {tag_deleted + audit_deleted + events_deleted + stats_deleted} old records",
                                     "info")
        except Exception as e:
            self.logger.error(f"Error cleaning up old data: {e}")
    
    def get_tag_history(self, tag_name: str, start_time: str = None, end_time: str = None, 
                       limit: int = 1000) -> List[Tuple]:
        """
        Get historical tag values.
        
        Args:
            tag_name: Name of the tag
            start_time: Start time (ISO format)
            end_time: End time (ISO format)
            limit: Maximum number of records to return
            
        Returns:
            List of tuples (tag_name, value, data_type, timestamp)
        """
        if not self.enabled:
            return []
        
        try:
            with self.db_lock:
                cursor = self.connection.cursor()
                
                query = 'SELECT tag_name, value, data_type, timestamp FROM tag_history WHERE tag_name = ?'
                params = [tag_name]
                
                if start_time:
                    query += ' AND timestamp >= ?'
                    params.append(start_time)
                
                if end_time:
                    query += ' AND timestamp <= ?'
                    params.append(end_time)
                
                query += ' ORDER BY timestamp DESC LIMIT ?'
                params.append(limit)
                
                cursor.execute(query, params)
                return cursor.fetchall()
        except Exception as e:
            self.logger.error(f"Error getting tag history: {e}")
            return []
    
    def get_audit_log(self, event_type: str = None, severity: str = None, 
                     start_time: str = None, end_time: str = None, limit: int = 1000) -> List[Tuple]:
        """
        Get audit log entries.
        
        Args:
            event_type: Filter by event type
            severity: Filter by severity
            start_time: Start time (ISO format)
            end_time: End time (ISO format)
            limit: Maximum number of records to return
            
        Returns:
            List of tuples (event_type, event_source, event_details, severity, user, timestamp)
        """
        if not self.enabled:
            return []
        
        try:
            with self.db_lock:
                cursor = self.connection.cursor()
                
                query = 'SELECT event_type, event_source, event_details, severity, user, timestamp FROM audit_log WHERE 1=1'
                params = []
                
                if event_type:
                    query += ' AND event_type = ?'
                    params.append(event_type)
                
                if severity:
                    query += ' AND severity = ?'
                    params.append(severity)
                
                if start_time:
                    query += ' AND timestamp >= ?'
                    params.append(start_time)
                
                if end_time:
                    query += ' AND timestamp <= ?'
                    params.append(end_time)
                
                query += ' ORDER BY timestamp DESC LIMIT ?'
                params.append(limit)
                
                cursor.execute(query, params)
                return cursor.fetchall()
        except Exception as e:
            self.logger.error(f"Error getting audit log: {e}")
            return []
    
    def get_database_stats(self) -> Dict[str, Any]:
        """
        Get database statistics.
        
        Returns:
            Dictionary with database statistics
        """
        if not self.enabled:
            return {}
        
        try:
            with self.db_lock:
                cursor = self.connection.cursor()
                
                stats = {}
                
                # Tag history count
                cursor.execute('SELECT COUNT(*) FROM tag_history')
                stats['tag_history_count'] = cursor.fetchone()[0]
                
                # Audit log count
                cursor.execute('SELECT COUNT(*) FROM audit_log')
                stats['audit_log_count'] = cursor.fetchone()[0]
                
                # System events count
                cursor.execute('SELECT COUNT(*) FROM system_events')
                stats['system_events_count'] = cursor.fetchone()[0]
                
                # Publisher stats count
                cursor.execute('SELECT COUNT(*) FROM publisher_stats')
                stats['publisher_stats_count'] = cursor.fetchone()[0]
                
                # Database file size
                cursor.execute("SELECT page_count * page_size as size FROM pragma_page_count(), pragma_page_size()")
                stats['database_size_bytes'] = cursor.fetchone()[0]
                stats['database_size_mb'] = round(stats['database_size_bytes'] / 1024 / 1024, 2)
                
                # Oldest record
                cursor.execute('SELECT MIN(timestamp) FROM tag_history')
                oldest = cursor.fetchone()[0]
                stats['oldest_record'] = oldest if oldest else None
                
                # Newest record
                cursor.execute('SELECT MAX(timestamp) FROM tag_history')
                newest = cursor.fetchone()[0]
                stats['newest_record'] = newest if newest else None
                
                return stats
        except Exception as e:
            self.logger.error(f"Error getting database stats: {e}")
            return {}


class ExpressionError(ValueError):
    """A computed-tag expression the evaluator refuses to run."""


_EXPR_BINOPS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod, ast.Pow: operator.pow,
    ast.BitAnd: operator.and_, ast.BitOr: operator.or_, ast.BitXor: operator.xor,
    ast.LShift: operator.lshift, ast.RShift: operator.rshift,
}
_EXPR_UNARYOPS = {
    ast.UAdd: operator.pos, ast.USub: operator.neg,
    ast.Not: operator.not_, ast.Invert: operator.invert,
}
_EXPR_CMPOPS = {
    ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt,
    ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge,
    ast.Is: operator.is_, ast.IsNot: operator.is_not,
    ast.In: lambda a, b: a in b, ast.NotIn: lambda a, b: a not in b,
}
_EXPR_MAX_LENGTH = 4096
_EXPR_MAX_SHIFT = 10000      # bits; keeps `1 << 10**9` from eating the process
_EXPR_MAX_EXPONENT = 10000   # integer powers only; float powers cannot blow up


def _expr_check_int_growth(op, left, right):
    """Refuse integer pow/shift whose result would be unreasonably large."""
    if isinstance(left, int) and isinstance(right, int):
        if op in (operator.pow, pow) and abs(right) > _EXPR_MAX_EXPONENT:
            raise ExpressionError(f"exponent {right} is too large")
        if op is operator.lshift and right > _EXPR_MAX_SHIFT:
            raise ExpressionError(f"shift {right} is too large")


def evaluate_safe_expression(expression: str, context: Dict[str, Any],
                             functions: Dict[str, Any]) -> Any:
    """
    Evaluate a computed-tag expression by walking its syntax tree.

    Replaces eval(expression, {'__builtins__': {}, ...}), which an empty
    builtins dict does not make safe: `().__class__.__mro__[1].__subclasses__()`
    reaches every loaded class through plain attribute access. Here nothing is
    ever compiled or handed to the interpreter. The tree is validated whole
    first, so a forbidden node in a branch that would not run is still refused,
    and then evaluated by hand.

    Allowed: numbers, strings, True/False/None, tuple and list literals, the
    arithmetic, bitwise, comparison and boolean operators, unary + - not ~,
    ternaries, names from `context` (or `functions`), and calls to a function
    named in `functions`. Everything else is refused: attribute access,
    subscripts, lambdas, comprehensions, f-strings, starred arguments, walrus,
    and any name that starts with an underscore.
    """
    if not isinstance(expression, str):
        raise ExpressionError(
            f"expression {expression!r} is not a string ({type(expression).__name__})")
    if len(expression) > _EXPR_MAX_LENGTH:
        raise ExpressionError(
            f"expression is {len(expression)} characters, the limit is {_EXPR_MAX_LENGTH}")
    try:
        tree = ast.parse(expression.strip(), mode="eval")
    except (SyntaxError, ValueError, RecursionError, MemoryError) as e:
        raise ExpressionError(f"expression '{expression}' does not parse: {e}")

    def refuse(node, why):
        raise ExpressionError(
            f"expression '{expression}' is not allowed: {why} "
            f"({type(node).__name__})")

    def check(node):
        if isinstance(node, ast.Expression):
            check(node.body)
        elif isinstance(node, ast.Constant):
            if not isinstance(node.value, (int, float, complex, str, bool, type(None))):
                refuse(node, "unsupported constant")
        elif isinstance(node, ast.Name):
            if node.id.startswith("_"):
                refuse(node, f"name '{node.id}' starts with an underscore")
        elif isinstance(node, ast.BinOp):
            if type(node.op) not in _EXPR_BINOPS:
                refuse(node, "operator")
            check(node.left)
            check(node.right)
        elif isinstance(node, ast.UnaryOp):
            if type(node.op) not in _EXPR_UNARYOPS:
                refuse(node, "operator")
            check(node.operand)
        elif isinstance(node, ast.BoolOp):
            for v in node.values:
                check(v)
        elif isinstance(node, ast.Compare):
            for op in node.ops:
                if type(op) not in _EXPR_CMPOPS:
                    refuse(node, "comparison")
            check(node.left)
            for c in node.comparators:
                check(c)
        elif isinstance(node, ast.IfExp):
            check(node.test)
            check(node.body)
            check(node.orelse)
        elif isinstance(node, (ast.Tuple, ast.List)):
            for e in node.elts:
                if isinstance(e, ast.Starred):
                    refuse(e, "starred value")
                check(e)
        elif isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name):
                refuse(node, "only a named function can be called")
            if node.func.id not in functions:
                refuse(node, f"function '{node.func.id}' is not available")
            for a in node.args:
                if isinstance(a, ast.Starred):
                    refuse(a, "starred argument")
                check(a)
            for kw in node.keywords:
                if kw.arg is None:
                    refuse(kw, "** argument")
                if kw.arg.startswith("_"):
                    refuse(kw, f"keyword '{kw.arg}' starts with an underscore")
                check(kw.value)
        else:
            refuse(node, "this kind of expression is not supported")

    check(tree)

    def run(node):
        if isinstance(node, ast.Expression):
            return run(node.body)
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            if node.id in context:
                return context[node.id]
            if node.id in functions:
                return functions[node.id]
            raise ExpressionError(
                f"expression '{expression}' uses name '{node.id}', which is not a "
                "dependency of this tag or an available function")
        if isinstance(node, ast.BinOp):
            op = _EXPR_BINOPS[type(node.op)]
            left, right = run(node.left), run(node.right)
            _expr_check_int_growth(op, left, right)
            return op(left, right)
        if isinstance(node, ast.UnaryOp):
            return _EXPR_UNARYOPS[type(node.op)](run(node.operand))
        if isinstance(node, ast.BoolOp):
            is_and = isinstance(node.op, ast.And)
            result = None
            for v in node.values:
                result = run(v)
                if is_and and not result:
                    return result
                if not is_and and result:
                    return result
            return result
        if isinstance(node, ast.Compare):
            left = run(node.left)
            for op, comparator in zip(node.ops, node.comparators):
                right = run(comparator)
                if not _EXPR_CMPOPS[type(op)](left, right):
                    return False
                left = right
            return True
        if isinstance(node, ast.IfExp):
            return run(node.body) if run(node.test) else run(node.orelse)
        if isinstance(node, ast.Tuple):
            return tuple(run(e) for e in node.elts)
        if isinstance(node, ast.List):
            return [run(e) for e in node.elts]
        if isinstance(node, ast.Call):
            func = functions[node.func.id]
            args = [run(a) for a in node.args]
            kwargs = {kw.arg: run(kw.value) for kw in node.keywords}
            if func is pow and len(args) >= 2:
                _expr_check_int_growth(pow, args[0], args[1])
            return func(*args, **kwargs)
        raise ExpressionError(f"expression '{expression}' is not allowed")

    return run(tree)


class DataTransformationPublisher(DataPublisher):
    """
    Data Transformation Publisher - Apply transformations, unit conversions, and computed tags.
    
    Features:
    - Unit conversions (temperature, pressure, flow, etc.)
    - Scaling and offset calculations
    - Expression-based computed tags
    - Tag aliasing
    - Safe expression evaluation
    """
    
    # Unit conversion definitions
    UNIT_CONVERSIONS = {
        # Temperature
        'celsius_to_fahrenheit': lambda c: c * 9/5 + 32,
        'fahrenheit_to_celsius': lambda f: (f - 32) * 5/9,
        'celsius_to_kelvin': lambda c: c + 273.15,
        'kelvin_to_celsius': lambda k: k - 273.15,
        'fahrenheit_to_kelvin': lambda f: (f - 32) * 5/9 + 273.15,
        'kelvin_to_fahrenheit': lambda k: (k - 273.15) * 9/5 + 32,
        
        # Pressure
        'kpa_to_psi': lambda kpa: kpa * 0.145038,
        'psi_to_kpa': lambda psi: psi / 0.145038,
        'bar_to_psi': lambda bar: bar * 14.5038,
        'psi_to_bar': lambda psi: psi / 14.5038,
        'kpa_to_bar': lambda kpa: kpa / 100,
        'bar_to_kpa': lambda bar: bar * 100,
        
        # Flow
        'lpm_to_gpm': lambda lpm: lpm * 0.264172,  # L/min to gal/min
        'gpm_to_lpm': lambda gpm: gpm / 0.264172,
        'lps_to_gps': lambda lps: lps * 0.264172,  # L/s to gal/s
        'gps_to_lps': lambda gps: gps / 0.264172,
        
        # Length
        'mm_to_inch': lambda mm: mm / 25.4,
        'inch_to_mm': lambda inch: inch * 25.4,
        'cm_to_inch': lambda cm: cm / 2.54,
        'inch_to_cm': lambda inch: inch * 2.54,
        'm_to_ft': lambda m: m * 3.28084,
        'ft_to_m': lambda ft: ft / 3.28084,
        
        # Mass
        'kg_to_lb': lambda kg: kg * 2.20462,
        'lb_to_kg': lambda lb: lb / 2.20462,
        'g_to_oz': lambda g: g * 0.035274,
        'oz_to_g': lambda oz: oz / 0.035274,
        
        # Volume
        'l_to_gal': lambda l: l * 0.264172,
        'gal_to_l': lambda gal: gal / 0.264172,
        'ml_to_floz': lambda ml: ml * 0.033814,
        'floz_to_ml': lambda floz: floz / 0.033814,
        
        # Speed
        'mps_to_fps': lambda mps: mps * 3.28084,  # m/s to ft/s
        'fps_to_mps': lambda fps: fps / 3.28084,
        'kph_to_mph': lambda kph: kph * 0.621371,
        'mph_to_kph': lambda mph: mph / 0.621371,
    }
    
    def __init__(self, config: Dict[str, Any], logger: Optional[logging.Logger] = None):
        """Initialize data transformation publisher."""
        super().__init__(config, logger)
        
        self.transformations = self.config.get("transformations", [])
        self.computed_tags = self.config.get("computed_tags", [])
        self.enable_conversions = self.config.get("enable_conversions", True)
        self.enable_computed = self.config.get("enable_computed", True)
        
        self.source_tags = {}  # Store source tag values
        self.transformed_cache = {}  # Cache transformed values
        self.write_callback = None  # Callback to write transformed tags back

        # target_tag -> deque of (timestamp, value), for computed tags that
        # declare a `window_seconds`. Bounded by time rather than by count, so
        # the window means the same thing whatever the scan rate is.
        self.computed_history = {}

        # Safe math functions for expressions
        self.safe_functions = {
            'abs': abs,
            'round': round,
            'min': min,
            'max': max,
            'sum': sum,
            'pow': pow,
            'sqrt': math.sqrt,
            'sin': math.sin,
            'cos': math.cos,
            'tan': math.tan,
            'log': math.log,
            'log10': math.log10,
            'exp': math.exp,
            'floor': math.floor,
            'ceil': math.ceil,
        }
        
    def start(self):
        """Start the transformation publisher."""
        try:
            self.enabled = True
            self.logger.info(f"Data transformation started ({len(self.transformations)} transformations, "
                           f"{len(self.computed_tags)} computed tags)")
        except Exception as e:
            self.logger.error(f"Failed to start data transformation: {e}")
            self.enabled = False
    
    def stop(self):
        """Stop the transformation publisher."""
        self.enabled = False
        self.logger.info("Data transformation stopped")
    
    def publish(self, tag_name: str, value: Any, timestamp: Optional[float] = None):
        """
        Store source tag value and trigger transformations.
        
        Args:
            tag_name: Name of the source tag
            value: Tag value
            timestamp: Optional timestamp
        """
        if not self.enabled:
            return
        
        try:
            # Store source value. `or` would treat a legitimate 0.0 as absent
            # and substitute wall-clock time, which puts a sample outside any
            # rolling window that a computed tag then measures against.
            self.source_tags[tag_name] = {
                'value': value,
                'timestamp': timestamp if timestamp is not None else time.time()
            }
            
            # Apply transformations for this source tag
            if self.enable_conversions:
                self._apply_transformations(tag_name, value, timestamp)
            
            # Update computed tags that depend on this source
            if self.enable_computed:
                self._update_computed_tags(tag_name)
            
        except Exception as e:
            self.logger.error(f"Error in transformation publish: {e}")
    
    def _apply_transformations(self, tag_name: str, value: Any, timestamp: Optional[float] = None):
        """Apply configured transformations to a tag."""
        for transform in self.transformations:
            try:
                # Check if this transformation applies to this tag
                if transform.get('source_tag') != tag_name:
                    continue
                
                transform_type = transform.get('type')
                target_tag = transform.get('target_tag')
                
                if transform_type == 'unit_conversion':
                    # Apply unit conversion
                    conversion = transform.get('conversion')
                    if conversion in self.UNIT_CONVERSIONS:
                        converted_value = self.UNIT_CONVERSIONS[conversion](value)
                        self._write_transformed_tag(target_tag, converted_value, timestamp)
                    else:
                        self.logger.warning(f"Unknown conversion: {conversion}")
                
                elif transform_type == 'scale_offset':
                    # Apply scaling and offset: output = (input * scale) + offset
                    scale = transform.get('scale', 1.0)
                    offset = transform.get('offset', 0.0)
                    transformed_value = (value * scale) + offset
                    self._write_transformed_tag(target_tag, transformed_value, timestamp)
                
                elif transform_type == 'alias':
                    # Simple alias/copy
                    self._write_transformed_tag(target_tag, value, timestamp)
                
                elif transform_type == 'custom':
                    # Custom transformation function
                    expression = transform.get('expression')
                    if expression:
                        result = self._evaluate_expression(expression, {'value': value})
                        self._write_transformed_tag(target_tag, result, timestamp)
                
            except Exception as e:
                self.logger.error(f"Error applying transformation {transform.get('target_tag')}: {e}")
    
    def _update_computed_tags(self, changed_tag: str):
        """Update computed tags that depend on the changed source tag."""
        for computed in self.computed_tags:
            try:
                # `dependencies` is either a list of tag names, or a mapping of
                # {expression_variable: tag_name}. The mapping form exists for
                # tags whose names are not valid Python identifiers: a UNS path
                # like "Power/Meter_01/CurrentA" is three divisions to the evaluator,
                # not a variable, so it cannot be referenced without an alias.
                dependencies = computed.get('dependencies', [])
                if isinstance(dependencies, dict):
                    aliases = dict(dependencies)
                else:
                    aliases = {dep: dep for dep in dependencies}
                source_names = list(aliases.values())

                # Check if this computed tag depends on the changed tag
                if changed_tag not in source_names:
                    continue

                # Check if all dependencies are available
                if not all(name in self.source_tags for name in source_names):
                    continue

                # Build context with all source values
                context = {
                    alias: self.source_tags[name]['value']
                    for alias, name in aliases.items()
                }

                # Evaluate expression
                expression = computed.get('expression')
                target_tag = computed.get('target_tag')

                if expression and target_tag:
                    result = self._evaluate_expression(expression, context)
                    timestamp = max(self.source_tags[name]['timestamp'] for name in source_names)

                    # Optional rolling average over a time window — which is
                    # what a "rolling 15-minute demand" point actually is.
                    # Without it the tag is instantaneous power under a
                    # misleading name.
                    window_seconds = float(computed.get('window_seconds', 0) or 0)
                    if window_seconds > 0:
                        history = self.computed_history.setdefault(target_tag, deque())
                        history.append((timestamp, result))
                        cutoff = timestamp - window_seconds
                        while history and history[0][0] < cutoff:
                            history.popleft()
                        # Rounded because a mean of rounded samples is not
                        # itself rounded — the expression's own round() is
                        # applied per sample, and the average of those lands on
                        # 42.872142857142855, which is what the gateway would
                        # then publish and every consumer would display.
                        result = round(sum(v for _, v in history) / len(history), 4)

                    self._write_transformed_tag(target_tag, result, timestamp)

            except Exception as e:
                self.logger.error(f"Error updating computed tag {computed.get('target_tag')}: {e}")
    
    def _evaluate_expression(self, expression: str, context: Dict[str, Any]) -> Any:
        """
        Evaluate a mathematical expression with the AST whitelist evaluator.

        Never eval(): see evaluate_safe_expression.

        Args:
            expression: Expression to evaluate
            context: Variables available in the expression
            
        Returns:
            Evaluated result
        """
        try:
            return evaluate_safe_expression(expression, context, self.safe_functions)
        except Exception as e:
            self.logger.error(f"Error evaluating expression '{expression}': {e}")
            raise

    def _write_transformed_tag(self, tag_name: str, value: Any, timestamp: Optional[float] = None):
        """Write a transformed tag value."""
        # Cache the value
        self.transformed_cache[tag_name] = {
            'value': value,
            'timestamp': timestamp or time.time()
        }
        
        # Call write callback if set (to write back to OPC UA server)
        if self.write_callback:
            try:
                self.write_callback(tag_name, value)
            except Exception as e:
                self.logger.error(f"Error writing transformed tag {tag_name}: {e}")
    
    def set_write_callback(self, callback: Callable):
        """Set callback function for writing transformed tags."""
        self.write_callback = callback

    def set_computed_tags(self, computed_tags):
        """
        Replace the computed-tag set at runtime.

        A computed tag is a tag: it has a name, a type and a value on the wire.
        So it is authored the same way as every other tag, through the tag API,
        instead of being frozen into chart values that need a release to change
        one expression. The server collects every tag declaring the `computed`
        model and hands the set here.
        """
        self.computed_tags = list(computed_tags or [])
        # Drop rolling-window history for targets that no longer exist, so a
        # deleted tag cannot leave samples behind to seed a later one of the
        # same name.
        live = {c.get("target_tag") for c in self.computed_tags}
        for target in list(self.computed_history):
            if target not in live:
                del self.computed_history[target]
        self.logger.info(f"Computed tags updated: {len(self.computed_tags)} definition(s)")

    def get_transformed_tags(self) -> Dict[str, Any]:
        """Get all transformed tag values."""
        return self.transformed_cache
    
    def add_transformation(self, transformation: Dict[str, Any]):
        """Add a transformation at runtime."""
        self.transformations.append(transformation)
        self.logger.info(f"Added transformation: {transformation.get('target_tag')}")
    
    def add_computed_tag(self, computed_tag: Dict[str, Any]):
        """Add a computed tag at runtime."""
        self.computed_tags.append(computed_tag)
        self.logger.info(f"Added computed tag: {computed_tag.get('target_tag')}")
    
    def get_available_conversions(self) -> List[str]:
        """Get list of available unit conversions."""
        return sorted(list(self.UNIT_CONVERSIONS.keys()))


class PublisherManager:
    """Manages multiple data publishers."""

    # Display names keyed by class name with the 'Publisher' suffix stripped.
    # These strings are the contract with the web UI: publishers.js keys its
    # PROTOCOL_ICONS map off them and the toggle endpoint matches on them, so a
    # key that does not match a real class silently breaks both. ('REST API'
    # used to be listed here, but RESTAPIPublisher stems to 'RESTAPI' — the
    # entry never matched, leaving the REST row unnamed and un-toggleable.)
    PUBLISHER_DISPLAY_NAMES = {
        'MQTT': 'MQTT',
        'RESTAPI': 'REST API',
        'SparkplugB': 'Sparkplug B',
        'Kafka': 'Kafka',
        'AMQP': 'AMQP',
        'WebSocket': 'WebSocket',
        'ModbusTCP': 'MODBUS TCP',
        'GraphQL': 'GraphQL',
        'InfluxDB': 'InfluxDB',
        'Alarms': 'Alarms',
        'OPCUAClient': 'OPC UA Client',
        'Prometheus': 'Prometheus',
        'SQLitePersistence': 'SQLite Persistence',
        'DataTransformation': 'Data Transformation',
    }

    # Shown on the publisher cards in the web UI. Keyed by display name.
    PUBLISHER_DESCRIPTIONS = {
        'MQTT': 'Publishes tag values to an MQTT broker',
        'REST API': 'HTTP REST API and web UI for tags and publishers',
        'Sparkplug B': 'Sparkplug B payloads for Ignition and SCADA systems',
        'Kafka': 'Streams tag values to Apache Kafka topics',
        'AMQP': 'Publishes to an AMQP broker such as RabbitMQ',
        'WebSocket': 'Pushes live tag updates over WebSocket',
        'MODBUS TCP': 'Exposes tag values as Modbus TCP registers',
        'GraphQL': 'GraphQL query endpoint for tag data',
        'InfluxDB': 'Writes tag history to InfluxDB',
        'Alarms': 'Evaluates alarm rules and dispatches notifications',
        'OPC UA Client': 'Forwards tags to an upstream OPC UA server',
        'Prometheus': 'Exposes tag and publisher metrics for scraping',
        'SQLite Persistence': 'Persists tag history to a local SQLite database',
        'Data Transformation': 'Derives computed tags from source tag values',
    }

    PUBLISHER_DISPLAY_NAMES.update(protocols.DISPLAY_NAMES)
    PUBLISHER_DESCRIPTIONS.update(protocols.DESCRIPTIONS)

    @classmethod
    def _friendly_name(cls, publisher) -> str:
        """Map a publisher instance to its display name."""
        class_name = publisher.__class__.__name__.replace('Publisher', '')
        return cls.PUBLISHER_DISPLAY_NAMES.get(class_name, class_name)

    def __init__(self, config: Dict[str, Any], logger: Optional[logging.Logger] = None):
        """
        Initialize the publisher manager.
        
        Args:
            config: Configuration dictionary with publisher settings
            logger: Logger instance
        """
        self.config = config
        self.logger = logger or logging.getLogger("PublisherManager")
        self.publishers = []
        # Distinct tag names seen by publish_to_all, used for the
        # emberburn_tags_total gauge.
        self._published_tags = set()
        # Publisher errors are per-tag, per-scan, so an endpoint that stays
        # broken repeats the same line thousands of times a minute. Collapse
        # them to one line per state change; Prometheus still counts every one.
        self._error_throttle = ErrorThrottle(self.logger)

    def initialize_publishers(self):
        """Initialize all configured publishers."""
        publishers_config = self.config.get("publishers", {})
        
        # MQTT Publisher
        mqtt_config = publishers_config.get("mqtt", {})
        if mqtt_config.get("enabled", False):
            mqtt_pub = MQTTPublisher(mqtt_config, self.logger)
            self.publishers.append(mqtt_pub)
            self.logger.info("MQTT publisher initialized")
        
        # Sparkplug B Publisher (for Ignition)
        sparkplug_config = publishers_config.get("sparkplug_b", {})
        if sparkplug_config.get("enabled", False):
            sparkplug_pub = SparkplugBPublisher(sparkplug_config, self.logger)
            self.publishers.append(sparkplug_pub)
            self.logger.info("Sparkplug B publisher initialized")
        
        # Kafka Publisher
        kafka_config = publishers_config.get("kafka", {})
        if kafka_config.get("enabled", False):
            kafka_pub = KafkaPublisher(kafka_config, self.logger)
            self.publishers.append(kafka_pub)
            self.logger.info("Kafka publisher initialized")
        
        # AMQP Publisher (RabbitMQ)
        amqp_config = publishers_config.get("amqp", {})
        if amqp_config.get("enabled", False):
            amqp_pub = AMQPPublisher(amqp_config, self.logger)
            self.publishers.append(amqp_pub)
            self.logger.info("AMQP publisher initialized")
        
        # WebSocket Publisher
        websocket_config = publishers_config.get("websocket", {})
        if websocket_config.get("enabled", False):
            websocket_pub = WebSocketPublisher(websocket_config, self.logger)
            self.publishers.append(websocket_pub)
            self.logger.info("WebSocket publisher initialized")
        
        # MODBUS TCP Publisher
        modbus_config = publishers_config.get("modbus_tcp", {})
        if modbus_config.get("enabled", False):
            modbus_pub = ModbusTCPPublisher(modbus_config, self.logger)
            self.publishers.append(modbus_pub)
            self.logger.info("MODBUS TCP publisher initialized")
        
        # GraphQL API Publisher
        graphql_config = publishers_config.get("graphql", {})
        if graphql_config.get("enabled", False):
            graphql_pub = GraphQLPublisher(graphql_config, self.logger)
            self.publishers.append(graphql_pub)
            self.logger.info("GraphQL API publisher initialized")
        
        # InfluxDB Publisher
        influxdb_config = publishers_config.get("influxdb", {})
        if influxdb_config.get("enabled", False):
            influxdb_pub = InfluxDBPublisher(influxdb_config, self.logger)
            self.publishers.append(influxdb_pub)
            self.logger.info("InfluxDB publisher initialized")
        
        # Alarms Publisher
        alarms_config = publishers_config.get("alarms", {})
        if alarms_config.get("enabled", False):
            alarms_pub = AlarmsPublisher(alarms_config, self.logger)
            self.publishers.append(alarms_pub)
            self.logger.info("Alarms publisher initialized")
        
        # OPC UA Client Publisher
        opcua_client_config = publishers_config.get("opcua_client", {})
        if opcua_client_config.get("enabled", False):
            opcua_client_pub = OPCUAClientPublisher(opcua_client_config, self.logger)
            self.publishers.append(opcua_client_pub)
            self.logger.info("OPC UA Client publisher initialized")
        
        # REST API Publisher
        rest_config = publishers_config.get("rest_api", {})
        if rest_config.get("enabled", False):
            rest_pub = RESTAPIPublisher(rest_config, self.logger)
            self.publishers.append(rest_pub)
            self.logger.info("REST API publisher initialized")
        
        # Prometheus Publisher
        prometheus_config = publishers_config.get("prometheus", {})
        if prometheus_config.get("enabled", False):
            prometheus_pub = PrometheusPublisher(prometheus_config, self.logger)
            self.publishers.append(prometheus_pub)
            self.logger.info("Prometheus publisher initialized")
        
        # SQLite Persistence Publisher
        sqlite_config = publishers_config.get("sqlite_persistence", {})
        if sqlite_config.get("enabled", False):
            sqlite_pub = SQLitePersistencePublisher(sqlite_config, self.logger)
            self.publishers.append(sqlite_pub)
            self.logger.info("SQLite Persistence publisher initialized")
        
        # Data Transformation Publisher
        transformation_config = publishers_config.get("data_transformation", {})
        if transformation_config.get("enabled", False):
            transformation_pub = DataTransformationPublisher(transformation_config, self.logger)
            self.publishers.append(transformation_pub)
            self.logger.info("Data Transformation publisher initialized")

        # Simulated OT protocol endpoints (EtherNet/IP and the rest of the
        # protocols package). Imported only when enabled, so an install that
        # does not use one never loads its code.
        for key, (module_name, class_name) in protocols.REGISTRY.items():
            proto_config = publishers_config.get(key, {})
            if proto_config.get("enabled", False):
                proto_class = getattr(importlib.import_module(module_name), class_name)
                self.publishers.append(proto_class(proto_config, self.logger))
                self.logger.info(f"{protocols.DISPLAY_NAMES.get(class_name.replace('Publisher', ''), class_name)} publisher initialized")

        # Wire the REST API publisher's /history route to the SQLite
        # publisher's query method. Must happen after both are constructed —
        # REST is built before SQLite above, so neither __init__ can hold
        # this reference directly.
        rest_pub = next((p for p in self.publishers if isinstance(p, RESTAPIPublisher)), None)
        sqlite_pub = next((p for p in self.publishers if isinstance(p, SQLitePersistencePublisher)), None)
        if rest_pub is not None and sqlite_pub is not None:
            rest_pub.sqlite_publisher = sqlite_pub
            self.logger.info("REST API publisher wired to SQLite tag history for /history route")

        return self.publishers
    
    def start_all(self):
        """Start all publishers."""
        for publisher in self.publishers:
            try:
                publisher.start()
            except Exception as e:
                self.logger.error(f"Error starting publisher {publisher.__class__.__name__}: {e}")
        
        # Setup API callbacks for REST API publisher
        for publisher in self.publishers:
            if isinstance(publisher, RESTAPIPublisher):
                # Set publisher statuses callback. Must stay a callback, not a
                # materialised list — the UI polls this every 2s and needs to
                # see toggles take effect.
                publisher._statuses_callback = self.get_publisher_statuses

                # Expose the full gateway config for the UI's config export.
                publisher.runtime_config = self.config

                # Set toggle callback
                def toggle_callback(name):
                    return self.toggle_publisher(name)
                publisher._toggle_callback = toggle_callback
                
                # Set alarms callback
                def alarms_callback():
                    return self.get_active_alarms()
                publisher._alarms_callback = alarms_callback
                
                break
        
        # Update Prometheus with initial publisher states
        prometheus_pub = self._get_prometheus_publisher()
        if prometheus_pub:
            statuses = self.get_publisher_statuses()
            prometheus_pub.update_publisher_metrics(statuses)
    
    def stop_all(self):
        """Stop all publishers."""
        for publisher in self.publishers:
            try:
                publisher.stop()
            except Exception as e:
                self.logger.error(f"Error stopping publisher {publisher.__class__.__name__}: {e}")
    
    def publish_to_all(self, tag_name: str, value: Any, timestamp: Optional[float] = None):
        """
        Publish tag value to all enabled publishers.
        
        Args:
            tag_name: Name of the tag
            value: Tag value
            timestamp: Optional timestamp
        """
        self._published_tags.add(tag_name)

        for publisher in self.publishers:
            try:
                publish_started = time.monotonic()
                publisher.publish(tag_name, value, timestamp)
                publish_elapsed = time.monotonic() - publish_started

                # Returning without raising is not the same as delivering. A
                # publisher that is enabled but paused drops the value on the
                # floor and says nothing, so it has to be counted as an error
                # and its error run left open — otherwise a dead broker reads
                # as a perfectly healthy one on the dashboard, which is the
                # exact question emberburn_publisher_errors_total exists to
                # answer, and the first drop would log a "recovered" line.
                if publisher.enabled and publisher.unavailable_reason:
                    prometheus_pub = self._get_prometheus_publisher()
                    if prometheus_pub and not isinstance(publisher, PrometheusPublisher):
                        publisher_name = publisher.__class__.__name__.replace('Publisher', '')
                        prometheus_pub.record_publisher_error(publisher_name)
                    continue

                # A publish that worked ends any error run this publisher was
                # in, and logs a single recovery line if it had been failing.
                self._error_throttle.clear(publisher.__class__.__name__)

                # Update Prometheus metrics for successful publish
                if isinstance(publisher, PrometheusPublisher):
                    continue  # Don't record metrics publisher itself

                prometheus_pub = self._get_prometheus_publisher()
                if prometheus_pub:
                    publisher_name = publisher.__class__.__name__.replace('Publisher', '')
                    prometheus_pub.record_publisher_message(publisher_name)
                    prometheus_pub.record_publish_duration(publisher_name, publish_elapsed)


            except Exception as e:
                self._error_throttle.record(
                    publisher.__class__.__name__,
                    f"Error publishing to {publisher.__class__.__name__}: {e}",
                )

                # Record error in Prometheus. Deliberately outside the throttle:
                # the logs get quieter during an outage, the metrics do not.
                prometheus_pub = self._get_prometheus_publisher()
                if prometheus_pub:
                    publisher_name = publisher.__class__.__name__.replace('Publisher', '')
                    prometheus_pub.record_publisher_error(publisher_name)
        
        # Update system metrics
        prometheus_pub = self._get_prometheus_publisher()
        if prometheus_pub:
            prometheus_pub.update_system_metrics(tags_count=len(self._published_tags))
    
    def _get_prometheus_publisher(self):
        """Get the Prometheus publisher instance."""
        for publisher in self.publishers:
            if isinstance(publisher, PrometheusPublisher):
                return publisher
        return None
    
    def get_publisher_statuses(self):
        """Get status of all publishers."""
        statuses = []
        for publisher in self.publishers:
            friendly_name = self._friendly_name(publisher)
            statuses.append({
                'name': friendly_name,
                'enabled': publisher.enabled,
                'class': publisher.__class__.__name__,
                'description': self.PUBLISHER_DESCRIPTIONS.get(friendly_name, '')
            })

        return statuses
    
    def toggle_publisher(self, publisher_name: str):
        """Toggle a publisher on/off."""
        for publisher in self.publishers:
            if self._friendly_name(publisher) == publisher_name:
                publisher.enabled = not publisher.enabled
                if publisher.enabled:
                    try:
                        publisher.start()
                        self.logger.info(f"Publisher {publisher_name} enabled and started")
                    except Exception as e:
                        self.logger.error(f"Error starting publisher {publisher_name}: {e}")
                        publisher.enabled = False
                        return False
                else:
                    try:
                        publisher.stop()
                        self.logger.info(f"Publisher {publisher_name} disabled")
                    except Exception as e:
                        self.logger.error(f"Error stopping publisher {publisher_name}: {e}")
                
                return True
        
        return False
    
    def get_active_alarms(self):
        """Get active alarms from the Alarms publisher."""
        for publisher in self.publishers:
            if isinstance(publisher, AlarmsPublisher):
                return publisher.get_active_alarms()
        return []