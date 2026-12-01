import datetime

from server.components import component_for
from server.json_files import JsonFolder
from server.procedures.model import parse
from server.settings import ROOT_DIR

FOLDER = JsonFolder(ROOT_DIR / "procedures", "procedure")


def save(data, file=None):
    """Check and write a procedure. With `file`, replaces that saved procedure."""
    procedure = parse(data)
    if file is not None and not FOLDER.exists(file):
        raise ValueError(f"No procedure {file}.")
    file = file or FOLDER.new_file(procedure.name)

    now = datetime.datetime.now(datetime.timezone.utc)
    saved = {**procedure.to_dict(), "savedAt": now.isoformat(timespec="seconds")}
    FOLDER.write(file, saved)
    return {"file": file, "procedure": saved}


def load(file):
    """One saved procedure, checked again in case the file was edited by hand."""
    data = FOLDER.read(file)
    procedure = parse(data).to_dict()
    for step in procedure["steps"]:
        step["component"] = component_for(step["target"])
    return {**procedure, "savedAt": data.get("savedAt", "")}


def list_saved():
    """Summaries of all saved procedures, newest first (unreadable or malformed files are skipped)."""
    procedures = []
    for file, data in FOLDER.read_all():
        try:
            procedure = parse(data)
        except ValueError:
            continue
        procedures.append({
            "file": file,
            "name": procedure.name,
            "description": procedure.description,
            "savedAt": data.get("savedAt", ""),
            "steps": len(procedure.steps),
            # Component keys used by the steps, e.g. ["adcs", "rw"]
            "components": sorted({component_for(step.target) for step in procedure.steps}),
        })
    return sorted(procedures, key=lambda p: p["savedAt"], reverse=True)


def delete(file):
    FOLDER.delete(file)
