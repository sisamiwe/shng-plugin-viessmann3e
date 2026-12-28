"""Meldungs-Items: Historie mit Gerätezeit in der Datenbank."""

import datetime
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from plugins.priv_viessmann3e.message_history import SETTLE_MS, MessageHistory

ECU = 0x680
START = datetime.datetime(2026, 12, 28, 10, 0, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=1)))
SKEW = 140  # so viele Sekunden geht die Uhr des Geräts vor
ACTIVE, HISTORY = 257, 258
INFO_ACTIVE, INFO_HISTORY = 259, 260
DEFROST = 'HeatPumpDefrost'
PREP = 'HeatPumpPrepDefrost'
HEATING = 'HeatPumpHeatingActive'
INFO = 'InverterFieldWeakeningSpeedDropProtection'


class Clock:
    def __init__(self):
        self.time = START

    def __call__(self):
        return self.time

    def advance(self, seconds):
        self.time += datetime.timedelta(seconds=seconds)

    @property
    def ms(self):
        return int(self.time.timestamp() * 1000)


class FakeDatabase:
    """Die Funktionen des Datenbank-Plugins, die eine Zeile je (Item, Zeit) führen."""

    def __init__(self):
        self.rows = {}  # item_id -> {time: (duration, value)}
        self.last = {}
        self.ids = {}
        self.fail = False

    def id(self, item):
        return self.ids.setdefault(item.property.path, len(self.ids) + 1)

    def readLog(self, item_id, time):
        return [time] if time in self.rows.get(item_id, {}) else []

    def insertLog(self, item_id, time, duration=0, val=None, it=None, changed=None):
        if self.fail:
            raise OSError('keine Verbindung')
        assert time not in self.rows.setdefault(item_id, {}), 'doppelte Zeile'
        self.rows[item_id][time] = (duration, val)

    def updateLog(self, item_id, time, duration=0, val=None, it=None, changed=None):
        if self.fail:
            raise OSError('keine Verbindung')
        assert time in self.rows.get(item_id, {}), 'Zeile fehlt'
        self.rows[item_id][time] = (duration, val)

    def updateItem(self, item_id, time, duration=0, val=None, it=None, changed=None):
        self.last[item_id] = (time, val)


class Item:
    def __init__(self, name, database):
        self.property = types.SimpleNamespace(path=f'meldungen.{name}')
        self.dbplugin = database
        self.value = False

    def __call__(self, value=None, caller=None):
        if value is None:
            return self.value
        self.value = value


class HistoryCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.clock = Clock()
        self.db = FakeDatabase()
        self.items = {}
        self.history = self.create()

    def create(self, *names, category='Status'):
        history = MessageHistory(self.path, mock.Mock(), self.clock, 'viessmann3e')
        for name in names or (DEFROST, PREP, HEATING):
            self.items[name] = Item(name, self.db)
            history.register(self.items[name], ECU, category, name)
        return history

    def read_clock(self, skew=SKEW):
        # zur halben Sekunde gelesen, trifft die Annahme über die abgeschnittenen Sekunden genau
        self.clock.advance(0.5)
        device = self.clock.time + datetime.timedelta(seconds=skew)
        self.history.handle_did_update(506, device.strftime('%H:%M:%S'), ECU)
        self.clock.advance(-0.5)

    def entry(self, name, seconds):
        """Eintrag, der ``seconds`` nach START (Serverzeit) begonnen hat, mit der Zeit des Geräts."""
        stamp = START + datetime.timedelta(seconds=seconds + SKEW)
        return {
            'State': {'ID': sum(map(ord, name)), 'Text': name},
            'DateTime': {'DateTime': str(stamp), 'Timestamp': int(stamp.timestamp() * 1000)},
            'Unknown': '0100',
        }

    def read(self, did, *entries):
        self.history.handle_did_update(did, {'Count': len(entries), 'ListEntries': list(entries)}, ECU)

    def wait(self, seconds):
        self.clock.advance(seconds)
        self.history.flush()

    def periods(self, name):
        """(Beginn in s nach START, Dauer in s oder None, Wert), wie sie in der Datenbank stehen."""
        start = int(START.timestamp() * 1000)
        rows = self.db.rows.get(self.db.ids.get(f'meldungen.{name}'), {})
        return [
            (round((time - start) / 1000), None if duration is None else round(duration / 1000), value)
            for time, (duration, value) in sorted(rows.items())
        ]

    def baseline(self, *entries):
        self.read_clock()
        self.read(ACTIVE, *entries)
        self.history.flush()


class TestClock(HistoryCase):
    def test_nothing_is_written_without_the_device_time_but_items_follow(self):
        self.read(ACTIVE, self.entry(DEFROST, -5))
        self.wait(SETTLE_MS / 1000)
        self.assertEqual(self.db.rows, {})
        self.assertTrue(self.items[DEFROST]())

    def test_start_is_the_device_time_corrected_by_its_clock(self):
        self.baseline()
        self.clock.advance(30)
        self.read(ACTIVE, self.entry(DEFROST, 20))
        self.wait(SETTLE_MS / 1000)
        self.assertEqual(self.periods(DEFROST), [(0, 20, False), (20, None, True)])

    def test_offset_survives_midnight_and_ignores_jitter(self):
        self.clock.time = START.replace(hour=23, minute=59, second=0)
        self.read_clock(140)
        offset = self.history._offsets[ECU]
        self.assertAlmostEqual(offset, -140_000, delta=1000)
        self.clock.advance(1)
        self.read_clock(141)
        self.assertEqual(self.history._offsets[ECU], offset)
        self.read_clock(200)
        self.assertAlmostEqual(self.history._offsets[ECU], -200_000, delta=1000)


class TestPeriods(HistoryCase):
    def test_first_read_writes_the_current_state_without_waiting(self):
        self.baseline(self.entry(HEATING, -3600))
        self.assertEqual(self.periods(HEATING), [(0, None, True)])
        self.assertEqual(self.periods(DEFROST), [(0, None, False)])

    def test_changes_wait_until_both_lists_have_been_read(self):
        self.baseline()
        self.clock.advance(30)
        self.read(ACTIVE, self.entry(DEFROST, 25))
        self.wait(SETTLE_MS / 1000 - 30)
        self.assertEqual(self.periods(DEFROST), [(0, None, False)])

    def test_end_of_a_message_is_the_read_that_no_longer_shows_it(self):
        self.items.clear()
        self.history = self.create(INFO, category='Info')
        self.read_clock()
        self.read(INFO_ACTIVE)
        self.history.flush()
        self.clock.advance(60)
        self.read(INFO_ACTIVE, self.entry(INFO, 50))
        self.clock.advance(60)
        self.read(INFO_ACTIVE)
        self.wait(SETTLE_MS / 1000)
        self.assertEqual(self.periods(INFO), [(0, 50, False), (50, 70, True), (120, None, False)])

    def test_successor_of_a_group_ends_the_state_at_its_own_start(self):
        self.baseline(self.entry(HEATING, -60))
        self.clock.advance(60)
        self.read(ACTIVE, self.entry(DEFROST, 47))
        self.wait(SETTLE_MS / 1000)
        self.assertEqual(self.periods(HEATING), [(0, 47, True), (47, None, False)])
        self.assertEqual(self.periods(DEFROST), [(0, 47, False), (47, None, True)])

    def test_short_states_from_the_history_keep_their_own_times(self):
        """Ende eines Abtauens: die Historie zeigt Wechsel, die keine Aktiv-Liste je gesehen hat."""
        self.baseline()
        self.clock.advance(60)
        self.read(
            HISTORY,
            self.entry(HEATING, 29),
            self.entry(DEFROST, 28),
            self.entry(PREP, 23),
            self.entry(DEFROST, 22),
            self.entry(PREP, 19),
            self.entry(DEFROST, 18),
            self.entry(PREP, 15),
        )
        self.read(ACTIVE, self.entry(HEATING, 29))
        self.wait(SETTLE_MS / 1000)
        self.assertEqual(
            self.periods(PREP),
            [
                (0, 15, False),
                (15, 3, True),
                (18, 1, False),
                (19, 3, True),
                (22, 1, False),
                (23, 5, True),
                (28, None, False),
            ],
        )
        self.assertEqual(self.periods(HEATING), [(0, 29, False), (29, None, True)])

    def test_message_only_in_the_history_is_entered_for_one_second(self):
        self.items.clear()
        self.history = self.create(INFO, category='Info')
        self.read_clock()
        self.read(INFO_ACTIVE)
        self.history.flush()
        self.clock.advance(60)
        self.read(INFO_ACTIVE)
        self.read(INFO_HISTORY, self.entry(INFO, 30))
        self.wait(SETTLE_MS / 1000)
        self.assertEqual(self.periods(INFO), [(0, 30, False), (30, 1, True), (31, None, False)])
        self.assertFalse(self.items[INFO]())

    def test_reading_the_same_entries_again_adds_nothing(self):
        self.baseline()
        for _ in range(3):
            self.clock.advance(30)
            self.read(ACTIVE, self.entry(DEFROST, 20))
            self.read(HISTORY, self.entry(DEFROST, 20), self.entry(PREP, 10))
            self.wait(SETTLE_MS / 1000)
        self.assertEqual(self.periods(DEFROST), [(0, 20, False), (20, None, True)])
        self.assertEqual(self.periods(PREP), [(0, 10, False), (10, 10, True), (20, None, False)])

    def test_stop_writes_what_is_still_waiting(self):
        self.baseline()
        self.clock.advance(30)
        self.read(ACTIVE, self.entry(DEFROST, 20))
        self.history.flush(final=True)
        self.assertEqual(self.periods(DEFROST), [(0, 20, False), (20, None, True)])


class TestRecovery(HistoryCase):
    def test_restart_closes_the_open_row_and_ignores_older_entries(self):
        self.baseline(self.entry(HEATING, -60))
        self.clock.advance(600)
        self.history = self.create()
        self.read_clock()
        self.read(HISTORY, self.entry(DEFROST, -300))
        self.read(ACTIVE, self.entry(DEFROST, 500))
        self.wait(SETTLE_MS / 1000)
        self.assertEqual(self.periods(DEFROST), [(0, 500, False), (500, None, True)])
        self.assertEqual(self.periods(HEATING), [(0, 500, True), (500, None, False)])

    def test_restart_reopens_the_row_the_database_has_closed(self):
        self.baseline(self.entry(HEATING, -60))
        item_id = self.db.ids[f'meldungen.{HEATING}']
        start = next(iter(self.db.rows[item_id]))
        self.db.rows[item_id][start] = (5000, True)  # so schließt das Datenbank-Plugin beim Start
        self.history = self.create()
        self.wait(30)
        self.assertEqual(self.periods(HEATING), [(0, None, True)])

    def test_failed_write_is_repeated_without_a_second_row(self):
        self.baseline()
        self.clock.advance(30)
        self.read(ACTIVE, self.entry(DEFROST, 20))
        self.db.fail = True
        self.wait(SETTLE_MS / 1000)
        self.assertEqual(self.periods(DEFROST), [(0, None, False)])
        self.db.fail = False
        self.wait(30)
        self.assertEqual(self.periods(DEFROST), [(0, 20, False), (20, None, True)])

    def test_item_without_database_is_reported_once(self):
        self.items[DEFROST].dbplugin = None
        self.baseline()
        self.history.flush()
        warnings = [call for call in self.history.logger.warning.call_args_list if DEFROST in call.args[0]]
        self.assertEqual(len(warnings), 1)


if __name__ == '__main__':
    unittest.main()
