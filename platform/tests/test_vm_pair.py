import unittest
from unittest.mock import patch
from core import vm_pair


class PairTest(unittest.TestCase):
    def test_boundaries(self):
        p = vm_pair.memory_policy
        for value in (None, 0, 3.99):
            self.assertEqual(p(value), "blocked")
        for value in (4, 5.99, 6, 11.99, 32):
            self.assertEqual(p(value), "serial")
        self.assertEqual(p(12, old_machine_writes_fenced=True), "parallel")

    def test_uuid_mismatch(self):
        with self.assertRaises(vm_pair.APIError):
            vm_pair.state("1", lambda *args: 'name="VM-vm-beta"\nUUID="bad"\nVMState="running"')

    def test_repeated_rest(self):
        calls = []
        def run(*args):
            if args[0] == "controlvm":
                calls.append(args)
                return ""
            return 'name="VM-vm-beta"\nUUID="'+vm_pair.FIRST+'"\nVMState="'+("saved" if calls else "running")+'"'
        for _ in range(2):
            self.assertTrue(vm_pair.execute("rest", {"slot":"1"}, run)["machines_at_rest"])
        self.assertEqual(calls,[("controlvm",vm_pair.FIRST,"savestate")])

    def test_host_failure(self):
        with self.assertRaises(vm_pair.APIError):
            vm_pair.execute("rest", {"slot":"1"}, lambda *args: "")

    def test_input(self):
        for args in [("rest", {}), ("probe", {"slot":"1","host":"elsewhere"}), ("rest", {"slot":"3"})]:
            with self.assertRaises(vm_pair.APIError):
                vm_pair.execute(*args)

    def test_busy(self):
        with vm_pair._busy, self.assertRaises(vm_pair.APIError):
            vm_pair.execute("rest", {"slot":"1"})

    def test_probe_discloses_only_result(self):
        with patch.object(vm_pair, "endpoint", return_value=("example.test",443)), patch.object(vm_pair.socket,"create_connection",side_effect=TimeoutError()):
            self.assertEqual(vm_pair.execute("probe", {"slot":"1"}), {"tcp":False})

    def test_missing_second_blocks_batch_before_change(self):
        calls=[]
        def state(slot, run):
            if slot == "2":
                raise vm_pair.APIError(409,"MISSING")
            return vm_pair.FIRST, "running"
        with patch.object(vm_pair,"state",state), self.assertRaises(vm_pair.APIError):
            vm_pair.execute("rest-all",{},lambda *a: calls.append(a))
        self.assertEqual(calls, [])


    def test_route_rejects_non_operator_and_other_origin(self):
        from types import SimpleNamespace
        from email.message import Message
        from core.v24_http import route
        headers = Message()
        headers["Host"] = "localhost"
        headers["Authorization"] = "Bearer synthetic"
        handler = SimpleNamespace(command="POST", path="/v2/admin/vm-pair/rest", headers=headers,
            server=SimpleNamespace(platform_v24=SimpleNamespace(authenticate=lambda token: {"subject_id":"reader"}), local_vms=object()))
        with self.assertRaises(vm_pair.APIError):
            route(handler)
        handler.server.platform_v24.authenticate=lambda token: {"subject_id":"operator"}
        with self.assertRaises(vm_pair.APIError):
            route(handler)
        headers["Origin"] = "http://localhost"
        handler._body=lambda **kwargs: {"slot":"1"}
        with patch.object(vm_pair,"execute",return_value={"machines_at_rest":True}) as op:
            self.assertEqual(route(handler),(200,{"machines_at_rest":True}))
            op.assert_called_once_with("rest",{"slot":"1"})

    def test_endpoint_read_and_redaction(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        import json
        with TemporaryDirectory() as d, patch.object(vm_pair,"CONFIG",Path(d)/"synthetic.json"):
            with self.assertRaises(vm_pair.APIError):
                vm_pair.endpoint("1")
            vm_pair.CONFIG.write_text(json.dumps({"VM-vm-beta":{"host":"8.8.8.8","port":443,"password":"test-only"}}))
            with patch.object(vm_pair.socket,"create_connection"):
                self.assertEqual(vm_pair.execute("probe",{"slot":"1"}), {"tcp":True})

