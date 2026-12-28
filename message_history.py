"""Meldungen mit der Zeit des Geräts in die Datenbank schreiben.

Ein Item je Meldung (Attribut ``viess3e_message``) zeigt, ob die Meldung anliegt. Seine Historie schreibt nicht das
Datenbank-Plugin (``database_acl: ro``), sondern dieses Modul: Beginn und Ende tragen die Zeit des Geräts, um den
Versatz seiner Uhr korrigiert.

Quellen sind die Listen der aktiven Meldungen und die Historien-Listen. Beide kommen zu verschiedenen Zeiten,
deshalb wartet jeder Wechsel ``SETTLE_MS``, bevor er in zeitlicher Reihenfolge geschrieben wird.
"""

from __future__ import annotations

import datetime
import json
import os
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Dict, List, Set, Tuple

from .did_log_writer import DidLogWriter

CLOCK_DID: int = 506  # Uhrzeit des Geräts als 'HH:MM:SS'
CLOCK_READ_CYCLE: int = 600
CLOCK_TOLERANCE_MS: int = 2000  # erst ab dieser Abweichung gilt ein neuer Versatz
SETTLE_MS: int = 150_000  # länger als zwei Lesezyklen der Listen
TRANSIENT_MS: int = 1000  # Dauer einer Meldung, die nur in der Historie steht
SEEN_LIMIT: int = 1000

CATEGORIES: Tuple[str, ...] = tuple(category for _, _, category in DidLogWriter.DID_PAIRS)

# Zustände, von denen immer nur einer anliegt: der Beginn des einen beendet die anderen
EXCLUSIVE_GROUPS: Tuple[frozenset, ...] = (
    frozenset(
        {
            'HeatPumpOff',
            'HeatPumpPreRun',
            'HeatPumpHeatingActive',
            'HeatPumpPostRun',
            'HeatPumpPrepDefrost',
            'HeatPumpDefrost',
        }
    ),
    frozenset(
        {
            'FourThreeWayValveIdlePosition',
            'FourThreeWayValveDomesticHotWaterPosition',
            'FourThreeWayValveInternalBufferPosition',
            'FourThreeWayValveDefrostPosition',
        }
    ),
)

Event = Tuple[int, bool]  # (Zeit in ms, Meldung liegt an)
Source = Tuple[int, str]  # (ECU, Kategorie)


class _Message:
    """Ein Item mit seiner zuletzt geschriebenen Zeile und den noch wartenden Wechseln."""

    def __init__(self, item: Any, source: Source, name: str, row: Event | None) -> None:
        self.item = item
        self.source = source
        self.name = name
        self.row = row
        self.pending: Set[Event] = set()
        # das Datenbank-Plugin schließt beim Start offene Zeilen, die eigene wird wieder geöffnet
        self.reopen = row is not None

    def floor(self) -> int | None:
        """Zeit, ab der neue Wechsel gelten; None, solange der Anfangsstand fehlt."""
        if self.row is not None:
            return self.row[0]
        return min(self.pending)[0] if self.pending else None

    def state(self) -> bool | None:
        """Stand nach allen wartenden Wechseln."""
        if self.pending:
            return max(self.pending)[1]
        return None if self.row is None else self.row[1]

    def add(self, time_ms: int, on: bool) -> None:
        """Merkt einen Wechsel vor, wenn er nach dem bereits Geschriebenen liegt."""
        floor = self.floor()
        if floor is not None and time_ms > floor:
            self.pending.add((time_ms, on))


class MessageHistory:
    """Führt die Meldungs-Items und schreibt ihre Historie mit Gerätezeit."""

    def __init__(self, config_data_path: Path, logger: Any, now: Callable[[], datetime.datetime], caller: str) -> None:
        """Initialisiert die Verwaltung.

        Args:
            config_data_path: Datenverzeichnis des Plugins (für den Stand der geschriebenen Zeilen).
            logger: Logger des Plugins.
            now: Liefert die aktuelle Zeit des Servers.
            caller: Caller, mit dem die Item-Werte gesetzt werden.
        """
        self.logger = logger
        self._now = now
        self._caller = caller
        self._state_path = Path(config_data_path) / 'message_history.json'
        self._state: Dict[str, List[Any]] = self._load_state()
        self._messages: Dict[str, _Message] = {}
        self._offsets: Dict[int, int] = {}  # ECU -> Serverzeit minus Gerätezeit in ms
        self._clock_next: Dict[int, float] = {}
        self._seen: 'OrderedDict[Tuple[Any, ...], None]' = OrderedDict()
        self._active: Dict[Source, Tuple[int, Set[str]]] = {}  # letzte Aktiv-Liste: (Lesezeit, Namen)
        self._no_database: Set[str] = set()
        self._lock = threading.Lock()  # Items, Wechsel, Versatz
        self._flush_lock = threading.Lock()  # nur ein Schreiber

    # -------------------------------------------------------------------------
    # Items
    # -------------------------------------------------------------------------

    def register(self, item: Any, ecu: int, category: str, name: str) -> None:
        """Nimmt ein Meldungs-Item auf."""
        path = item.property.path
        saved = self._state.get(path)
        row = (int(saved[0]), bool(saved[1])) if saved else None
        with self._lock:
            self._messages[path] = _Message(item, (ecu, category), name, row)

    def unregister(self, item: Any) -> None:
        """Entfernt ein Item."""
        with self._lock:
            self._messages.pop(item.property.path, None)

    def __bool__(self) -> bool:
        return bool(self._messages)

    def sources(self) -> Set[Source]:
        """Liefert die (ECU, Kategorie), für die es Items gibt."""
        with self._lock:
            return {message.source for message in self._messages.values()}

    def clock_reads(self, now: float, force: bool) -> List[int]:
        """Liefert die ECUs, deren Uhr jetzt gelesen werden soll, und plant die nächste Abfrage.

        Args:
            now: Aktueller Zeitstempel in Sekunden.
            force: True liest unabhängig vom Zyklus (Start).
        """
        due = [ecu for ecu in {ecu for ecu, _ in self.sources()} if force or self._clock_next.get(ecu, 0.0) <= now]
        for ecu in due:
            self._clock_next[ecu] = now + CLOCK_READ_CYCLE
        return due

    # -------------------------------------------------------------------------
    # Daten vom Gerät
    # -------------------------------------------------------------------------

    def handle_did_update(self, did_id: int, value: Any, ecu: int) -> None:
        """Verarbeitet einen gelesenen Wert: Uhrzeit, Aktiv-Liste oder Historien-Liste."""
        if not self._messages:
            return
        if did_id == CLOCK_DID:
            self._observe_clock(value, ecu)
            return

        active = DidLogWriter.ACTIVE_DID_TO_CATEGORY.get(did_id)
        category = active or DidLogWriter.HISTORY_DID_TO_CATEGORY.get(did_id)
        if category is None or not isinstance(value, dict) or not isinstance(value.get('ListEntries'), list):
            return

        source = (ecu, category)
        entries = [DidLogWriter._normalize_entry(raw) for raw in value['ListEntries']]
        entries = [entry for entry in entries if entry and entry.get('Text')]
        present = {entry['Text'] for entry in entries}
        now = int(self._now().timestamp() * 1000)

        with self._lock:
            messages = [message for message in self._messages.values() if message.source == source]
            offset = self._offsets.get(ecu)
            if offset is not None:
                for entry in entries:
                    self._add_activation(source, entry, offset, now, from_history=active is None)
                if active is not None:
                    self._active[source] = (now, present)
                    self._reconcile(messages, present, now)

        if active is not None:
            for message in messages:
                message.item(message.name in present, caller=self._caller)

    def _observe_clock(self, value: Any, ecu: int) -> None:
        """Bestimmt aus der Uhrzeit des Geräts den Versatz zum Server."""
        try:
            hours, minutes, seconds = (int(part) for part in str(value).split(':'))
        except ValueError:
            self.logger.debug(f'Uhrzeit {value!r} der ECU {hex(ecu)} nicht lesbar')
            return

        now = self._now()
        server = now.hour * 3600 + now.minute * 60 + now.second + now.microsecond / 1e6
        # das Gerät meldet volle Sekunden, im Mittel ist es eine halbe weiter
        device = hours * 3600 + minutes * 60 + seconds + 0.5
        offset = round(((server - device + 43200) % 86400 - 43200) * 1000)

        with self._lock:
            known = self._offsets.get(ecu)
            if known is not None and abs(offset - known) <= CLOCK_TOLERANCE_MS:
                return
            self._offsets[ecu] = offset
        self.logger.info(f'Uhr der ECU {hex(ecu)}: Meldungszeiten werden um {offset / 1000:+.0f} s korrigiert')

    def _add_activation(self, source: Source, entry: Dict[str, Any], offset: int, now: int, from_history: bool) -> None:
        """Merkt den Beginn einer Meldung vor, jeden Eintrag des Geräts nur einmal."""
        timestamp = entry.get('Timestamp')
        if not isinstance(timestamp, (int, float)):
            return
        key = (*source, entry.get('ID'), timestamp)
        if key in self._seen:
            return
        self._seen[key] = None
        while len(self._seen) > SEEN_LIMIT:
            self._seen.popitem(last=False)

        name = entry['Text']
        time_ms = min(int(timestamp) + offset, now)
        others: frozenset = frozenset()
        if source[1] == 'Status':
            others = next((group - {name} for group in EXCLUSIVE_GROUPS if name in group), others)

        for message in self._messages.values():
            if message.source != source:
                continue
            if message.name in others:
                message.add(time_ms, False)
            elif message.name == name:
                message.add(time_ms, True)
                read_at, present = self._active.get(source, (0, set()))
                # schon wieder weg, bevor die Aktiv-Liste sie zeigen konnte; in Gruppen endet sie mit dem Nachfolger
                if from_history and not others and name not in present and time_ms < read_at:
                    message.add(time_ms + TRANSIENT_MS, False)

    def _reconcile(self, messages: List[_Message], present: Set[str], now: int) -> None:
        """Gleicht die Items mit der Aktiv-Liste ab: Anfangsstand und Ende einer Meldung."""
        for message in messages:
            on = message.name in present
            if message.state() is None:
                message.pending.add((now, on))
            elif message.state() != on:
                message.add(now, on)

    # -------------------------------------------------------------------------
    # Datenbank
    # -------------------------------------------------------------------------

    def flush(self, final: bool = False) -> None:
        """Schreibt die gereiften Wechsel in die Datenbank.

        Args:
            final: True schreibt alle wartenden Wechsel (Stopp des Plugins).
        """
        with self._flush_lock:
            now = int(self._now().timestamp() * 1000)
            written = False
            with self._lock:
                messages = [message for message in self._messages.values() if message.pending or message.reopen]

            for message in messages:
                with self._lock:
                    events = sorted(message.pending)
                # der Anfangsstand wartet nicht
                ready = [
                    event
                    for index, event in enumerate(events)
                    if final or event[0] <= now - SETTLE_MS or (index == 0 and message.row is None)
                ]
                if ready or message.reopen:
                    written = self._write(message, ready, now) or written

            if written:
                self._save_state()

    def _write(self, message: _Message, events: List[Event], now: int) -> bool:
        """Schreibt die Wechsel eines Items; was nicht gelingt, bleibt für den nächsten Lauf vorgemerkt."""
        path = message.item.property.path
        database = getattr(message.item, 'dbplugin', None)
        if database is None:
            if path not in self._no_database:
                self._no_database.add(path)
                self.logger.warning(f'{path}: kein Datenbank-Plugin am Item, Meldungszeiten werden nicht geschrieben')
            return False

        written = False
        try:
            item_id = database.id(message.item)
            if item_id is None:
                return False
            if message.reopen and message.row is not None:
                start, value = message.row
                database.updateLog(item_id, start, duration=None, val=value, it='bool', changed=now)
                message.reopen = False
            for event in events:
                time_ms, on = event
                if message.row is None or message.row[1] != on:
                    self._write_row(database, item_id, message.row, event, now)
                    with self._lock:
                        message.row = event
                    self._state[path] = [time_ms, on]
                    written = True
                with self._lock:
                    message.pending.discard(event)
        except Exception as exc:
            self.logger.warning(f'{path}: Meldungszeit nicht geschrieben, neuer Versuch folgt: {exc}')
        return written

    @staticmethod
    def _write_row(database: Any, item_id: int, previous: Event | None, event: Event, now: int) -> None:
        """Schließt die vorige Zeile und legt die neue ohne Dauer an."""
        time_ms, on = event
        if previous is not None:
            start, value = previous
            database.updateLog(item_id, start, duration=time_ms - start, val=value, it='bool', changed=now)
        # ein wiederholter Versuch darf die Zeile nicht doppelt anlegen
        store = database.updateLog if database.readLog(item_id, time_ms) else database.insertLog
        store(item_id, time_ms, duration=None, val=on, it='bool', changed=now)
        database.updateItem(item_id, time_ms, None, on, 'bool', now)

    def _load_state(self) -> Dict[str, List[Any]]:
        try:
            data = json.loads(self._state_path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            self.logger.warning(f'{self._state_path.name} nicht lesbar: {exc}')
            return {}
        return data if isinstance(data, dict) else {}

    def _save_state(self) -> None:
        temp = self._state_path.with_suffix('.tmp')
        try:
            temp.write_text(json.dumps(self._state), encoding='utf-8')
            os.replace(temp, self._state_path)
        except OSError as exc:
            self.logger.error(f'{self._state_path.name} schreiben fehlgeschlagen: {exc}')
