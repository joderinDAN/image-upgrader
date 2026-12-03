import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from scripts import bootstrap


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.root = Path(self.temp.name) / "部署 space & 中文"
        self.root.mkdir()
        self.environment = self.root / ".venv"
        self.python = self.environment / "Scripts" / "python.exe"
        self.python.parent.mkdir(parents=True)
        self.python.touch()
        self.requirements = self.root / "requirements.txt"
        self.requirements.write_text("Pillow>=10,<13\n", encoding="utf-8")
        self.marker = self.environment / ".image_upgrader_setup.json"
        self.state = {"python": "3.10 test", "bits": 64, "compatible": True,
                      "packages": {"Pillow": "12.3.0"}, "browser": "chromium.exe", "browser_exists": True}
        self.root_patch = patch.object(bootstrap, "ROOT", self.root)
        self.root_patch.start()
        self.runtime = patch.object(bootstrap.subprocess, "run", return_value=Mock(returncode=0))
        self.runtime.start()
        self.commands = patch.object(bootstrap, "run")
        self.run = self.commands.start()
        self.probes = patch.object(bootstrap, "probe", return_value=self.state)
        self.probe = self.probes.start()
        self.satisfied_patch = patch.object(bootstrap, "requirements_satisfied", return_value=True)
        self.satisfied = self.satisfied_patch.start()
        self.install_patch = patch.object(bootstrap, "install_dependencies")
        self.install = self.install_patch.start()

    def tearDown(self):
        self.install_patch.stop()
        self.satisfied_patch.stop()
        self.probes.stop()
        self.commands.stop()
        self.runtime.stop()
        self.root_patch.stop()
        self.temp.cleanup()

    def saved(self, state=None):
        record = {"requirements": hashlib.sha256(self.requirements.read_bytes()).hexdigest(),
                  "runtime": self.state if state is None else state}
        self.marker.write_text(json.dumps(record), encoding="utf-8")

    def test_first_deploy_installs_dependencies_and_matching_browser_before_marking_success(self):
        self.probe.side_effect = [None, {**self.state, "browser_exists": False}, self.state]
        self.assertEqual(bootstrap.deploy(), self.python)
        self.install.assert_called_once_with(self.python, self.requirements, False, None)
        self.run.assert_called_once_with(self.python, "-m", "playwright", "install", "chromium")
        self.assertEqual(json.loads(self.marker.read_text())["runtime"], self.state)

    def test_repeat_launch_reuses_ready_environment_without_network_or_marker_write(self):
        self.saved()
        before = self.marker.read_bytes()
        with patch.object(bootstrap.os, "replace", side_effect=AssertionError("rewrote marker")):
            self.assertEqual(bootstrap.deploy(), self.python)
        self.run.assert_not_called()
        self.assertEqual(self.marker.read_bytes(), before)

    def test_missing_browser_only_installs_browser_and_package_changes_refresh_dependencies(self):
        self.saved()
        self.probe.side_effect = [{**self.state, "browser_exists": False}, self.state]
        bootstrap.deploy()
        self.run.assert_called_once_with(self.python, "-m", "playwright", "install", "chromium")
        self.run.reset_mock()
        self.probe.side_effect = None
        self.probe.return_value = {**self.state, "packages": {"Pillow": "12.2.0"}}
        bootstrap.deploy()
        self.run.assert_not_called()
        self.install.assert_not_called()

    def test_requirements_change_and_explicit_repair_trigger_install(self):
        self.saved()
        self.requirements.write_text("Pillow>=12,<13\n", encoding="utf-8")
        self.satisfied.return_value = False
        bootstrap.deploy()
        self.assertEqual(self.install.call_count, 1)
        self.install.reset_mock()
        bootstrap.deploy(repair=True)
        self.assertEqual(self.install.call_count, 1)

    def test_corrupt_marker_is_replaced_only_after_success(self):
        self.marker.write_bytes(b"\xff\xfe")
        bootstrap.deploy()
        self.assertEqual(json.loads(self.marker.read_text())["runtime"], self.state)
        self.assertFalse(list(self.environment.glob(".setup-*")))

    def test_failed_install_or_browser_never_marks_environment_ready(self):
        self.probe.return_value = None
        self.install.side_effect = subprocess.CalledProcessError(1, ["pip"])
        with self.assertRaises(subprocess.CalledProcessError):
            bootstrap.deploy()
        self.assertFalse(self.marker.exists())
        self.install.side_effect = None
        self.probe.return_value = {**self.state, "browser_exists": False}
        with self.assertRaisesRegex(RuntimeError, "Chromium is missing"):
            bootstrap.deploy()
        self.assertFalse(self.marker.exists())

    def test_environment_creation_and_invalid_existing_folder_is_not_deleted(self):
        self.python.unlink()
        with self.assertRaisesRegex(RuntimeError, "incomplete"):
            bootstrap.deploy()
        self.assertTrue(self.environment.is_dir())
        self.python.parent.rmdir()
        self.environment.rmdir()
        def create(python, *arguments):
            if arguments[:2] == ("-m", "venv"):
                self.python.parent.mkdir(parents=True)
                self.python.touch()
        self.run.side_effect = create
        bootstrap.deploy()
        self.assertEqual(self.run.call_args_list[0], call(sys.executable, "-m", "venv", str(self.environment)))

    def test_launch_waits_for_gui_and_returns_its_exit_code_and_setup_only_does_not_launch(self):
        with patch.object(bootstrap, "deploy", return_value=self.python) as deploy, \
                patch.object(bootstrap.subprocess, "call", return_value=3) as launch:
            self.assertEqual(bootstrap.main([]), 3)
            launch.assert_called_once_with([str(self.python), str(self.root / "main.py")], cwd=self.root)
            launch.reset_mock()
            self.assertEqual(bootstrap.main(["--setup-only", "--repair"]), 0)
            launch.assert_not_called()
            deploy.assert_called_with(True)
            deploy.side_effect = RuntimeError("failed")
            self.assertEqual(bootstrap.main([]), 1)
            launch.assert_not_called()

    def test_probe_and_runtime_check_use_argument_arrays_with_spaces_and_unicode(self):
        self.probes.stop()
        with patch.object(bootstrap.subprocess, "run", return_value=Mock(
                returncode=0, stdout=json.dumps(self.state))) as run:
            self.assertEqual(bootstrap.probe(self.python), self.state)
            self.assertEqual(run.call_args.args[0][:2], [str(self.python), "-c"])
            self.assertNotIn("shell", run.call_args.kwargs)
        self.probes.start()

    def test_missing_marker_with_valid_dependencies_launches_without_install(self):
        bootstrap.deploy()
        self.install.assert_not_called()
        self.run.assert_not_called()
        self.assertTrue(self.marker.exists())

    def test_network_options_reach_installer_and_are_not_passed_to_application(self):
        self.probe.return_value = None
        with self.assertRaises(RuntimeError):
            bootstrap.deploy(direct=True, mirror="tuna")
        self.install.assert_called_with(self.python, self.requirements, True, "tuna")
        with patch.object(bootstrap, "deploy", return_value=self.python) as deploy, \
                patch.object(bootstrap.subprocess, "call", return_value=0) as launch:
            self.assertEqual(bootstrap.main(["--direct", "--mirror", "tuna"]), 0)
            deploy.assert_called_with(False, direct=True, mirror="tuna")
            self.assertEqual(launch.call_args.args[0], [str(self.python), str(self.root / "main.py")])

    def test_probe_rejects_missing_packages_incompatible_python_and_invalid_output(self):
        self.probes.stop()
        for result in (Mock(returncode=1, stdout=""), Mock(returncode=0, stdout="not json"),
                       Mock(returncode=0, stdout="[]"),
                       Mock(returncode=0, stdout=json.dumps({**self.state, "bits": 32})),
                       Mock(returncode=0, stdout=json.dumps({**self.state, "packages": None}))):
            with self.subTest(output=result.stdout), patch.object(bootstrap.subprocess, "run", return_value=result):
                self.assertIsNone(bootstrap.probe(self.python))
        self.probes.start()


class InstallationNetworkTests(unittest.TestCase):
    def test_direct_mirror_is_scoped_to_children_and_keeps_tls_verification(self):
        with patch.dict(os.environ, {'HTTPS_PROXY':'http://127.0.0.1:7890','PIP_CERT':'custom-ca.pem'},clear=True), \
                patch.object(bootstrap,'pip_version',return_value=(26,2)), \
                patch.object(bootstrap,'run_install_command') as run:
            bootstrap.install_dependencies(Path('python.exe'),Path('requirements.txt'),True,'tuna')
            self.assertEqual(run.call_count,1)
            command=run.call_args.args[0]
            environment=run.call_args.args[1]
            self.assertIn('--index-url',command)
            self.assertIn(bootstrap.MIRRORS['tuna'],command)
            self.assertEqual(command[command.index('--proxy')+1],'')
            self.assertEqual(environment['NO_PROXY'],'*')
            self.assertNotIn('HTTPS_PROXY',environment)
            self.assertEqual(environment['PIP_CERT'],'custom-ca.pem')
            self.assertEqual(os.environ['HTTPS_PROXY'],'http://127.0.0.1:7890')
            self.assertNotIn('NO_PROXY',os.environ)
            self.assertNotIn('--trusted-host',command)
            self.assertIn('--timeout',command)

    def test_failed_old_pip_upgrade_can_still_install_packages(self):
        with patch.object(bootstrap,'pip_version',return_value=(22,2)), \
                patch.object(bootstrap,'run_install_command',side_effect=[subprocess.CalledProcessError(1,['pip']),None]) as run:
            bootstrap.install_dependencies(Path('python.exe'),Path('requirements.txt'))
            self.assertEqual(run.call_count,2)
            self.assertIn('pip',run.call_args_list[0].args[0])
            self.assertIn('-r',run.call_args_list[1].args[0])

    def test_real_requirement_check_accepts_installed_and_rejects_wrong_version(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            requirement=Path(directory)/'requirements.txt'
            requirement.write_text('Pillow>=10,<13\n',encoding='utf-8')
            self.assertTrue(bootstrap.requirements_satisfied(sys.executable,requirement))
            requirement.write_text('Pillow<1\n',encoding='utf-8')
            self.assertFalse(bootstrap.requirements_satisfied(sys.executable,requirement))

    def test_default_double_click_prefers_mirror_then_falls_back(self):
        error=lambda:subprocess.CalledProcessError(1,['pip'],output='SSLError SSLEOFError EOF occurred in violation of protocol')
        with patch.object(bootstrap,'pip_version',return_value=(26,2)), \
                patch.object(bootstrap,'run_install_command',side_effect=[error(),error(),error(),'installed']) as run:
            self.assertEqual(bootstrap.install_dependencies(Path('python.exe'),Path('requirements.txt')),(True,'tuna'))
        self.assertEqual(run.call_count,4)
        commands=[value.args[0] for value in run.call_args_list]
        self.assertIn(bootstrap.MIRRORS['tuna'],commands[0])
        self.assertNotIn('--proxy',commands[0])
        self.assertNotIn('--index-url',commands[1])
        self.assertNotIn('--proxy',commands[1])
        self.assertIn('--proxy',commands[2])
        self.assertNotIn('--index-url',commands[2])
        self.assertIn(bootstrap.MIRRORS['tuna'],commands[3])
        self.assertIn('--proxy',commands[3])
        self.assertTrue(all('--trusted-host' not in command for command in commands))

    def test_package_error_does_not_trigger_network_route_switch(self):
        with patch.object(bootstrap,'pip_version',return_value=(26,2)), \
                patch.object(bootstrap,'run_install_command',side_effect=subprocess.CalledProcessError(1,['pip'],output='No matching distribution found')) as run:
            with self.assertRaises(subprocess.CalledProcessError):
                bootstrap.install_dependencies(Path('python.exe'),Path('requirements.txt'))
        self.assertEqual(run.call_count,1)

    def test_explicit_network_route_is_respected_without_automatic_switch(self):
        with patch.object(bootstrap,'pip_version',return_value=(26,2)), \
                patch.object(bootstrap,'run_install_command',side_effect=subprocess.CalledProcessError(1,['pip'],output='SSLError')) as run:
            with self.assertRaises(subprocess.CalledProcessError):
                bootstrap.install_dependencies(Path('python.exe'),Path('requirements.txt'),True,'tuna')
        self.assertEqual(run.call_count,1)

    def test_real_child_tls_warning_with_zero_exit_still_counts_as_install_failure(self):
        with self.assertRaises(subprocess.CalledProcessError) as error:
            bootstrap.run_install_command([sys.executable,'-c',"print('SSLError SSLEOFError EOF occurred in violation of protocol')"],os.environ.copy())
        self.assertTrue(bootstrap.install_network_error(error.exception))
        self.assertEqual(error.exception.returncode,1)

    def test_real_child_success_streams_output(self):
        output=bootstrap.run_install_command([sys.executable,'-c',"print('installation smoke OK')"],os.environ.copy())
        self.assertIn('installation smoke OK',output)


if __name__ == "__main__":
    unittest.main()
