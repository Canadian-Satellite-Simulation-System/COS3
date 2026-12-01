"""
Serves the COS3 UI and the API that starts/stops NOS3. Run it with `python3 main.py`.
"""
import json
import re
from datetime import datetime, timezone
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from server.commands.catalog import CommandCatalog, UnknownCommand
from server.commands.history import CommandHistory, UnknownRecord
from server.commands.sender import CommandSender, ConfirmationRequired, ValidationFailed
from server.commands.validation import validate
from server.components import CommandPath, UnknownComponent, component_for
from server.cosmos_client import CosmosError, CosmosJSONAPIClient, CosmosRejected, CosmosUnavailable, NotAuthenticated
from server.events import events
from server.mission_config import custom
from server.mission_config import custom, saved
from server.mission_config.current import load_enabled_components
from server.mission_config.default import ConfigError, load_default_config
from server.procedures import runner as procedure_runner
from server.procedures import store as procedures
from server.procedures.model import parse as parse_procedure
from server.settings import ALLOWED_HOSTS, HOST, PORT, ROOT_DIR
from server.simulation import LaunchError, launcher
from server.telemetry import reader as telemetry
from server import css_mode

UI_DIR = ROOT_DIR / "ui"
PAGES_DIR = UI_DIR / "pages"

MAX_BODY_BYTES = 64 * 1024

cosmos = CosmosJSONAPIClient()
events.use_client(cosmos)   # The events readers use the same COSMOS session
catalog = CommandCatalog(cosmos)
history = CommandHistory()
sender = CommandSender(cosmos, catalog, history)

# Routes with path parameters
COMPONENT_COMMANDS = re.compile(r"^/api/components/(?P<key>[a-z0-9_]+)/commands$")
COMMAND = re.compile(r"^/api/commands/(?P<target>[A-Z0-9_]+)/(?P<name>[A-Z0-9_]+)$")
COMMAND_VALIDATE = re.compile(r"^/api/commands/(?P<target>[A-Z0-9_]+)/(?P<name>[A-Z0-9_]+)/validate$")
RESEND = re.compile(r"^/api/history/(?P<id>\d+)/resend$")
TELEMETRY = re.compile(r"^/api/telemetry/(?P<key>[a-z0-9_]+)$")
SAVED_CONFIG = re.compile(r"^/api/configs/(?P<file>[A-Za-z0-9_.-]+\.json)$")
PROCEDURE = re.compile(r"^/api/procedures/(?P<file>[A-Za-z0-9_.-]+\.json)$")
PROCEDURE_DELETE = re.compile(r"^/api/procedures/(?P<file>[A-Za-z0-9_.-]+\.json)/delete$")


def enabled_component_keys():
    """Keys of the components enabled in the current simulation. Raises ConfigError."""
    return {c["key"] for c in load_enabled_components()["spacecraft"]["components"]}


class Handler(SimpleHTTPRequestHandler):
    """Serves pages from ui/pages/ at /, shared files from ui/assets/ at /assets/, and the /api/* endpoints."""

    # Explicit types, so .js and .css are served correctly on every OS
    extensions_map = {
        **SimpleHTTPRequestHandler.extensions_map,
        ".html": "text/html",
        ".css": "text/css",
        ".js": "text/javascript",
    }

    def do_GET(self):
        if not self._allowed():
            return
        path = urlsplit(self.path).path

        if not path.startswith("/api/"):
            return super().do_GET()
        if not self._api_allowed():
            return

        if path == "/api/status":
            self._send_json(200, launcher.status())
        elif path == "/api/css/mode":
            self._css_mode()
        elif path == "/api/history":
            self._send_json(200, {"commands": [r.to_dict() for r in history.list()]})
        elif path == "/api/session":
            self._send_json(200, {"loggedIn": cosmos.authenticated})
        elif path == "/api/config/default":
            try:
                self._send_json(200, load_default_config())
            except ConfigError as err:
                self._send_json(500, {"error": str(err)})
        elif path == "/api/configs":
            self._send_json(200, {"configs": saved.list_saved()})
        elif match := SAVED_CONFIG.match(path):
            try:
                self._send_json(200, saved.load(match["file"]))
            except ValueError as err:
                self._send_json(404, {"error": str(err)})
        elif path == "/api/procedures":
            self._send_json(200, {"procedures": procedures.list_saved()})
        elif match := PROCEDURE.match(path):
            try:
                self._send_json(200, procedures.load(match["file"]))
            except ValueError as err:
                self._send_json(404, {"error": str(err)})
        elif path == "/api/components":
            try:
                self._send_json(200, load_enabled_components())
            except ConfigError as err:
                self._send_json(500, {"error": str(err)})
        elif match := COMPONENT_COMMANDS.match(path):
            query = parse_qs(urlsplit(self.path).query)
            self._component_commands(match["key"], query.get("path", ["DEBUG"])[0])
        elif match := COMMAND.match(path):
            self._command(match["target"], match["name"])
        elif match := TELEMETRY.match(path):
            query = parse_qs(urlsplit(self.path).query)
            self._telemetry(match["key"], query.get("packet", ["data"])[0], query.get("path", ["DEBUG"])[0])
        elif path == "/api/events":
            query = parse_qs(urlsplit(self.path).query)
            self._events(query.get("since", ["0"])[0])
        elif path == "/api/events/evs-status":
            self._evs_status()
        else:
            self._send_json(404, {"error": "Not found"})

    def _events(self, since):
        """GET /api/events?since={id}: events newer than id `since` (flight, ground, limits).

        Always 200: if a source can't reach COSMOS, its error is in "sources" and the page shows it.
        Filtering by source, severity and text is done on the page.
        """
        try:
            since = max(0, int(since))
        except ValueError:
            return self._send_json(400, {"error": "since must be a number"})
        self._send_json(200, events.get_events(since=since))

    def _set_events_start(self):
        """POST /api/events/start {"start": "2026-11-28T19:00:00"}: read events again from
        this time (UTC). The events in memory are cleared and loaded again from COSMOS."""
        try:
            text = str(self._read_json().get("start", "")).strip().replace("Z", "")
            start = datetime.fromisoformat(text).replace(tzinfo=timezone.utc)
            events.set_start_time(int(start.timestamp()) * 1_000_000_000)
        except ValueError as err:
            return self._send_json(400, {"error": f"Invalid start time: {err}"})
        self._send_json(200, events.get_events())

    def _evs_status(self):
        """GET /api/events/evs-status: counters of the flight event service (CFE_EVS_TLMPKT)."""
        try:
            self._send_json(200, events.get_evs_status())
        except Exception as err:   # COSMOS down, not logged in, packet not loaded...
            self._send_json(502, {"error": f"COSMOS request failed: {err}"})

    def _css_mode(self, change=False):
        """Retrieve or change the CSS data provider mode."""

        if launcher.is_busy():
            return self._send_json(
                409, {"error": "Simulation is starting or stopping."}
            )

        if not self._component_enabled("css"):
            return

        try:
            if change:
                mode = self._read_json().get("mode")
                result = css_mode.set_mode(mode)
            else:
                result = css_mode.get_mode()

            self._send_json(200, result)

        except ValueError as err:
            self._send_json(400, {"error": str(err)})

        except (OSError, RuntimeError) as err:
            self._send_json(
                503,
                {"error": f"CSS switching provider unavailable: {err}"}
            )
    
    def _telemetry(self, key, packet, path):
        """GET /api/telemetry/{key}?packet=data|hk&path=DEBUG|RADIO: a packet's latest values, if the component is enabled."""
        try:
            path = CommandPath(path)
        except ValueError:
            return self._send_json(400, {"error": "path must be DEBUG or RADIO"})

        if not self._component_enabled(key):
            return

        try:
            self._send_json(200, telemetry.read_packet(cosmos, key, packet, path))
        except (UnknownComponent, telemetry.UnknownPacket):
            self._send_json(404, {"error": f"No {packet} telemetry for component {key}."})
        except CosmosError as err:
            self._send_cosmos_error(err)

    def _command(self, target, name):
        """GET /api/commands/{target}/{name}: one command and its parameters, if its component is enabled."""
        definition = self._find_command(target, name)
        if definition is not None:
            self._send_json(200, definition.to_dict())

    def _validate_command(self, target, name):
        """POST /api/commands/{target}/{name}/validate: check parameter values without sending.

        Always 200 when the command exists: {"errors": {}} means every value is valid.
        """
        try:
            values = self._read_json().get("values", {})
        except ValueError as err:
            return self._send_json(400, {"error": str(err)})
        if not isinstance(values, dict):
            return self._send_json(400, {"error": "values must be an object."})

        definition = self._find_command(target, name)
        if definition is None:
            return
        _, errors = validate(definition, values)
        self._send_json(200, {"errors": errors})

    def _send_command(self, target, name):
        """POST /api/commands/{target}/{name}: validate, confirm hazards, send, record."""
        try:
            body = self._read_json()
        except ValueError as err:
            return self._send_json(400, {"error": str(err)})
        values = body.get("values", {})
        if not isinstance(values, dict):
            return self._send_json(400, {"error": "values must be an object."})
        if self._find_command(target, name) is None:  # also checks the component is enabled
            return
        self._run_send(lambda confirm: sender.send(target, name, values, confirm), body)

    def _resend(self, record_id):
        """POST /api/history/{id}/resend: send a recorded command again, if its component is still enabled."""
        try:
            body = self._read_json()
            previous = history.get(record_id)
        except ValueError as err:
            return self._send_json(400, {"error": str(err)})
        except UnknownRecord:
            return self._send_json(404, {"error": f"No command #{record_id} in the history."})
        key = component_for(previous.target)
        if key is None:
            return self._send_json(404, {"error": f"Unknown target {previous.target}."})
        if not self._component_enabled(key):
            return
        self._run_send(lambda confirm: sender.resend(record_id, confirm), body)

    def _run_send(self, send, body):
        """Run a send or resend and map its outcome to a response."""
        try:
            record = send(body.get("confirmHazardous") is True)
        except ValidationFailed as err:
            return self._send_json(400, {"error": str(err), "errors": err.errors})
        except ConfirmationRequired as err:
            return self._send_json(409, {"confirm": err.reason})
        except UnknownCommand as err:
            return self._send_json(404, {"error": f"Unknown command {err}."})
        except CosmosError as err:
            return self._send_cosmos_error(err)
        self._send_json(200, {"record": record.to_dict()})

    def _save_procedure(self):
        """POST /api/procedures {procedure, file?}: save as a new file, or replace `file`."""
        try:
            body = self._read_json()
            result = procedures.save(body.get("procedure"), body.get("file"))
        except ValueError as err:
            return self._send_json(400, {"error": str(err)})
        self._send_json(200 if body.get("file") else 201, result)

    def _delete_procedure(self, file):
        """POST /api/procedures/{file}/delete"""
        try:
            procedures.delete(file)
        except ValueError as err:
            return self._send_json(404, {"error": str(err)})
        self._send_json(200, {"deleted": file})

    def _run_procedure(self):
        """POST /api/procedures/run {procedure, confirmHazardous}: send the steps in order.
        400 {error, steps} if a step can't be sent; 409 {confirm, steps} if hazards need confirming."""
        try:
            body = self._read_json()
            procedure = parse_procedure(body.get("procedure"))
            enabled = enabled_component_keys()
        except ValueError as err:
            return self._send_json(400, {"error": str(err)})
        except ConfigError as err:
            return self._send_json(500, {"error": str(err)})

        try:
            result = procedure_runner.run(procedure, catalog, sender, enabled, body.get("confirmHazardous") is True)
        except procedure_runner.StepsInvalid as err:
            return self._send_json(400, {"error": str(err), "steps": err.steps})
        except procedure_runner.HazardsToConfirm as err:
            return self._send_json(409, {"confirm": str(err), "steps": err.steps})
        except CosmosError as err:
            return self._send_cosmos_error(err)
        self._send_json(200, result)

    def _find_command(self, target, name):
        """The command's definition if its component is enabled; otherwise sends an error and returns None."""
        key = component_for(target)
        if key is None:
            self._send_json(404, {"error": f"Unknown target {target}."})
            return None
        if not self._component_enabled(key):
            return None
        try:
            return catalog.get_command(target, name)
        except UnknownCommand:
            self._send_json(404, {"error": f"Unknown command {target} {name}."})
        except CosmosError as err:
            self._send_cosmos_error(err)
        return None

    def _component_commands(self, key, path):
        """GET /api/components/{key}/commands: the component's commands, if it's enabled."""

        try:
            path = CommandPath(path)
        except ValueError:
            return self._send_json(400, {"error": "path must be DEBUG or RADIO"})

        if not self._component_enabled(key):
            return

        try:
            commands = catalog.list_commands(key, path)
        except UnknownComponent:
            return self._send_json(404, {"error": f"No COSMOS commands for component {key}."})
        except CosmosError as err:
            return self._send_cosmos_error(err)

        self._send_json(200, {"component": key, "path": path.value, "commands": [c.to_dict() for c in commands]})

    def _component_enabled(self, key):
        """Send 404 (or 500) and return False unless the component is enabled in the current simulation."""

        try:
            enabled = key in enabled_component_keys()
        except ConfigError as err:
            self._send_json(500, {"error": str(err)})
            return False

        if not enabled:
            self._send_json(404, {"error": f"Component {key} isn't enabled in this simulation."})

        return enabled

    def _send_cosmos_error(self, err):
        """Map a COSMOS client error to an HTTP status."""
        if isinstance(err, NotAuthenticated):
            status, message = 401, "Log in to COSMOS first."
        elif isinstance(err, CosmosUnavailable):
            status, message = 502, str(err)
        elif isinstance(err, CosmosRejected):
            status, message = 400, str(err)
        else:
            status, message = 502, str(err) or "COSMOS request failed."
        self._send_json(status, {"error": message})

    def translate_path(self, path):
        # /assets/... is read from ui/, everything else from ui/pages/
        self.directory = str(UI_DIR if urlsplit(path).path.startswith("/assets/") else PAGES_DIR)
        return super().translate_path(path)

    def do_HEAD(self):
        if self._allowed():
            super().do_HEAD()

    def do_POST(self):
        if not self._allowed() or not self._api_allowed():
            return
        path = urlsplit(self.path).path

        if path == "/api/login":
            return self._login()
        if path == "/api/events/start":
            return self._set_events_start()
        if path == "/api/css/mode":
            return self._css_mode(change=True)
        if match := COMMAND_VALIDATE.match(path):
            return self._validate_command(match["target"], match["name"])
        if match := COMMAND.match(path):
            return self._send_command(match["target"], match["name"])
        if match := RESEND.match(path):
            return self._resend(int(match["id"]))
        if path == "/api/procedures":
            return self._save_procedure()
        if match := PROCEDURE_DELETE.match(path):
            return self._delete_procedure(match["file"])
        if path == "/api/procedures/run":
            return self._run_procedure()

        if path in ("/api/configs", "/api/pause", "/api/resume", "/api/speed"):
            return self._sim_control(path)

        if path == "/api/launch":
            # Optional body {"values": {...}, "missionName": "..."} for a custom configuration; no body = default
            try:
                body = self._read_json()
                values = body.get("values")
                values = custom.validate(values) if values is not None else None
                name = str(body.get("missionName") or "").strip() or (
                    "Custom mission" if values is not None else load_default_config()["name"])
            except (ValueError, ConfigError) as err:
                return self._send_json(400, {"error": str(err)})
            operation = ("starting", lambda: launcher.launch(values, name))
        elif path == "/api/stop":
            operation = ("stopping", launcher.stop)
        else:
            return self._send_json(404, {"error": "Not found"})

        if launcher.begin(*operation):
            # A launch may rebuild the COSMOS plugin, so command definitions can change
            catalog.clear()
            self._send_json(202, {"state": launcher.state})
        else:
            self._send_json(409, {"error": "Busy"})

    def _sim_control(self, path):
        """POST /api/configs (save a configuration), /api/pause, /api/resume, /api/speed {speed}."""
        try:
            body = self._read_json()
            if path == "/api/configs":
                return self._send_json(201, saved.save(body.get("missionName"), body.get("values")))
            if path == "/api/pause":
                launcher.pause()
            elif path == "/api/resume":
                launcher.resume()
            else:
                launcher.set_speed(body.get("speed"))
        except ValueError as err:
            return self._send_json(400, {"error": str(err)})
        except LaunchError as err:
            return self._send_json(409, {"error": str(err)})
        self._send_json(200, launcher.status())

    def _login(self):
        """Check the password with COSMOS via CosmosJSONAPIClient.authenticate."""
        try:
            password = self._read_json().get("password", "")
        except ValueError as err:
            return self._send_json(400, {"error": str(err)})

        try:
            cosmos.authenticate(password)
        except NotAuthenticated:
            return self._send_json(401, {"error": "Wrong password."})
        except CosmosError as err:
            return self._send_cosmos_error(err)
        self._send_json(200, {"loggedIn": True})

    def _read_json(self):
        """The request's JSON body as a dict ({} if there is none). Raises ValueError if invalid."""
        length = int(self.headers.get("Content-Length") or 0)
        if length == 0:
            return {}
        if length > MAX_BODY_BYTES:
            raise ValueError("Request too large.")
        try:
            body = json.loads(self.rfile.read(length))
        except json.JSONDecodeError:
            raise ValueError("Invalid JSON.") from None
        if not isinstance(body, dict):
            raise ValueError("Invalid JSON.")
        return body

    def _allowed(self):
        # Reject DNS rebinding and cross-site requests: the API runs local commands
        if self.headers.get("Host") not in ALLOWED_HOSTS:
            self.send_error(403, "Forbidden")
            return False
        return True

    def _api_allowed(self):
        # A custom header forces a CORS preflight, which this server never approves
        if self.headers.get("X-COS3") != "1":
            self._send_json(403, {"error": "Forbidden"})
            return False
        return True

    def _send_json(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def list_directory(self, path):
        # Don't show folder listings (e.g. /assets/)
        self.send_error(404, "Not found")
        return None

    def log_message(self, format, *args):
        # The page polls /api/status every few seconds; keep the terminal quiet
        pass


def main():
    handler = partial(Handler, directory=str(PAGES_DIR))
    server = ThreadingHTTPServer((HOST, PORT), handler)
    print(f"COS3 UI running at http://localhost:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()