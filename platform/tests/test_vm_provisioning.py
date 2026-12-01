from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from core.local_vm import CLONE, VBOX, LocalVMs, _tools_share_path
from core.service import APIError


class VMProvisioningTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix="vm-provisioning-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.workspace = root / "Workspace"
        self.project = self.workspace / "client" / "code"
        self.project.mkdir(parents=True)
        self.state = self.workspace / "runtime" / "state"
        self.state.mkdir(parents=True)
        self.tools = root / "VM-Tools"
        self.tools.mkdir()
        for patcher in (patch("core.local_vm.WORKSPACE_SHARE_ROOT", self.workspace),
                        patch("core.local_vm.VM_TOOLS_ROOT", self.tools),
                        patch("core.local_vm.os.environ", {})):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.manager = LocalVMs(self.state)
        self.manager._registries = ()
        self.commands = []
        self.vm_state = "poweroff"
        self.fail_command = ""
        guard = patch("core.local_vm._run", self.fake_run)
        guard.start()
        self.addCleanup(guard.stop)

    def fake_run(self, argv, timeout):
        if argv[0] != VBOX:
            self.assertEqual(argv[-4:], ["-File", CLONE, "-AccountId", "acc901"])
            self.assertEqual(timeout, 240)
            self.commands.append(("clone", argv))
            return ""
        command = argv[1]
        if command == "list":
            if self.vm_state == "running" and argv[-1] == "runningvms":
                return '"VM-acc901" {aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa}'
            return ""
        if command == "showvminfo":
            self.assertEqual(argv[2:], ["VM-acc901", "--machinereadable"])
            return f'VMState="{self.vm_state}"\nmemory="6144"'
        self.assertIn(command, ("modifyvm", "sharedfolder", "startvm"))
        self.commands.append((command, argv))
        if command == self.fail_command:
            raise APIError(502, "VM_COMMAND_FAILED")
        if command == "startvm":
            self.vm_state = "running"
        return ""

    def create(self, project=True):
        body = {"account_id": "acc901", "purpose": "临时测试", "timezone": "UTC"}
        if project:
            body["share_path"] = str(self.project)
        return self.manager.execute("create", body)

    def test_clone_configure_and_share_before_start(self):
        result = self.create()
        self.assertEqual([command for command, _ in self.commands],
                         ["clone", "modifyvm", "sharedfolder", "sharedfolder", "startvm"])
        self.assertEqual(self.commands[1][1], [VBOX, "modifyvm", "VM-acc901", "--memory=6144", "--cpus=4",
                         "--vram=128", "--accelerate-3d=off", "--clipboard-mode=bidirectional",
                         "--drag-and-drop=bidirectional"])
        self.assertEqual(self.commands[2][1], [VBOX, "sharedfolder", "add", "VM-acc901", "--name=project_work",
                         "--hostpath=" + str(self.project), "--automount", "--auto-mount-point=Z:"])
        self.assertEqual(self.commands[3][1], [VBOX, "sharedfolder", "add", "VM-acc901", "--name=vm_tools",
                         "--hostpath=" + str(self.tools), "--readonly", "--automount", "--auto-mount-point=Y:"])
        self.assertEqual(result["items"][-1]["status"], "running")

    def test_absent_tools_does_not_prevent_existing_clone_flow(self):
        with patch("core.local_vm.VM_TOOLS_ROOT", self.tools / "absent"):
            self.create(project=False)
        self.assertEqual([command for command, _ in self.commands], ["clone", "modifyvm", "startvm"])

    def test_invalid_tools_stops_before_cloning(self):
        invalid = self.tools / "a-file"
        invalid.touch()
        with patch("core.local_vm.VM_TOOLS_ROOT", invalid), self.assertRaises(APIError) as caught:
            self.create()
        self.assertEqual(caught.exception.code, "VM_TOOLS_SHARE_INVALID")
        self.assertFalse(self.commands)

    def test_modify_error_leaves_vm_registered_and_never_starts_it(self):
        self.fail_command = "modifyvm"
        with self.assertRaises(APIError) as caught:
            self.create()
        self.assertEqual(caught.exception.code, "VM_CLONED_FOLLOWUP_REQUIRED")
        self.assertEqual(self.vm_state, "poweroff")
        self.assertEqual([command for command, _ in self.commands], ["clone", "modifyvm"])
        self.assertIn("VM-acc901", {item["name"] for item in self.manager.execute("list", {})["items"]})

    def test_share_preview_allows_projects_and_preserves_protected_paths(self):
        self.assertEqual(_tools_share_path(), self.tools)
        preview = self.manager.execute("share-preview", {"account_id": "acc901", "share_path": str(self.project)})
        self.assertIn("--auto-mount-point=Z:", preview["command"])
        secret = self.state.parent / "secrets" / "private"
        secret.mkdir(parents=True)
        hidden = self.project / ".git"
        hidden.mkdir()
        for path in (self.workspace, self.state.parent, self.state, secret, hidden,
                     self.tools, self.project / ".." / "code"):
            with self.subTest(path=path), self.assertRaises(APIError):
                self.manager.execute("share-preview", {"account_id": "acc901", "share_path": str(path)})
        self.assertFalse(self.commands)
