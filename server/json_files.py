"""
A folder of JSON files committed with git so the whole team can use them
(saved mission configurations in configs/, procedures in procedures/).

    folder = JsonFolder(ROOT_DIR / "procedures", "procedure")
    file = folder.new_file("Wheel checkout")   # "Wheel-checkout_2026-11-30.json" (or -2, -3...)
    folder.write(file, data)
    folder.read(file)                          # ValueError if the name is invalid or unreadable
    folder.read_all()                          # [(file, data)], unreadable files skipped

File names are checked against FILE_PATTERN, so a request can't reach outside the folder.
"""

import datetime
import json
import re

FILE_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+\.json$")


def clean_name(name, max_length, missing, label="Name"):
    """The name without surrounding spaces. Raises ValueError(missing) if empty, or if too long."""
    name = str(name or "").strip()
    if not name:
        raise ValueError(missing)
    if len(name) > max_length:
        raise ValueError(f"{label} must be at most {max_length} characters.")
    return name


class JsonFolder:
    def __init__(self, directory, kind):
        self.directory = directory
        self.kind = kind          # Used in error messages, e.g. "configuration"

    def new_file(self, name):
        """An unused file name made from `name` and today's date (UTC)."""
        today = datetime.datetime.now(datetime.timezone.utc)
        slug = re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-") or self.kind
        base = f"{slug}_{today:%Y-%m-%d}"
        file = f"{base}.json"
        n = 2
        while (self.directory / file).exists():
            file = f"{base}-{n}.json"
            n += 1
        return file

    def write(self, file, data):
        self._check(file)
        self.directory.mkdir(exist_ok=True)
        (self.directory / file).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    def read(self, file):
        self._check(file)
        try:
            return json.loads((self.directory / file).read_text(encoding="utf-8"))
        except (OSError, ValueError) as err:
            raise ValueError(f"Couldn't read {file}.") from err

    def exists(self, file):
        self._check(file)
        return (self.directory / file).is_file()

    def delete(self, file):
        if not self.exists(file):
            raise ValueError(f"No {self.kind} {file}.")
        (self.directory / file).unlink()

    def read_all(self):
        """[(file, data)] for every readable file in the folder."""
        found = []
        for path in sorted(self.directory.glob("*.json")) if self.directory.is_dir() else []:
            try:
                found.append((path.name, self.read(path.name)))
            except ValueError:
                continue
        return found

    def _check(self, file):
        if not FILE_PATTERN.match(str(file)):
            raise ValueError(f"Invalid {self.kind} file name.")
