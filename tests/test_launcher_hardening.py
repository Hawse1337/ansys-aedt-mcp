"""Offline regression tests: no AEDT, COM, gRPC or real processes are started."""
import os

import aedt_launcher
import tempfile
import sys
import subprocess
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from aedt_launcher import AedtLaunchError, AedtLauncher
import pyaedt_backend as backend
from session_discovery import SessionDiscovery


class LauncherRegressionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.install = Path(self.temp.name)
        self._roots = patch.object(
            aedt_launcher, "_trusted_aedt_roots", return_value=[self.install.resolve()]
        )
        self._roots.start()
        self.addCleanup(self._roots.stop)
        (self.install / 'ansysedt.exe').write_bytes(b'not executable')
        self.process = Mock(pid=12345)
        self.process.poll.return_value = None
        self.process.wait.return_value = 0
        self.factory = Mock(return_value=self.process)
        self.worker = Mock()
        self.worker.execute.return_value = {'connected': True, 'pid': 12345, 'port':50051, 'aedt_version': '2026.1'}
        self.now = 0.0

    def tearDown(self):
        self.temp.cleanup()

    def sleep(self, seconds):
        self.now += seconds

    def launcher(self, **options):
        values = dict(worker_client=self.worker, process_factory=self.factory,
                      choose_free_port=lambda: 50051, port_is_free=lambda port: True,
                      port_is_open=lambda port: False, monotonic=lambda: self.now, sleep=self.sleep)
        values.update(options)
        return AedtLauncher(**values)

    def test_no_broker_is_created_during_passive_timeout(self):
        with self.assertRaisesRegex(AedtLaunchError, 'no broker probe was started'):
            self.launcher().launch(install_dir=self.install, timeout=2)
        self.factory.assert_called_once()
        self.worker.execute.assert_not_called()
        self.worker.release.assert_not_called()
        self.process.terminate.assert_not_called()
        self.process.kill.assert_not_called()

    def test_repeated_call_after_timeout_releases_the_orphan_and_retries(self):
        launcher = self.launcher()
        with self.assertRaisesRegex(AedtLaunchError, 'timed out'):
            launcher.launch(install_dir=self.install, timeout=1)
        # No adoptable port: the guard-spawned orphan is auto-released and a
        # clean process is started instead of deadlocking until a human closes
        # the AEDT window.
        with self.assertRaisesRegex(AedtLaunchError, 'timed out'):
            launcher.launch(install_dir=self.install, timeout=1)
        self.assertEqual(self.factory.call_count, 2)
        self.process.terminate.assert_called()

    def test_one_handshake_receives_remaining_budget_not_five_second_probes(self):
        result = self.launcher(port_is_open=lambda port: True).launch(install_dir=self.install, timeout=240)
        self.worker.execute.assert_called_once()
        self.assertEqual(self.worker.execute.call_args.kwargs['timeout'], 240)
        self.assertEqual(self.worker.execute.call_args.args[0].key, 'pid:12345')
        self.assertEqual(result['pid'], 12345)

    def test_unconfirmed_orphan_exit_retains_session_and_does_not_spawn(self):
        launcher = self.launcher()
        with self.assertRaisesRegex(AedtLaunchError, 'timed out'):
            launcher.launch(install_dir=self.install, timeout=1)
        self.process.wait.side_effect = subprocess.TimeoutExpired('fake AEDT', 10)
        with patch('aedt_guard.managed.discard_launch') as discard:
            with self.assertRaisesRegex(AedtLaunchError, 'could not confirm exit'):
                launcher.launch(install_dir=self.install, timeout=1)
            discard.assert_not_called()
        self.assertEqual(self.factory.call_count, 1)
        self.assertIs(launcher._unfinished_launch[0], self.process)

    def test_handshake_error_does_not_kill_during_the_same_launch(self):
        self.worker.execute.side_effect = TimeoutError('connection pending')
        launcher = self.launcher(port_is_open=lambda port: True)
        with self.assertRaisesRegex(AedtLaunchError, 'no retry or termination'):
            launcher.launch(install_dir=self.install, timeout=240)
        self.worker.execute.assert_called_once()
        self.worker.release.assert_not_called()
        self.process.terminate.assert_not_called()
        # A later retry may try to adopt first; when that also fails it releases
        # the guard-spawned orphan automatically and starts a clean process.
        with self.assertRaisesRegex(AedtLaunchError, 'no retry or termination'):
            launcher.launch(install_dir=self.install, timeout=240)
        self.assertEqual(self.factory.call_count, 2)
        self.process.terminate.assert_called()

    def test_retry_adopts_a_ready_guard_spawned_session(self):
        launcher = self.launcher()
        with self.assertRaisesRegex(AedtLaunchError, 'timed out'):
            launcher.launch(install_dir=self.install, timeout=1)
        before = self.factory.call_count
        ready = self.launcher(port_is_open=lambda port: True)
        ready._unfinished_launch = launcher._unfinished_launch
        result = ready.launch(install_dir=self.install, timeout=30)
        self.assertEqual(result['pid'], 12345)
        self.assertEqual(result['recovered'], True)
        self.assertEqual(self.factory.call_count, before)
        self.process.terminate.assert_not_called()

    def test_identity_version_or_connection_mismatch_never_returns_success(self):
        invalid = [None, {}, {'connected':False, 'pid':12345, 'port':50051, 'aedt_version':'2026.1'},
                   {'connected':True, 'pid':999, 'port':50051, 'aedt_version':'2026.1'},
                   {'connected':True, 'pid':True, 'port':50051, 'aedt_version':'2026.1'},
                   {'connected':True, 'pid':12345, 'port':50051, 'aedt_version':'2023.1'},
                   {'connected':True, 'pid':12345, 'port':0, 'aedt_version':'2026.1'},
                   {'connected':True, 'pid':12345, 'port':59999, 'aedt_version':'2026.1'}]
        for value in invalid:
            with self.subTest(value=value):
                self.worker.execute.return_value = value
                with self.assertRaises(AedtLaunchError):
                    self.launcher(port_is_open=lambda port: True).launch(install_dir=self.install, timeout=1)

    def test_nonfinite_or_invalid_timeout_never_starts_process(self):
        for value in (float('nan'), float('inf'), -1, 0, True, 'nan', 'inf', 'x'):
            with self.subTest(value=value):
                with self.assertRaises(AedtLaunchError):
                    self.launcher().launch(install_dir=self.install, timeout=value)
        self.factory.assert_not_called()

    def test_invalid_selected_port_never_starts_process(self):
        with self.assertRaises(AedtLaunchError):
            self.launcher(choose_free_port=lambda: 0).launch(install_dir=self.install)
        self.factory.assert_not_called()

    def test_concurrent_launch_is_refused_before_process_creation(self):
        launcher = self.launcher()
        launcher._launch_lock.acquire()
        try:
            with self.assertRaisesRegex(AedtLaunchError, 'already in progress'):
                launcher.launch(install_dir=self.install)
        finally:
            launcher._launch_lock.release()
        self.factory.assert_not_called()

    def test_failed_process_may_exit_before_a_later_explicit_launch(self):
        launcher = self.launcher()
        with self.assertRaises(AedtLaunchError):
            launcher.launch(install_dir=self.install, timeout=1)
        self.process.poll.return_value = 1
        with self.assertRaisesRegex(AedtLaunchError, 'exited with code 1'):
            launcher.launch(install_dir=self.install, timeout=1)
        self.assertEqual(self.factory.call_count, 2)


class DiscoveryRegressionTests(unittest.TestCase):
    def test_lan_listener_is_reported_and_command_line_port_is_only_a_hint(self):
        process = SimpleNamespace(info={'pid': 12345, 'name':'ansysedt.exe', 'exe':None,
                                       'create_time':None, 'cmdline':['ansysedt.exe','-grpcsrv','2004']})
        connection = SimpleNamespace(pid=12345,status='LISTEN',laddr=('192.168.0.10',2004))
        worker = Mock()
        discovery = SessionDiscovery(process_iter=lambda attrs:[process],net_connections=lambda kind:[connection],worker_client=worker)
        result = discovery.list_sessions()[0]
        self.assertEqual(result['listening_ports'], [2004])
        self.assertEqual(result['configured_grpc_port'], 2004)
        worker.execute.assert_not_called()
        discovery._net_connections = Mock(side_effect=PermissionError())
        result = discovery.list_sessions()[0]
        self.assertEqual(result['listening_ports'], [])
        self.assertEqual(result['configured_grpc_port'], 2004)

    def test_invalid_process_identifiers_and_command_lines_are_ignored(self):
        records = [SimpleNamespace(info={'pid': True,'name':'ansysedt.exe'}),
                   SimpleNamespace(info={'pid':-1,'name':'ansysedt.exe'}),
                   SimpleNamespace(info={'pid':12345,'name':'ansysedt.exe','cmdline':['x','-grpcsrv','65536']})]
        discovery = SessionDiscovery(process_iter=lambda attrs:records,net_connections=lambda kind:[],worker_client=Mock())
        result = discovery.list_sessions()
        self.assertEqual(len(result),1)
        self.assertNotIn('configured_grpc_port',result[0])


def fake_vendor_module():
    module = SimpleNamespace(launches=0, settings=SimpleNamespace(
        remote_rpc_session=None, remote_api=False, use_lsf_scheduler=False,
        grpc_local=True, grpc_listen_all=False, activate_on_init=True, restore_window_on_init=True,
    ))
    def launch(*args, **kwargs):
        module.launches += 1
        raise AssertionError('a fallback would have launched AEDT')
    module.launch_aedt = launch
    class Desktop:
        def __init__(self, **kwargs):
            module.last_desktop_kwargs = dict(kwargs)
            self.new_desktop = kwargs['new_desktop']
            self.port = kwargs.get('port', 50051)
            self.is_grpc_api = True
            self.aedt_process_id = 12345
            # Attach-only factory deliberately lets PyAEDT discover the version;
            # a fake desktop must still expose one for the guard's post-check.
            self.aedt_version_id = kwargs.get('version', '2026.1')
            self.check_starting_mode()
            self._validate_port()
            self._Desktop__initialize(False)
        def check_starting_mode(self):
            self.is_grpc_api = False
        def _check_if_initialized(self):
            return True
        def _validate_port(self):
            # Simulates the exact bug: vendor discovery misses the target.
            self.new_desktop = True
            self.port = 59999
        def _Desktop__initialize(self,new_desktop_required=None):
            if self.new_desktop or new_desktop_required:
                module.launch_aedt()
            return True
        def _Desktop__dispatch_win32(self,*args):
            module.launch_aedt()
        def _Desktop__run_student(self):
            module.launch_aedt()
    module.Desktop = Desktop
    return module


class AttachOnlyRegressionTests(unittest.TestCase):
    def test_unverified_pid_or_non_aedt_port_never_invokes_vendor(self):
        with patch.object(backend,'_audited_desktop_module') as factory, patch('psutil.Process',side_effect=ProcessLookupError()):
            with self.assertRaises(backend.BackendCommandError):
                backend._default_desktop_factory(aedt_process_id=12345,new_desktop=False)
            factory.assert_not_called()

    def test_listener_owner_must_exist_and_be_aedt(self):
        connection = SimpleNamespace(pid=12345,status='LISTEN',laddr=('192.168.0.10',50051))
        process = Mock()
        process.name.return_value = 'python.exe'
        with patch('psutil.net_connections',return_value=[connection]),patch('psutil.Process',return_value=process):
            with self.assertRaisesRegex(backend.BackendCommandError,'does not belong'):
                backend._existing_target_owner({'new_desktop':False,'port':50051})

    def test_unknown_listener_owner_is_not_treated_as_aedt(self):
        connection = SimpleNamespace(pid=None,status='LISTEN',laddr=('127.0.0.1',50051))
        with patch('psutil.net_connections',return_value=[connection]):
            with self.assertRaisesRegex(backend.BackendCommandError,'owner is unknown'):
                backend._existing_target_owner({'new_desktop':False,'port':50051})

    def test_constructor_bypasses_false_negative_port_discovery_without_launch(self):
        module = fake_vendor_module()
        original = module.Desktop._validate_port
        with patch.dict(os.environ,{},clear=True), patch.object(backend,'_existing_target_owner',return_value=(12345,1000.0)), patch.object(backend,'_audited_desktop_module',return_value=module):
            result = backend._default_desktop_factory(version='2026.1',new_desktop=False,port=50051,machine='localhost')
        self.assertEqual(result.aedt_process_id,12345)
        self.assertEqual(result.port,50051)
        self.assertEqual(module.launches,0)
        self.assertNotIn("version", module.last_desktop_kwargs)
        self.assertIs(module.Desktop._validate_port,original)

    def test_all_audited_fallback_entries_refuse_and_restore_after_exception(self):
        module = fake_vendor_module()
        original = module.launch_aedt
        with self.assertRaisesRegex(backend.BackendCommandError,'fallback launch'):
            with backend._attach_only_desktop(module,{'port':50051}):
                module.launch_aedt()
        self.assertIs(module.launch_aedt,original)
        for name in ('_Desktop__dispatch_win32','_Desktop__run_student'):
            with backend._attach_only_desktop(module,{'port':50051}):
                with self.assertRaises(backend.BackendCommandError):
                    getattr(module.Desktop,name)(None)
        self.assertEqual(module.launches,0)

    def test_initializer_refuses_new_desktop_and_com_without_pid(self):
        module = fake_vendor_module()
        with backend._attach_only_desktop(module,{'port':50051}):
            for obj,required in [(SimpleNamespace(new_desktop=True),False),
                                 (SimpleNamespace(new_desktop=False),True),
                                 (SimpleNamespace(new_desktop=False,is_grpc_api=False),False)]:
                with self.assertRaises(backend.BackendCommandError):
                    module.Desktop._Desktop__initialize(obj,required)

    def test_unreviewed_pyaedt_version_is_refused(self):
        for version in ("1.10.0", "1.12.1", "2.0.0"):
            with self.subTest(version=version), patch("importlib.metadata.version", return_value=version):
                with self.assertRaisesRegex(backend.BackendCommandError, "audited for PyAEDT 1.12.0"):
                    backend._audited_desktop_module()

    def test_version_label_alone_does_not_approve_changed_desktop(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "desktop.py").write_bytes(b"modified")
            dist = Mock()
            dist.locate_file.return_value = root
            with patch("importlib.metadata.version", return_value="1.12.0"), \
                    patch("importlib.metadata.distribution", return_value=dist), \
                    self.assertRaisesRegex(backend.BackendCommandError, "differs from the audited wheel"):
                backend._audited_desktop_module()

    def test_remote_transport_cannot_skip_the_112_local_port_gate(self):
        for field, value in (("grpc_local", False), ("grpc_listen_all", True), ("remote_api", True)):
            module = fake_vendor_module()
            setattr(module.settings, field, value)
            with self.subTest(field=field), self.assertRaisesRegex(backend.BackendCommandError, "remote/LSF"):
                with backend._attach_only_desktop(module, {"port": 50051}):
                    self.fail("must not enter an unvalidated remote branch")
            self.assertEqual(module.launches, 0)

    def test_installed_wheel_grpc_orchestrator_reaches_only_the_mock_attach(self):
        # Exercise the actual 1.12 branch and method signatures without
        # constructing Desktop, loading a vendor DLL, or touching a socket.
        module = backend._audited_desktop_module()
        self.assertTrue(module.settings.release_own_handles_only)
        desktop = SimpleNamespace(
            new_desktop=False, machine="localhost", port=50051, logger=Mock(),
            aedt_install_dir="unused", student_version=False, is_grpc_api=True,
        )
        cls = module.Desktop
        with patch.object(module, "ON_CI", False), patch.object(module, "launch_aedt") as launch, \
                patch.object(cls, "_Desktop__initialize", return_value=True) as attach, \
                patch.object(backend, "_existing_target_owner", return_value=(12345, 1000.0)), \
                backend._attach_only_desktop(module, {"port": 50051}, verified_owner=(12345, 1000.0),
                                             grpc_port_hint=50051):
            desktop._validate_port = cls._validate_port.__get__(desktop)
            desktop._Desktop__initialize = cls._Desktop__initialize.__get__(desktop)
            self.assertTrue(cls._Desktop__init_grpc(desktop))
        attach.assert_called_once_with(desktop, new_desktop_required=False)
        launch.assert_not_called()

    def test_real_wheel_borrowed_init_preserves_focus_and_restores_settings_on_failure(self):
        module = backend._audited_desktop_module()
        native = Mock()
        native.GetVersion.return_value = "2026.1.0"
        desktop = SimpleNamespace(odesktop=native)
        settings = module.settings
        before = settings.activate_on_init, settings.restore_window_on_init
        with self.assertRaisesRegex(RuntimeError, "cancelled"):
            with backend._attach_only_desktop(module, {"port": 50051}, borrowed=True):
                self.assertFalse(settings.activate_on_init)
                self.assertFalse(settings.restore_window_on_init)
                module.Desktop._Desktop__init_desktop(desktop)
                raise RuntimeError("cancelled")
        self.assertEqual((settings.activate_on_init, settings.restore_window_on_init), before)
        native.RestoreWindow.assert_not_called()

    def test_real_factory_paths_reuse_only_the_verified_desktop(self):
        import ansys.aedt.core as aedt
        module = fake_vendor_module()
        desktop = object.__new__(module.Desktop)
        desktop._guard_attach_identity = (12345, 1000.0, 50051)
        desktop._guard_borrowed = True
        desktop.aedt_process_id, desktop.port = 12345, 50051
        desktop.odesktop = SimpleNamespace(GetProcessID=lambda: 12345)
        module._desktop_sessions = {12345: desktop}
        caps = backend.OfficialCapabilities()
        app = SimpleNamespace(desktop_class=desktop, project_name="P", design_name="D")
        flags = []

        def construct(**kwargs):
            flags.append((module.settings.activate_on_init, module.settings.restore_window_on_init))
            self.assertTrue(desktop._check_if_initialized())
            with self.assertRaisesRegex(backend.BackendCommandError, "did not reuse"):
                object.__new__(module.Desktop)._check_if_initialized()
            with self.assertRaisesRegex(backend.BackendCommandError, "fallback launch"):
                module.launch_aedt()
            return app

        conn = dict(port=50051, new_desktop=False, machine="localhost")
        with patch.object(backend, "_audited_desktop_module", return_value=module), \
                patch.object(backend, "_existing_target_owner", return_value=(12345, 1000.0)), \
                patch.object(aedt, "get_pyaedt_app", side_effect=construct), \
                patch.object(aedt, "Hfss", side_effect=construct):
            self.assertIs(caps._resolve_app(desktop, "P", "D"), app)
            self.assertIs(backend._default_hfss_factory(desktop, **conn), app)
            created = caps._create_design(desktop, backend.AedtTarget("port", 50051),
                                          {"app_type": "Hfss", "design_name": "D"}, conn)
            self.assertTrue(created["created"])
        self.assertEqual(flags, [(False, False), (False, False), (True, True)])
        self.assertEqual(module.launches, 0)

    def test_app_factory_denies_stale_cache_reused_pid_or_mismatched_result(self):
        for case in ("cached", "birth", "port", "missing_identity", "result"):
            module = fake_vendor_module()
            desktop = SimpleNamespace(_guard_attach_identity=(12345, 1000.0, 50051), _guard_borrowed=False,
                                      port=50051, aedt_process_id=12345, odesktop=SimpleNamespace(GetProcessID=lambda: 12345))
            module._desktop_sessions = {12345: desktop}
            owner = (12345, 1000.0)
            if case == "cached":
                module._desktop_sessions[12345] = object()
            elif case == "birth":
                owner = (12345, 2000.0)
            elif case == "port":
                desktop.port = 50444
            elif case == "missing_identity":
                del desktop._guard_attach_identity
            factory = Mock(return_value=SimpleNamespace(desktop_class=object()))
            with self.subTest(case=case), patch.object(backend, "_audited_desktop_module", return_value=module), \
                    patch.object(backend, "_existing_target_owner", return_value=owner), \
                    self.assertRaises(backend.BackendCommandError):
                backend._call_on_verified_desktop(desktop, factory)
            self.assertEqual(factory.call_count, int(case == "result"))

    def test_grpc_handshake_requires_same_validated_object_and_target(self):
        for changed in ("missing", "object", "port", "machine", "grpc_local", "replay"):
            module = fake_vendor_module()
            desktop = SimpleNamespace(port=50051, machine="localhost", new_desktop=False, is_grpc_api=True)
            with self.subTest(changed=changed), patch.object(backend, "_existing_target_owner",
                    return_value=(12345, 1000.0)), backend._attach_only_desktop(module, {"port": 50051}):
                if changed != "missing":
                    self.assertEqual(module.Desktop._validate_port(desktop), 50051)
                if changed == "object":
                    desktop = SimpleNamespace(**vars(desktop))
                elif changed == "port":
                    desktop.port = 50052
                elif changed == "machine":
                    desktop.machine = "other-host"
                elif changed == "grpc_local":
                    module.settings.grpc_local = False
                elif changed == "replay":
                    self.assertTrue(module.Desktop._Desktop__initialize(desktop, False))
                with self.assertRaises(backend.BackendCommandError):
                    module.Desktop._Desktop__initialize(desktop, False)
            self.assertEqual(module.launches, 0)

    def test_com_initializer_loads_utilities_without_creating_an_application(self):
        module = fake_vendor_module()
        clr = Mock()
        wrapper = Mock()
        comutil = object()
        com = SimpleNamespace(Ansoft=SimpleNamespace(CoreCOMScripting=SimpleNamespace(
            Util=SimpleNamespace(COMUtil=comutil), COM=SimpleNamespace(StandalonePyScriptWrapper=wrapper))))
        fake_modules = {'ansys.aedt.core.internal.clr_module':SimpleNamespace(_clr=clr), 'Ansys':com,
                        'Ansys.Ansoft':com.Ansoft, 'Ansys.Ansoft.CoreCOMScripting':com.Ansoft.CoreCOMScripting}
        desktop = SimpleNamespace(new_desktop=False,is_grpc_api=False)
        with patch.dict(sys.modules,fake_modules), backend._attach_only_desktop(module,{'aedt_process_id':12345}):
            self.assertIsNone(module.Desktop._Desktop__initialize(desktop,False))
        self.assertIs(desktop.COMUtil,comutil)
        clr.AddReference.assert_called_once_with('Ansys.Ansoft.CoreCOMScripting')
        wrapper.CreateObject.assert_not_called()
        wrapper.CreateObjectNew.assert_not_called()

    def test_com_initializer_reports_missing_pythonnet_without_fallback(self):
        module = fake_vendor_module()
        desktop = SimpleNamespace(new_desktop=False,is_grpc_api=False)
        with patch.dict(sys.modules,{'ansys.aedt.core.internal.clr_module':SimpleNamespace(_clr=None)}), backend._attach_only_desktop(module,{'aedt_process_id':12345}):
            with self.assertRaisesRegex(backend.BackendCommandError,'ansys-pythonnet'):
                module.Desktop._Desktop__initialize(desktop,False)

    def test_environment_target_override_is_refused(self):
        for name,value in [('PYAEDT_PROCESS_ID','999'),('PYAEDT_DESKTOP_PORT','999'),
                           ('PYAEDT_DOC_GENERATION','true'),('PYAEDT_NON_GRAPHICAL','1')]:
            with self.subTest(name=name), patch.dict(os.environ,{name:value},clear=True):
                with self.assertRaises(backend.BackendCommandError):
                    backend._default_desktop_factory(aedt_process_id=12345,new_desktop=False)

    def test_unreviewed_vendor_layout_and_remote_settings_fail_closed(self):
        module = fake_vendor_module()
        module.Desktop._Desktop__initialize = None
        with self.assertRaisesRegex(backend.BackendCommandError,'layout differs'):
            with backend._attach_only_desktop(module,{}):
                self.fail('must never enter')
        module = fake_vendor_module()
        module.settings.remote_rpc_session = object()
        with patch.dict(os.environ,{},clear=True), patch.object(backend,'_existing_target_owner',return_value=(12345,1000.0)), patch.object(backend,'_audited_desktop_module',return_value=module):
            with self.assertRaisesRegex(backend.BackendCommandError,'remote/LSF'):
                backend._default_desktop_factory(version='2026.1',new_desktop=False,port=50051)

    def test_process_creation_time_change_aborts_without_closing_any_desktop(self):
        module = fake_vendor_module()
        owners = [(12345,1000.0),(12345,1000.0),(12345,2000.0)]
        with patch.dict(os.environ,{},clear=True), patch.object(backend,'_existing_target_owner',side_effect=owners), patch.object(backend,'_audited_desktop_module',return_value=module):
            with self.assertRaisesRegex(backend.BackendCommandError,'identity changed'):
                backend._default_desktop_factory(version='2026.1',new_desktop=False,port=50051)

    def test_pid_handshake_uses_command_line_hint_without_socket_owner_enumeration(self):
        module = fake_vendor_module()
        process = Mock()
        process.name.return_value = 'ansysedt.exe'
        process.create_time.return_value = 1000.0
        process.cmdline.return_value = ['ansysedt.exe','-grpcsrv','51568','-ng']
        with patch.dict(os.environ,{},clear=True), patch('psutil.Process',return_value=process), patch('psutil.net_connections',side_effect=AssertionError('must not enumerate sockets')), patch.object(backend,'_audited_desktop_module',return_value=module):
            result = backend._default_desktop_factory(version='2026.1',new_desktop=False,aedt_process_id=12345)
        self.assertEqual(result.aedt_process_id,12345)
        self.assertEqual(result.port,51568)
        self.assertTrue(result.is_grpc_api)
        self.assertEqual(module.launches,0)

    def test_invalid_command_line_port_remains_a_com_candidate_not_a_guessed_grpc_target(self):
        process = Mock()
        for command_line in ([], ['ansysedt.exe','-grpcsrv','65536'], ['ansysedt.exe','-grpcsrv','not-a-port']):
            process.cmdline.return_value = command_line
            with patch('psutil.Process',return_value=process):
                self.assertEqual(backend._pid_launch_hints(12345)[0],None)


if __name__ == '__main__':
    unittest.main()
