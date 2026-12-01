from server.commands.catalog import UnknownCommand
from server.commands.history import Status
from server.commands.sender import ConfirmationRequired, ValidationFailed, hazard_reason
from server.commands.validation import validate
from server.components import component_for
from server.cosmos_client import CosmosError, NotAuthenticated

SKIPPED = "skipped"


class StepsInvalid(Exception):
    def __init__(self, steps):
        super().__init__("Some steps can't be sent.")
        self.steps = steps


class HazardsToConfirm(Exception):
    def __init__(self, steps):
        super().__init__("Some steps are hazardous.")
        self.steps = steps


def check(procedure, catalog, enabled):
    return [_check_step(step, catalog, enabled) for step in procedure.steps]


def _check_step(step, catalog, enabled):
    component = component_for(step.target)
    if component not in enabled:
        return {"error": f"Component {component} isn't enabled in this simulation.", "hazard": None}
    try:
        definition = catalog.get_command(step.target, step.name)
    except UnknownCommand:
        return {"error": f"Unknown command {step.target} {step.name}.", "hazard": None}
    values, errors = validate(definition, step.values)
    if errors:
        return {"error": _join(errors), "hazard": None}
    return {"error": None, "hazard": hazard_reason(definition, values)}


def run(procedure, catalog, sender, enabled, confirm_hazardous=False):
    checked = check(procedure, catalog, enabled)
    if any(c["error"] for c in checked):
        raise StepsInvalid(checked)
    if any(c["hazard"] for c in checked) and not confirm_hazardous:
        raise HazardsToConfirm(checked)

    results, stopped = [], False
    for step in procedure.steps:
        if stopped:
            results.append({"status": SKIPPED, "recordId": None, "error": None})
            continue
        result = _send(step, sender, procedure.name, confirm_hazardous)
        results.append(result)
        stopped = result.pop("stop", False) or (step.required and result["status"] != Status.SENT)
    return {"steps": results, "completed": not stopped}


def _send(step, sender, procedure_name, confirm_hazardous):
    try:
        record = sender.send(step.target, step.name, step.values, confirm_hazardous, procedure=procedure_name)
    except NotAuthenticated:
        return {"status": Status.FAILED, "recordId": None, "error": "Log in to COSMOS first.", "stop": True}
    except ConfirmationRequired as err:
        return {"status": Status.REJECTED, "recordId": None, "error": f"Needs confirmation: {err.reason}"}
    except ValidationFailed as err:
        return {"status": Status.REJECTED, "recordId": None, "error": _join(err.errors)}
    except (UnknownCommand, CosmosError) as err:
        return {"status": Status.FAILED, "recordId": None, "error": str(err) or "COSMOS request failed."}
    return {"status": record.status, "recordId": record.id, "error": record.error}


def _join(errors):
    return "; ".join(f"{name}: {message}" for name, message in errors.items())
