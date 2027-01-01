"""Contract- und Regressionstests fuer priv_viessmann3e."""

import datetime
import json
import os
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

from lib.plugin import Plugins
from plugins.priv_viessmann3e import Viessmann3E, client, scanner
from plugins.priv_viessmann3e.webif import WebInterface
from tests.mock.core import MockSmartHome
from tests.plugin_contract._mockitem import MockItem
from tests.plugin_contract.base import BasePluginContractTest
from tests.plugin_contract.with_yaml import YamlPluginContractTest

ECU = 0x680


class TestViessmann3E(BasePluginContractTest, YamlPluginContractTest):
    PLUGIN_CLASS = Viessmann3E
    PLUGIN_INIT_PARAMS = {
        'can_port': 'can0',
        'pause_item': '',
        'read_all_at_init': True,
        'open3e_update_check': False,
        'enable_energy_totals': True,
        'energy_total_read_cycle': 60,
        'energy_total_crosscheck': False,
    }
    ITEM_ATTR_SETS = [{'viess3e_did': '268', 'viess3e_read_cycle': 60}]

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.sh = MockSmartHome()
        self.sh.get_vardir = lambda: tmp.name
        super().setUp()
        self.plugin.devices = {ECU: {'dids': {268: None, 548: None, 923: None}}}

    def test_total_source_dids_are_read_again_after_one_cycle(self):
        self.plugin._total_source_ecus = {ECU}
        reads = []
        for now in range(0, 180, 15):
            plan = {}
            self.plugin._extend_plan_with_totals(plan, float(now), now == 0)
            if plan:
                self.assertEqual(plan, {ECU: {548}})
                reads.append(now)
        self.assertEqual(reads, [0, 60, 120])

    def test_read_all_at_init_includes_item_with_only_a_did(self):
        item = MockItem('test.only_did', {'viess3e_did': '268'})
        self.plugin.parse_item(item)
        self.assertEqual(self.plugin.get_active_init_items(), [item])
        self.assertEqual(self.plugin.get_active_cyclic_items(), [])

    def test_item_with_only_a_did_is_ignored_without_read_all_at_init(self):
        self.plugin.read_all_at_init = False
        self.plugin.parse_item(MockItem('test.only_did', {'viess3e_did': '268'}))
        self.assertEqual(self.plugin.get_item_list(), [])

    def test_read_all_at_init_ignores_foreign_items(self):
        self.plugin.parse_item(MockItem('test.foreign', {'knx_dpt': '1'}))
        self.assertEqual(self.plugin.get_item_list(), [])

    def test_passive_item_is_activated_after_scan(self):
        item = MockItem('test.passive', {'viess3e_did': '401', 'viess3e_read_cycle': 60})
        self.plugin.parse_item(item)
        self.assertEqual(self.plugin.get_non_active_items(), [item])
        self.assertEqual(self.plugin.get_active_cyclic_items(), [])
        self.plugin.devices[ECU]['dids'][401] = None
        self.plugin.check_non_active_items()
        self.assertEqual(self.plugin.get_non_active_items(), [])
        self.assertEqual(self.plugin.get_active_cyclic_items(), [item])
        self.assertEqual(self.plugin.get_active_init_items(), [item])

    def message_item(self, **attributes):
        conf = {
            'viess3e_message': 'HeatPumpDefrost',
            'database': 'yes',
            'database_acl': 'ro',
            'database_write_on_shutdown': 'false',
            **attributes,
        }
        item = MockItem('test.defrost', conf)
        self.plugin.logger = mock.Mock()
        self.plugin.parse_item(item)
        return item

    def test_message_item_is_registered_and_reads_nothing_itself(self):
        self.message_item()
        self.assertEqual(self.plugin.message_history.sources(), {(ECU, 'Status')})
        self.assertEqual(self.plugin.get_active_items(), [])
        self.assertEqual(self.plugin.get_non_active_items(), [])
        self.plugin.logger.warning.assert_not_called()

    def test_message_item_without_read_only_database_is_reported(self):
        self.message_item(database_acl='rw')
        self.assertIn('database_acl: ro', self.plugin.logger.warning.call_args.args[0])

    def test_message_item_with_unknown_list_is_skipped(self):
        self.message_item(viess3e_message_type='alarm')
        self.assertFalse(self.plugin.message_history)

    def test_removed_message_item_is_forgotten(self):
        item = self.message_item()
        self.plugin.unparse_item(item)
        self.assertFalse(self.plugin.message_history)

    def test_device_clock_is_read_for_message_items(self):
        self.message_item()
        self.plugin.devices[ECU]['dids'][506] = None
        self.plugin._initial_item_read_done = False
        self.assertIn(506, self.plugin.build_read_plan()[ECU])
        self.assertNotIn(506, self.plugin.build_read_plan().get(ECU, []))

    def test_read_lists_reach_the_message_items(self):
        item = self.message_item()
        entry = {'State': {'ID': 128, 'Text': 'HeatPumpDefrost'}, 'DateTime': {'Timestamp': 0}}
        self.plugin.make_update_handler('ecu', ECU)(257, 'StatusDtcList', {'Count': 1, 'ListEntries': [entry]})
        self.assertTrue(item())

    def test_webif_update_calls_plugin(self):
        webif = WebInterface.__new__(WebInterface)
        webif.plugin = mock.Mock()
        webif.plugin.update_open3e.return_value = 'gestartet'
        self.assertEqual(json.loads(webif.update_open3e()), {'success': True, 'message': 'gestartet'})


class TestNameAccess(unittest.TestCase):
    """Zugriff auf Datenpunkte ueber den Klartextnamen."""

    def setUp(self):
        def get_did_as_int(name):
            if name == 'OutsideTemperatureSensor':
                return 274
            raise ValueError(name)

        self.client = client.Open3EClient()
        self.client.o3e = mock.Mock(get_did_as_int=get_did_as_int)

    def test_lookup_did(self):
        self.assertEqual(self.client.lookup_did('OutsideTemperatureSensor'), 274)
        self.assertIsNone(self.client.lookup_did('Unknown'))

    def test_read_dids_by_name_returns_none_for_unknown_names(self):
        with mock.patch.object(self.client, 'read_did', return_value=4.5) as read_did:
            result = self.client.read_dids_by_name(['OutsideTemperatureSensor', 'Unknown'])
        self.assertEqual(result, {'OutsideTemperatureSensor': 4.5, 'Unknown': None})
        read_did.assert_called_once_with(274)

    def test_lookup_did_without_connection(self):
        self.client.o3e = None
        self.assertIsNone(self.client.lookup_did('OutsideTemperatureSensor'))


class FakeGuard:
    """Bus-Waechter von open3e: gesperrt, solange ``held`` gesetzt ist."""

    held = False

    def blocked(self):
        return self.held

    def status(self):
        return {'state': 'hold'}


class TestBusGuard(unittest.TestCase):
    """Sperre des Bus-Waechters: nichts als Fehler melden, nichts verlieren."""

    def setUp(self):
        self.guard = FakeGuard()
        self.read = []
        self.hold_after = None

        def read_by_did(did, raw):
            if self.guard.held:
                raise client.BusGuardBlocked(self.guard.status())
            self.read.append(did)
            self.guard.held = did == self.hold_after
            return 1, 'Name', did

        self.client = client.Open3EClient()
        self.client.o3e = mock.Mock(guard=self.guard, readByDid=read_by_did)

        self.plugin = Viessmann3E.__new__(Viessmann3E)
        self.plugin.logger = mock.Mock()
        self.plugin.alive = True
        self.plugin._poll_lock = threading.Lock()
        self.plugin._bus_hold_logged = False
        self.plugin._deferred_reads = {}
        self.plugin.did_log_writer = mock.Mock()
        self.plugin.clients = {ECU: {'client': self.client, 'name': 'ecu'}}
        self.plugin.build_read_plan = mock.Mock(return_value={ECU: [1, 2, 3]})

    def test_nothing_is_planned_and_one_warning_while_held(self):
        self.guard.held = True
        self.plugin.poll_data()
        self.plugin.poll_data()
        self.plugin.build_read_plan.assert_not_called()
        self.plugin.logger.warning.assert_called_once()
        self.plugin.logger.error.assert_not_called()

    def test_interrupted_reads_are_caught_up_after_the_hold(self):
        self.hold_after = 1
        self.plugin.poll_data()
        self.assertEqual(self.read, [1])

        self.guard.held, self.hold_after = False, None
        self.plugin.build_read_plan.return_value = {}
        self.plugin.poll_data()
        self.assertEqual(sorted(self.read), [1, 1, 2, 3])
        self.plugin.logger.warning.assert_called_once()

    def test_read_and_write_do_not_log_errors_while_held(self):
        self.guard.held = True
        self.client.logger = mock.Mock()
        self.client.o3e.writeByDid.side_effect = client.BusGuardBlocked(self.guard.status())
        self.assertIsNone(self.client.read_did(1))
        self.assertFalse(self.client.write_did(1, 2))
        self.client.logger.error.assert_not_called()


class TestDeviceOffline(unittest.TestCase):
    """Stromloses Geraet: eine Warnung je Ausfall, danach alles nachlesen."""

    OTHER = 0x684

    def setUp(self):
        self.dead = {ECU: True, self.OTHER: False}
        self.read = {ECU: [], self.OTHER: []}
        self.stale = set()
        self.connections = []  # haelt die Objekte am Leben, damit id() eindeutig bleibt
        self.log = mock.Mock()
        patcher = mock.patch.multiple(client, O3Eclass=self.make_connection, apply_custom_dids=mock.Mock())
        patcher.start()
        self.addCleanup(patcher.stop)

        self.plugin = Viessmann3E.__new__(Viessmann3E)
        self.plugin.logger = self.log
        self.plugin.alive = True
        self.plugin._poll_lock = threading.Lock()
        self.plugin._bus_hold_logged = False
        self.plugin._deferred_reads = {}
        self.plugin.did_log_writer = mock.Mock()
        self.plugin.devices = {ECU: {'info': None}, self.OTHER: {'info': 'known'}}
        self.plugin.clients = {ecu: {'client': self.make_client(ecu), 'name': hex(ecu)} for ecu in self.dead}
        self.plugin.build_read_plan = mock.Mock(return_value={ECU: [1, 2, 3, 4, 5], self.OTHER: [7]})

    def make_connection(self, can, dev, ecutx):
        """Verbindung, die nach einem Ausfall des Geraets unbrauchbar bleibt."""
        ecu = ecutx
        connection = mock.Mock(guard=None)

        def read_by_did(did, raw):
            self.read[ecu].append(did)
            if self.dead[ecu] is True:
                self.stale.add(id(connection))
            if id(connection) in self.stale or self.dead[ecu] == did:
                return 'Did not receive response in time. (timeout=3.000 sec)', f'ERR/{hex(ecu)}.{did}', did
            return 'value', 'Name', did

        connection.readByDid = read_by_did
        self.connections.append(connection)
        return connection

    def make_client(self, ecu):
        reader = client.Open3EClient(e3_address=ecu, logger=self.log)
        reader.connect()
        return reader

    def test_one_warning_and_one_probe_per_cycle(self):
        for _ in range(4):
            self.plugin.poll_data()
        self.assertEqual(len(self.read[ECU]), 3 + 3)
        self.assertEqual(self.read[ECU][3:], [256] * 3)
        self.log.warning.assert_called_once()
        self.log.error.assert_not_called()

    def test_other_device_is_still_read(self):
        self.plugin.poll_data()
        self.plugin.poll_data()
        self.assertEqual(self.read[self.OTHER], [7, 7])

    def test_everything_is_read_again_after_the_outage(self):
        self.plugin.poll_data()
        self.plugin.build_read_plan.return_value = {}
        self.plugin.poll_data()
        self.dead[ECU] = False
        self.read[ECU].clear()
        self.plugin.poll_data()
        self.assertEqual(sorted(self.read[ECU]), [1, 2, 3, 4, 5, 256])
        self.assertEqual(self.plugin.devices[ECU]['info'], 'value')
        self.assertEqual(self.plugin._deferred_reads, {})
        self.log.error.assert_not_called()

    def test_replaced_connections_are_closed(self):
        for _ in range(3):
            self.plugin.poll_data()
        current = {id(entry['client'].o3e) for entry in self.plugin.clients.values()}
        self.assertEqual(len(self.connections), 2 + 2)
        for connection in self.connections:
            self.assertEqual(connection.close.called, id(connection) not in current)

    def test_missing_can_interface_during_the_outage_stays_quiet(self):
        self.plugin.poll_data()
        with mock.patch.object(client, 'O3Eclass', side_effect=OSError('No such device')):
            self.plugin.poll_data()
            self.plugin.poll_data()
        self.log.error.assert_not_called()
        self.dead[ECU] = False
        self.plugin.poll_data()
        self.assertEqual(self.plugin._deferred_reads, {})
        self.assertFalse(self.plugin.clients[ECU]['client'].offline)

    def test_second_outage_is_reported_again(self):
        for state in (True, False, True):
            self.dead[ECU] = state
            self.plugin.poll_data()
        self.assertEqual(self.log.warning.call_count, 2)

    def test_single_timeout_stays_an_error(self):
        self.dead[ECU] = 2
        self.plugin.poll_data()
        self.assertEqual(self.read[ECU], [1, 2, 3, 4, 5])
        self.log.error.assert_called_once()
        self.assertIn('DID 2', self.log.error.call_args.args[0])
        self.log.warning.assert_not_called()

    def test_read_all_is_skipped_while_offline(self):
        self.plugin.poll_data()
        self.plugin.poll_all_data(ECU)
        self.plugin.clients[ECU]['client'].o3e.readAll.assert_not_called()


class TestReload(unittest.TestCase):
    """SmartHomeNG importiert beim Neuladen des Plugins alle Module neu, nicht nur __init__.py."""

    PACKAGE = Viessmann3E.__module__

    def _modules(self) -> dict:
        """Geladene Module des Plugins ohne die Tests."""
        prefix = f'{self.PACKAGE}.'
        return {
            name: module
            for name, module in sys.modules.items()
            if name == self.PACKAGE or (name.startswith(prefix) and not name.startswith(f'{prefix}tests'))
        }

    def _restore(self, modules: dict):
        """Die anderen Tests arbeiten mit den zuerst geladenen Modulen weiter."""
        for name in [name for name in sys.modules if name == self.PACKAGE or name.startswith(f'{self.PACKAGE}.')]:
            del sys.modules[name]
        sys.modules.update(modules)
        parent, _, name = self.PACKAGE.rpartition('.')
        setattr(sys.modules[parent], name, modules[self.PACKAGE])

    def setUp(self):
        self.addCleanup(self._restore, {n: m for n, m in sys.modules.items() if n.startswith(self.PACKAGE)})

    def test_open3e_updated_before_the_reload_still_needs_a_restart(self):
        loaded = client.LOADED_VERSION
        with mock.patch('importlib.metadata.version', return_value='99.0.0'):
            self.assertTrue(Plugins._reimport_modules(Plugins.__new__(Plugins), self.PACKAGE, self.PACKAGE))
            reloaded = sys.modules[f'{self.PACKAGE}.client']
            self.assertIsNot(reloaded, client)
            self.assertEqual(reloaded.open3e_installed_version(), '99.0.0')
            self.assertEqual(reloaded.LOADED_VERSION, loaded)
            self.assertTrue(reloaded.open3e_restart_required())

    def test_all_modules_are_imported_anew(self):
        before = self._modules()
        self.assertIn(f'{self.PACKAGE}.client', before)
        self.assertIn(f'{self.PACKAGE}.scanner', before)

        self.assertTrue(Plugins._reimport_modules(Plugins.__new__(Plugins), self.PACKAGE, self.PACKAGE))

        after = self._modules()
        self.assertEqual(set(after), set(before))
        for name, module in after.items():
            self.assertIsNot(module, before[name], name)
        self.assertIs(after[self.PACKAGE].client_module, after[f'{self.PACKAGE}.client'])


class TestScanBackup(unittest.TestCase):
    """Ein neuer Scan legt die Dateien des vorherigen ab, statt sie zu ueberschreiben."""

    CREATED = datetime.datetime(2026, 12, 24, 11, 14, 59)
    OLD = {
        'devices.json': '{}',
        'Open3Edatapoints_680.py': 'alt',
        'virtdata_680.txt': 'alt',
        'scan_open3e_version.txt': '0.10.0',
    }

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.backup = self.dir / scanner.BACKUP_DIR / '2026-12-24_111459'
        self.scanner = scanner.Open3EScanner(logger=mock.Mock())
        self.found = {ECU: [(256, 1, b'\x01')]}
        for name, value in (
            ('run_discovery', lambda *args, **kwargs: [scanner.EcuInfo(tx=ECU, devprop='HPMU')]),
            ('run_did_scans', lambda *args, **kwargs: self.found),
        ):
            patcher = mock.patch.object(self.scanner, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(scanner, 'SharedCanContext', mock.MagicMock())
        patcher.start()
        self.addCleanup(patcher.stop)

    def _write_old_files(self):
        for name, text in self.OLD.items():
            path = self.dir / name
            path.write_text(text, encoding='utf-8')
            os.utime(path, (self.CREATED.timestamp(),) * 2)
        (self.dir / 'energy_totals.json').write_text('{}', encoding='utf-8')

    def test_old_files_are_kept_under_their_date(self):
        self._write_old_files()
        self.assertTrue(self.scanner.depict_system(self.dir))
        self.assertEqual({p.name: p.read_text(encoding='utf-8') for p in self.backup.iterdir()}, self.OLD)
        self.assertEqual((self.backup / 'devices.json').stat().st_mtime, self.CREATED.timestamp())
        self.assertIn('256', (self.dir / 'Open3Edatapoints_680.py').read_text(encoding='utf-8'))

    def test_first_scan_needs_no_backup(self):
        self.assertTrue(self.scanner.depict_system(self.dir))
        self.assertFalse((self.dir / scanner.BACKUP_DIR).exists())

    def test_scan_without_result_changes_nothing(self):
        self._write_old_files()
        self.found = {}
        self.assertFalse(self.scanner.depict_system(self.dir))
        self.assertFalse((self.dir / scanner.BACKUP_DIR).exists())
        self.assertEqual((self.dir / 'Open3Edatapoints_680.py').read_text(encoding='utf-8'), 'alt')

    def test_nothing_is_overwritten_if_the_backup_fails(self):
        self._write_old_files()
        with mock.patch('shutil.copy2', side_effect=OSError('voll')):
            self.assertFalse(self.scanner.depict_system(self.dir))
        for name, text in self.OLD.items():
            self.assertEqual((self.dir / name).read_text(encoding='utf-8'), text)
        self.assertFalse(self.backup.exists())
        self.scanner.logger.error.assert_called_once()


class TestStopWhileReading(unittest.TestCase):
    """Stoppen waehrend eines Lesezugriffs."""

    def test_reading_ends_and_remaining_dids_are_kept(self):
        reader = client.Open3EClient()
        reader.o3e = mock.Mock(guard=None)
        running = [True]
        with mock.patch.object(reader, 'read_did', side_effect=lambda did: running.clear()) as read_did:
            self.assertFalse(reader.read_dids([1, 2, 3], lambda: bool(running)))
        read_did.assert_called_once_with(1)

    def test_connections_are_closed_only_after_the_running_read(self):
        plugin = Viessmann3E.__new__(Viessmann3E)
        plugin.logger = mock.Mock()
        plugin.translate = mock.Mock()
        plugin._lifecycle_lock = threading.Lock()
        plugin._poll_lock = threading.Lock()
        plugin._stop_count = 0
        plugin._pause_item = None
        plugin.canport = 'can0'
        plugin.did_log_writer = mock.Mock()
        plugin.message_history = mock.Mock()
        plugin.energy_totalizer = None
        plugin.scheduler_remove_all = mock.Mock()
        order = []
        plugin.disconnect_from_devices = lambda: order.append('disconnect')

        plugin._poll_lock.acquire()

        def finish_read():
            order.append('read done')
            plugin._poll_lock.release()

        timer = threading.Timer(0.2, finish_read)
        timer.start()
        plugin.stop()
        timer.join()
        self.assertEqual(order, ['read done', 'disconnect'])
        self.assertFalse(plugin._poll_lock.locked())


class TestBackgroundScan(unittest.TestCase):
    """Geraetescan ohne den Aufrufer zu blockieren."""

    def setUp(self):
        self.plugin = Viessmann3E.__new__(Viessmann3E)
        self.plugin.logger = mock.Mock()
        self.plugin._scan_lock = threading.Lock()
        self.plugin._scan_attempts = 0
        self.plugin._stop_count = 0
        self.plugin._save_scanned_version = mock.Mock()
        self.plugin.get_fullname = lambda: 'viessmann'
        self.plugin.load_config = mock.Mock(return_value={})
        self.plugin.check_non_active_items = mock.Mock()
        self.plugin.run = mock.Mock()
        self.plugin.stop = mock.Mock(side_effect=self._count_stop)
        self.scanner = mock.Mock()
        self.plugin._get_scanner = mock.Mock(return_value=self.scanner)

    def _count_stop(self):
        self.plugin._stop_count += 1

    def test_start_scan_returns_while_the_scan_is_running(self):
        release = threading.Event()
        self.scanner.depict_system.side_effect = lambda _: release.wait(5)
        self.plugin.config_data_path = 'dir'
        self.assertIn('gestartet', self.plugin.start_scan())
        self.assertIn('bereits', self.plugin.start_scan())
        release.set()
        for thread in threading.enumerate():
            if thread.name == 'viessmann-scan':
                thread.join(5)
        self.scanner.depict_system.assert_called_once()
        self.plugin.run.assert_called_once_with()

    def test_plugin_is_not_restarted_if_stopped_during_the_scan(self):
        self.scanner.depict_system.side_effect = lambda _: self.plugin.stop()
        self.plugin.depict_system('dir')
        self.plugin.run.assert_not_called()

    def test_held_bus_aborts_the_scan_without_an_error(self):
        self.scanner.depict_system.side_effect = client.BusGuardBlocked({'state': 'hold'})
        self.plugin.depict_system('dir')
        self.plugin.logger.error.assert_not_called()
        self.plugin.load_config.assert_not_called()
        self.plugin.run.assert_called_once_with()


class TestScannerBusGuard(unittest.TestCase):
    """Die Sperre darf nicht als fehlende DID im Scan verschwinden."""

    def test_guard_error_leaves_the_did_scan(self):
        udsoncan = types.ModuleType('udsoncan')
        udsoncan.Request = mock.Mock()
        udsoncan.exceptions = types.SimpleNamespace(
            NegativeResponseException=type('Negative', (Exception,), {}),
            TimeoutException=type('Timeout', (Exception,), {}),
        )
        uds_client = mock.MagicMock()
        uds_client.return_value.__enter__.return_value.send_request.side_effect = client.BusGuardBlocked({})
        probe = scanner.Open3EScanner(logger=mock.Mock())
        probe._connection = mock.Mock()
        names = {'udsoncan': udsoncan, 'UdsClient': uds_client, 'ReadDataByIdentifier': None}
        with (
            mock.patch.dict(vars(scanner), names),
            mock.patch.object(scanner, 'make_client_config'),
            self.assertRaises(client.BusGuardBlocked),
        ):
            probe.run_did_scans([scanner.EcuInfo(tx=ECU, devprop='x')], None, 256, 260, workers=1)


class TestStopBusGuard(unittest.TestCase):
    """Beim Stoppen bleibt kein Thread des Bus-Waechters zurueck."""

    def test_guard_of_the_channel_is_stopped_and_forgotten(self):
        guard = mock.Mock()
        module = types.ModuleType('open3e.Open3EbusGuard')
        module._guards = {'can0': guard}
        with mock.patch.object(client, 'Open3EbusGuard', module):
            client.stop_bus_guard('can0')
            client.stop_bus_guard('can0')
        guard.stop.assert_called_once_with()
        self.assertEqual(module._guards, {})


class TestOpen3eVersion(unittest.TestCase):
    """Update-Pruefung und die Anforderung in requirements.txt."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.requirements = Path(tmp.name) / 'requirements.txt'
        self.requirements.write_bytes(client.REQUIREMENTS_FILE.read_bytes())
        patcher = mock.patch.object(client, 'REQUIREMENTS_FILE', self.requirements)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.plugin = Viessmann3E.__new__(Viessmann3E)
        self.plugin.logger = mock.Mock()

    def test_shipped_requirement_names_a_release(self):
        self.assertNotEqual(client.open3e_required_version(), 'unknown')

    def test_only_the_tag_of_the_requirement_is_replaced(self):
        before = self.requirements.read_bytes()
        old = client.open3e_required_version()
        client.set_open3e_required_version('99.1.2')
        self.assertEqual(self.requirements.read_bytes(), before.replace(f'@v{old}'.encode(), b'@v99.1.2'))
        self.assertEqual(client.open3e_required_version(), '99.1.2')
        self.assertTrue(client.open3e_restart_required())

    def test_other_requirements_are_left_alone(self):
        other = b'other @ git+https://example.org/other.git@v1.0\npackaging>=23\n'
        self.requirements.write_bytes(other + self.requirements.read_bytes())
        client.set_open3e_required_version('99.0')
        self.assertTrue(self.requirements.read_bytes().startswith(other))
        self.assertEqual(client.open3e_required_version(), '99.0')

    def test_file_without_release_tag_is_not_changed(self):
        self.requirements.write_text('open3e\n', encoding='utf-8')
        with self.assertRaises(ValueError):
            client.set_open3e_required_version('99.0')
        self.assertEqual(self.requirements.read_text(encoding='utf-8'), 'open3e\n')

    def test_update_enters_the_newer_release(self):
        with mock.patch('plugins.priv_viessmann3e.open3e_latest_release', return_value='99.0'):
            self.assertIn('neu starten', self.plugin.update_open3e())
            self.assertEqual(client.open3e_required_version(), '99.0')
            self.assertIn('Kein neueres', self.plugin.update_open3e())

    def test_update_without_access_to_the_releases_changes_nothing(self):
        before = self.requirements.read_bytes()
        with mock.patch('plugins.priv_viessmann3e.open3e_latest_release', return_value='unknown'):
            self.plugin.update_open3e()
        self.assertEqual(self.requirements.read_bytes(), before)

    def test_highest_release_tag_is_the_latest_release(self):
        tags = 'a\trefs/tags/v0.9.1\nb\trefs/tags/v0.10.0\nc\trefs/tags/v0.9.0\nd\trefs/tags/test\n'
        result = mock.Mock(returncode=0, stdout=tags)
        with mock.patch.object(client.subprocess, 'run', return_value=result):
            self.assertEqual(client.open3e_latest_release(), '0.10.0')

    def test_unreachable_repository_offers_no_update(self):
        with mock.patch.object(client.subprocess, 'run', side_effect=OSError('offline')):
            self.assertEqual(client.open3e_latest_release(), 'unknown')
        self.assertFalse(client.open3e_update_available('0.9.0', 'unknown'))

    def test_update_is_offered_only_for_older_versions(self):
        self.assertTrue(client.open3e_update_available('0.9.0', '0.10.0'))
        self.assertFalse(client.open3e_update_available('0.10.0', '0.10.0'))


class TestRescanAfterVersionChange(unittest.TestCase):
    """Nach einem Wechsel der open3e-Version wird vor dem Verbinden gescannt."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.plugin = Viessmann3E.__new__(Viessmann3E)
        self.plugin.logger = mock.Mock()
        self.plugin.config_data_path = Path(tmp.name)
        self.plugin._scanned_version = self.plugin._load_scanned_version()
        self.plugin._lifecycle_lock = threading.Lock()
        self.plugin._scan_attempts = 0
        self.plugin._scan_lock = threading.Lock()
        self.plugin._stop_count = 0
        self.plugin._pause_item = None
        self.plugin.devices = {ECU: {}}
        self.plugin.shtime = mock.Mock(now=datetime.datetime.now)
        self.plugin.translate = mock.Mock()
        self.plugin.get_fullname = lambda: 'viessmann'
        self.plugin.did_log_writer = mock.Mock()
        self.plugin.message_history = mock.Mock()
        for name in (
            '_setup_open3e_update_check',
            'scheduler_add',
            'connect_to_devices',
            'interview_all_ecus',
            'setup_scheduler',
            'poll_data',
            'check_non_active_items',
        ):
            setattr(self.plugin, name, mock.Mock())
        self.plugin.load_config = mock.Mock(return_value={ECU: {}})
        self.scanner = mock.Mock()
        self.plugin._get_scanner = mock.Mock(return_value=self.scanner)
        self.plugin.stop = mock.Mock()

    def test_scan_is_scheduled_instead_of_connecting(self):
        self.plugin.run()
        self.plugin.scheduler_add.assert_called_once()
        self.plugin.connect_to_devices.assert_not_called()

    def test_successful_scan_stores_the_version_and_connects(self):
        self.scanner.depict_system.return_value = True
        self.plugin.depict_system(self.plugin.config_data_path)
        self.assertEqual(self.plugin._load_scanned_version(), client.LOADED_VERSION)
        self.plugin.connect_to_devices.assert_called_once_with()
        self.plugin.scheduler_add.assert_not_called()

    def test_failing_scans_are_limited_and_the_old_data_is_used(self):
        self.scanner.depict_system.return_value = False
        for _ in range(Viessmann3E.SCAN_MAX_ATTEMPTS):
            self.plugin.depict_system(self.plugin.config_data_path)
        self.assertEqual(self.plugin.scheduler_add.call_count, Viessmann3E.SCAN_MAX_ATTEMPTS - 1)
        self.plugin.connect_to_devices.assert_called_once_with()
        self.assertEqual(self.plugin._load_scanned_version(), 'unknown')


class TestWebIfData(unittest.TestCase):
    """Datenabruf der Webseite."""

    def setUp(self):
        self.webif = WebInterface.__new__(WebInterface)
        self.webif.plugin = mock.Mock()
        self.webif.plugin.get_active_items.return_value = []
        data = {268: {'value': 21.5}, 401: {'value': {'PowerState': 1}}, 2320: {'value': False}, 5: {'value': None}}
        self.webif.plugin.clients = {ECU: {'client': mock.Mock(data=data)}}

    def test_last_values_of_all_read_dids_are_delivered(self):
        response = json.loads(self.webif.get_data_html('items_info'))
        self.assertEqual(
            response['dids'],
            {
                f'val_{ECU}_268': 21.5,
                f'val_{ECU}_401': '{"PowerState": 1}',
                f'val_{ECU}_2320': 'false',
                f'val_{ECU}_5': '-',
            },
        )

    def test_unknown_dataset_is_empty(self):
        self.assertEqual(json.loads(self.webif.get_data_html('log_info')), {})
