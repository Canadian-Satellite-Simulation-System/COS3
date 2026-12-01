import unittest

from server.commands.catalog import CommandCatalog
from server.commands.history import CommandHistory
from server.commands.sender import CommandSender
from server.cosmos_client import CosmosRejected, NotAuthenticated
from server.procedures.model import parse
from server.procedures.runner import HazardsToConfirm, StepsInvalid, check, run
from tests.fixtures import FakeClient

RW, ADCS, MGR = "GENERIC_REACTION_WHEEL_DEBUG", "GENERIC_ADCS_DEBUG", "MGR_DEBUG"
ENABLED = {"rw", "adcs", "mgr"}


class SendingClient(FakeClient):
    def __init__(self, reject=(), error=None):
        super().__init__()
        self.reject, self.error, self.sent = set(reject), error, []

    def send_command(self, target, name, params=None, hazardous_confirmed=False):
        if self.error:
            raise self.error
        if name in self.reject:
            raise CosmosRejected(f"{name} refused")
        self.sent.append((name, params, hazardous_confirmed))


def step(target, name, values=None, required=False):
    return {"target": target, "name": name, "values": values or {}, "required": required}


def procedure(*steps):
    return parse({"name": "Test", "steps": list(steps)})


class RunnerTest(unittest.TestCase):
    def setUp(self):
        self.use(SendingClient())

    def use(self, client):
        self.client = client
        self.catalog = CommandCatalog(client)
        self.history = CommandHistory()
        self.sender = CommandSender(client, self.catalog, self.history)

    def run_procedure(self, p, confirm=False, enabled=ENABLED):
        return run(p, self.catalog, self.sender, enabled, confirm)

    def test_mixed_components_all_sent(self):
        p = procedure(step(RW, "GENERIC_RW_SET_TORQUE_CC", {"WHEEL_NUMBER": "1", "TORQUE": "100"}),
                      step(ADCS, "GENERIC_ADCS_SET_MODE_CC", {"GNC_MODE": "BDOT_MODE"}))
        result = self.run_procedure(p)
        self.assertTrue(result["completed"])
        self.assertEqual([s["status"] for s in result["steps"]], ["sent", "sent"])
        self.assertEqual([n for n, _, _ in self.client.sent], ["GENERIC_RW_SET_TORQUE_CC", "GENERIC_ADCS_SET_MODE_CC"])
        self.assertEqual(self.client.sent[0][1], {"WHEEL_NUMBER": 1, "TORQUE": 100})

    def test_history_records_tagged(self):
        result = self.run_procedure(procedure(step(RW, "GENERIC_RW_NOOP_CC")))
        record = self.history.get(result["steps"][0]["recordId"])
        self.assertEqual(record.procedure, "Test")
        self.assertEqual(record.to_dict()["procedure"], "Test")

    def test_required_failure_stops(self):
        self.use(SendingClient(reject={"GENERIC_RW_NOOP_CC"}))
        p = procedure(step(RW, "GENERIC_RW_NOOP_CC", required=True),
                      step(ADCS, "GENERIC_ADCS_SET_MODE_CC"))
        result = self.run_procedure(p)
        self.assertFalse(result["completed"])
        self.assertEqual([s["status"] for s in result["steps"]], ["rejected", "skipped"])
        self.assertIn("refused", result["steps"][0]["error"])
        self.assertEqual(self.client.sent, [])

    def test_optional_failure_continues(self):
        self.use(SendingClient(reject={"GENERIC_RW_NOOP_CC"}))
        p = procedure(step(RW, "GENERIC_RW_NOOP_CC"), step(ADCS, "GENERIC_ADCS_SET_MODE_CC"))
        result = self.run_procedure(p)
        self.assertTrue(result["completed"])
        self.assertEqual([s["status"] for s in result["steps"]], ["rejected", "sent"])

    def test_not_logged_in_stops(self):
        self.use(SendingClient())
        self.catalog.get_command(RW, "GENERIC_RW_NOOP_CC")
        self.client.error = NotAuthenticated()
        p = procedure(step(RW, "GENERIC_RW_NOOP_CC"), step(RW, "GENERIC_RW_NOOP_CC"))
        result = self.run_procedure(p)
        self.assertEqual([s["status"] for s in result["steps"]], ["failed", "skipped"])
        self.assertEqual(result["steps"][0]["error"], "Log in to COSMOS first.")
        self.assertEqual(len(self.history.list()), 0)

    def test_check_reports_each_problem(self):
        p = procedure(step(RW, "GENERIC_RW_SET_TORQUE_CC", {"WHEEL_NUMBER": "7"}),
                      step(RW, "MISSING_CC"),
                      step("SAMPLE_DEBUG", "SAMPLE_SET_CC", {"VALUE": "1"}),
                      step(RW, "GENERIC_RW_NOOP_CC"))
        results = check(p, self.catalog, ENABLED)
        self.assertEqual(results[0]["error"], "WHEEL_NUMBER: Must be between 0 and 2.")
        self.assertIn("Unknown command", results[1]["error"])
        self.assertIn("sample isn't enabled", results[2]["error"])
        self.assertEqual(results[3], {"error": None, "hazard": None})

    def test_invalid_steps_send_nothing(self):
        p = procedure(step(RW, "GENERIC_RW_NOOP_CC"), step(RW, "GENERIC_RW_SET_TORQUE_CC", {"TORQUE": "x"}))
        with self.assertRaises(StepsInvalid) as ctx:
            self.run_procedure(p)
        self.assertIsNone(ctx.exception.steps[0]["error"])
        self.assertEqual(self.client.sent, [])

    def test_hazards_need_confirmation(self):
        p = procedure(step(RW, "GENERIC_RW_NOOP_CC"),
                      step(MGR, "MGR_REBOOT_CC"),
                      step(ADCS, "GENERIC_ADCS_SET_MODE_CC", {"GNC_MODE": "INERTIAL_MODE"}))
        with self.assertRaises(HazardsToConfirm) as ctx:
            self.run_procedure(p)
        hazards = [s["hazard"] for s in ctx.exception.steps]
        self.assertIsNone(hazards[0])
        self.assertEqual(hazards[1], "Reboots the spacecraft")
        self.assertIn("INERTIAL_MODE", hazards[2])
        self.assertEqual(self.client.sent, [])

        result = self.run_procedure(p, confirm=True)
        self.assertEqual([s["status"] for s in result["steps"]], ["sent"] * 3)
        self.assertEqual([c for _, _, c in self.client.sent], [False, True, True])


if __name__ == "__main__":
    unittest.main()
