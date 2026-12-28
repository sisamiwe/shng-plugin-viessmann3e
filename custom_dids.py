from __future__ import annotations

"""Lokale Datentyp-Erweiterungen/-Ueberschreibungen fuer open3e.

open3e wird als Paket installiert und per Update ersetzt. Deshalb wird die
Paket-Quelle NICHT gepatcht.
Stattdessen werden eigene Codec-Definitionen zur Laufzeit in die
``dataIdentifiers``-Instanz einer ``O3Eclass`` geschrieben (Runtime-Overlay).

Das Dict ``o3e.dataIdentifiers`` ist dasselbe Objekt, das open3e als
``config['data_identifiers']`` an udsoncan weiterreicht. Ein spaeter
gesetzter Eintrag wirkt daher sofort auf ``readByDid``/``readAll``.
"""

import logging

_module_logger = logging.getLogger('custom_dids')

# Schema-Tabelle: did -> (open3e-Name, Anzahl Int16-Felder, Einheit, Zugriff)
# Reine Daten, keine open3e-Importe -> in der Anlaufphase des Plugins sicher.
# Jede Zeile ersetzt einen offenen RawCodec(...) aus Open3Edatapoints.py durch
# einen O3EComplexType aus n x O3EInt16 (little endian, Faktor 0.1 / scale=10).
SCHEMAS = {
    # 6 x Int16 = 12 Bytes: Minimum/Maximum Flow Set Temperature Cooling.
    2409: ('MixerOneCircuitMinimumMaximumFlowSetTemperatureCooling', 6, '°C', 'ro'),
    2410: ('MixerTwoCircuitMinimumMaximumFlowSetTemperatureCooling', 6, '°C', 'ro'),
    2411: ('MixerThreeCircuitMinimumMaximumFlowSetTemperatureCooling', 6, '°C', 'ro'),
    2412: ('MixerFourCircuitMinimumMaximumFlowSetTemperatureCooling', 6, '°C', 'ro'),
    # 3 x Int16 = 6 Bytes: Target Value Relative Humidity Cooling.
    2417: ('MixerOneCircuitTargetValueRelativeHumidityCooling', 3, '%', 'rw'),
    2418: ('MixerTwoCircuitTargetValueRelativeHumidityCooling', 3, '%', 'rw'),
    2419: ('MixerThreeCircuitTargetValueRelativeHumidityCooling', 3, '%', 'rw'),
    2420: ('MixerFourCircuitTargetValueRelativeHumidityCooling', 3, '%', 'rw'),
}


def _build_single_definitions() -> dict:
    """Erzeugt die Codecs der DIDs, die nicht dem Int16-Reihen-Schema folgen.

    Der Aufbau folgt der Viessmann Serviceanleitung bzw. verwandten open3e-DIDs.
    Bei 3486 und 3539 sind Feldreihenfolge und Einheit nicht am Gerät geprüft,
    daher bleiben sie ohne Einheit und nur lesbar.

    Returns:
        Dict[int, codec]: DID -> Codec.
    """
    from open3e.Open3Ecodecs import O3EBool, O3EByteVal, O3EComplexType, O3EDateTime, O3EInt16, O3EInt32, RawCodec

    definitions = {
        503: O3EComplexType(2, 'ScaldProtection', [O3EByteVal(1, 'State'), RawCodec(1, 'Unknown')], acc='ro'),
        534: O3EInt16(2, 'DomesticHotWaterPumpPostRunTime', scale=1, unit='s', acc='ro'),
        # 923: 8 Byte VM-Datum/Zeit (Jahr=b0*100+b1, Mon, Tag, [WD], Std, Min, Sek)
        923: O3EDateTime(8, 'RealTimeClockStatus', 'VM', acc='ro'),
        # Byte 0 ist kein 0/1-Schalter (gelesen: 0xFC), Bedeutung offen
        2340: O3EComplexType(
            2, 'ElectricalHeaterConfiguration', [RawCodec(1, 'RoomHeatingRaw'), O3EBool(1, 'StateDHWHeating')], acc='ro'
        ),
        2555: O3EInt32(4, 'ElectricalPowerSetPoint', unit='W', acc='rw'),
        2935: O3EByteVal(1, 'CurrentSystemState', acc='ro'),
        3486: O3EComplexType(
            6,
            'CascadeFollowerSwitchOnDelay',
            [O3EInt16(2, name, scale=1) for name in ('Heating', 'Cooling', 'DomesticHotWater')],
            acc='ro',
        ),
        3539: O3EComplexType(
            6,
            'CascadeModulationSpeedLimit',
            [
                O3EByteVal(1, f'{mode}{direction}')
                for mode in ('Heating', 'Cooling', 'DomesticHotWater')
                for direction in ('Increase', 'Decrease')
            ],
            acc='ro',
        ),
    }

    for did, circuit in zip(range(2421, 2425), ('One', 'Two', 'Three', 'Four'), strict=True):
        name = f'Mixer{circuit}CircuitTemperatureOffsetCooling'
        definitions[did] = O3EInt16(2, name, signed=True, unit='°C', acc='rw')

    return definitions


def _build_definitions() -> dict:
    """Erzeugt die eigene DID -> Codec-Abbildung aus SCHEMAS.

    Returns:
        Dict[int, codec]: Zu injizierende Datentyp-Definitionen. Ersetzt
        vorhandene open3e-Eintraege (z. B. RawCodec-Platzhalter) mit derselben
        DID-Nummer.
    """
    from open3e.Open3Ecodecs import O3EComplexType, O3EInt16

    definitions = _build_single_definitions()
    for did, (name, count, unit, acc) in SCHEMAS.items():
        # Sub-Feldnamen bitte an die tatsaechliche Fachbedeutung anpassen.
        subs = [O3EInt16(2, f'Value{i}', scale=10, unit=unit, acc=acc) for i in range(1, count + 1)]
        definitions[did] = O3EComplexType(count * 2, name, subs, acc=acc)
    return definitions


def apply_custom_dids(o3e) -> int:
    """Injiziert die lokalen Definitionen in eine vorhandene O3Eclass-Instanz.

    Muss direkt nach ``O3Eclass(...)`` aufgerufen werden, damit
    ``lookup_did``/``list_dids`` die neue Definition kennen.

    Args:
        o3e: ``open3e.Open3Eclass.O3Eclass``-Instanz oder None.

    Returns:
        Anzahl der geschriebenen DIDs (0, wenn keine Instanz/kein Zugriff).
    """
    data_identifiers = getattr(o3e, 'dataIdentifiers', None)
    if not data_identifiers:
        return 0

    count = 0
    for did, codec in _build_definitions().items():
        existing = data_identifiers.get(did)
        if existing is not None and type(existing).__name__ == type(codec).__name__:
            _module_logger.debug('DID %d: gleicher Codec-Typ %s - ersetzt.', did, type(codec).__name__)
        data_identifiers[did] = codec
        count += 1

    _module_logger.info('Lokale open3e-Datentypen angewendet: %d DID(s).', count)
    return count
