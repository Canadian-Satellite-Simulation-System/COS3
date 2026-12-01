import re
from dataclasses import dataclass

from server.commands.sender import entered_values
from server.components import component_for
from server.json_files import clean_name
from server.json_keys import to_json_dict

MAX_NAME_LENGTH = 60
MAX_DESCRIPTION_LENGTH = 500
MAX_STEPS = 100
COMMAND_NAME = re.compile(r"^[A-Z0-9_]+$")


@dataclass(frozen=True)
class Step:
    target: str
    name: str
    values: dict
    required: bool = False

    def to_dict(self):
        return to_json_dict(self)


@dataclass(frozen=True)
class Procedure:
    name: str
    description: str
    steps: tuple

    def to_dict(self):
        return {
             "name": self.name,
             "description": self.description,
             "steps": [step.to_dict() for step in self.steps]
         }


def parse(data):
    if not isinstance(data, dict):
        raise ValueError("A procedure must be a JSON object.")

    name = clean_name(data.get("name"), MAX_NAME_LENGTH, "Enter a name for the procedure.", "Procedure name")
    description = str(data.get("description") or "").strip()
    if len(description) > MAX_DESCRIPTION_LENGTH:
        raise ValueError(f"Description must be at most {MAX_DESCRIPTION_LENGTH} characters.")

    steps = data.get("steps")
    if not isinstance(steps, list) or not steps:
        raise ValueError("Add at least one command to the procedure.")
    if len(steps) > MAX_STEPS:
        raise ValueError(f"A procedure can have at most {MAX_STEPS} commands.")

    return Procedure(name, description, tuple(_step(i, s) for i, s in enumerate(steps, start=1)))


def _step(number, data):
    if not isinstance(data, dict):
        raise ValueError(f"Step {number} must be a JSON object.")

    target, name = str(data.get("target") or ""), str(data.get("name") or "")
    if not COMMAND_NAME.match(target) or component_for(target) is None:
        raise ValueError(f"Step {number}: unknown target {target or '(none)'}.")
    if not COMMAND_NAME.match(name):
        raise ValueError(f"Step {number}: invalid command name {name or '(none)'}.")

    values = data.get("values") or {}
    if not isinstance(values, dict) or any(isinstance(v, (dict, list)) for v in values.values()):
        raise ValueError(f"Step {number}: values must map parameter names to values.")

    required = data.get("required", False)
    if not isinstance(required, bool):
        raise ValueError(f"Step {number}: required must be true or false.")

    return Step(target, name, entered_values(values), required)
