"""
Saved mission configurations: JSON files in configs/ at the repo root, committed with git
so everyone on the team can launch them. Each file holds the wizard values (see custom.validate).
"""

import datetime

from server.json_files import JsonFolder, clean_name
from server.mission_config import custom
from server.settings import ROOT_DIR

FOLDER = JsonFolder(ROOT_DIR / "configs", "configuration")
MAX_NAME_LENGTH = 60


def save(name, values):
    """Validate and write a configuration. Returns {file, config}, or raises ValueError."""
    name = clean_name(name, MAX_NAME_LENGTH, "Enter a mission name to save the configuration.", "Mission name")
    custom.validate(values)

    now = datetime.datetime.now(datetime.timezone.utc)
    file = FOLDER.new_file(name)
    config = {"missionName": name, "savedAt": now.isoformat(timespec="seconds"), "values": values}
    FOLDER.write(file, config)
    return {"file": file, "config": config}


def load(file):
    """One saved configuration. Raises ValueError if the name is invalid or the file is unreadable."""
    return FOLDER.read(file)


def list_saved():
    """Summaries of all saved configurations, newest first (unreadable files are skipped)."""
    configs = []
    for file, config in FOLDER.read_all():
        try:
            values = config["values"]
            configs.append({
                "file": file,
                "missionName": config.get("missionName", file.removesuffix(".json")),
                "savedAt": config.get("savedAt", ""),
                "components": sum(1 for on in (values.get("components") or {}).values() if on),
                "groundStations": len(values.get("groundStations") or []),
            })
        except (KeyError, TypeError, AttributeError):
            continue
    return sorted(configs, key=lambda c: c["savedAt"], reverse=True)
