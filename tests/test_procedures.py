import json
import tempfile
import unittest
from pathlib import Path

from server.json_files import JsonFolder
from server.procedures import store
from server.procedures.model import MAX_STEPS, parse

TORQUE = {"target": "GENERIC_REACTION_WHEEL_DEBUG", "name": "GENERIC_RW_SET_TORQUE_CC",
          "values": {"WHEEL_NUMBER": "1", "TORQUE": 100}, "required": True}
MODE = {"target": "GENERIC_ADCS_DEBUG", "name": "GENERIC_ADCS_SET_MODE_CC", "values": {"GNC_MODE": "1"}}


def procedure(**changes):
    return {"name": "Wheel checkout", "description": "Spin up wheel 1", "steps": [TORQUE, MODE], **changes}


class ParseTest(unittest.TestCase):
    def test_valid_mixed_components(self):
        p = parse(procedure())
        self.assertEqual(p.name, "Wheel checkout")
        self.assertEqual([s.target for s in p.steps], ["GENERIC_REACTION_WHEEL_DEBUG", "GENERIC_ADCS_DEBUG"])
        self.assertEqual([s.required for s in p.steps], [True, False])

    def test_values_kept_as_typed_and_blanks_dropped(self):
        step = dict(TORQUE, values={"WHEEL_NUMBER": 2, "TORQUE": "  ", "X": None})
        self.assertEqual(parse(procedure(steps=[step])).steps[0].values, {"WHEEL_NUMBER": "2"})

    def test_round_trip(self):
        data = parse(procedure()).to_dict()
        self.assertEqual(parse(data).to_dict(), data)
        self.assertEqual(data["steps"][1], {"target": "GENERIC_ADCS_DEBUG", "name": "GENERIC_ADCS_SET_MODE_CC",
                                            "values": {"GNC_MODE": "1"}, "required": False})

    def assertInvalid(self, data, message):
        with self.assertRaises(ValueError) as ctx:
            parse(data)
        self.assertIn(message, str(ctx.exception))

    def test_invalid(self):
        self.assertInvalid([], "JSON object")
        self.assertInvalid(procedure(name="  "), "Enter a name")
        self.assertInvalid(procedure(name="x" * 61), "at most 60")
        self.assertInvalid(procedure(description="x" * 501), "at most 500")
        self.assertInvalid(procedure(steps=[]), "at least one")
        self.assertInvalid(procedure(steps=[MODE] * (MAX_STEPS + 1)), f"at most {MAX_STEPS}")
        self.assertInvalid(procedure(steps=["x"]), "Step 1 must be")
        self.assertInvalid(procedure(steps=[MODE, dict(MODE, target="CFS_DEBUG")]), "Step 2: unknown target CFS_DEBUG")
        self.assertInvalid(procedure(steps=[dict(MODE, target="../etc")]), "unknown target")
        self.assertInvalid(procedure(steps=[dict(MODE, name="")]), "invalid command name (none)")
        self.assertInvalid(procedure(steps=[dict(MODE, values={"A": [1]})]), "values must map")
        self.assertInvalid(procedure(steps=[dict(MODE, required="yes")]), "required must be")


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.original, store.FOLDER = store.FOLDER, JsonFolder(self.dir, "procedure")

    def tearDown(self):
        store.FOLDER = self.original
        self.tmp.cleanup()

    def test_save_load_list(self):
        saved = store.save(procedure())
        self.assertRegex(saved["file"], r"^Wheel-checkout_\d{4}-\d{2}-\d{2}\.json$")
        self.assertTrue(saved["procedure"]["savedAt"])

        loaded = store.load(saved["file"])
        self.assertEqual([s.pop("component") for s in loaded["steps"]], ["rw", "adcs"])
        self.assertEqual(loaded, saved["procedure"])

        [summary] = store.list_saved()
        self.assertEqual(summary["file"], saved["file"])
        self.assertEqual(summary["steps"], 2)
        self.assertEqual(summary["components"], ["adcs", "rw"])

    def test_same_name_gets_new_file(self):
        first, second = store.save(procedure()), store.save(procedure())
        self.assertNotEqual(first["file"], second["file"])
        self.assertEqual(len(store.list_saved()), 2)

    def test_overwrite(self):
        file = store.save(procedure())["file"]
        store.save(procedure(name="Renamed", steps=[MODE]), file)
        self.assertEqual(store.load(file)["name"], "Renamed")
        self.assertEqual(len(store.list_saved()), 1)

    def test_overwrite_missing_file(self):
        with self.assertRaisesRegex(ValueError, "No procedure"):
            store.save(procedure(), "Missing_2026-01-01.json")

    def test_invalid_not_written(self):
        with self.assertRaises(ValueError):
            store.save(procedure(steps=[]))
        self.assertEqual(list(self.dir.iterdir()), [])

    def test_delete(self):
        file = store.save(procedure())["file"]
        store.delete(file)
        self.assertEqual(store.list_saved(), [])
        with self.assertRaisesRegex(ValueError, "No procedure"):
            store.delete(file)

    def test_bad_file_names(self):
        for bad in ("../configs/x.json", "x.txt", ""):
            with self.assertRaisesRegex(ValueError, "Invalid procedure file name"):
                store.load(bad)

    def test_malformed_files_skipped_in_list(self):
        store.save(procedure())
        (self.dir / "broken.json").write_text("{", encoding="utf-8")
        (self.dir / "edited.json").write_text(json.dumps(procedure(steps=[])), encoding="utf-8")
        self.assertEqual(len(store.list_saved()), 1)
        with self.assertRaisesRegex(ValueError, "at least one"):
            store.load("edited.json")


if __name__ == "__main__":
    unittest.main()
