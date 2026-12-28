"""Tests der eigenen Codecs und der Sub-Pfade in den Item-Structs."""

import re
import unittest
from pathlib import Path

import open3e.Open3Ecodecs as codecs
from open3e.Open3Edatapoints import dataIdentifiers
from ruamel.yaml import YAML

from plugins.priv_viessmann3e.custom_dids import _build_definitions, apply_custom_dids

PLUGIN_DIR = Path(__file__).resolve().parents[1]

# DID -> (gelesene Rohbytes, erwarteter Wert)
SAMPLES = {
    503: ('0100', {'State': 1, 'Unknown': '00'}),
    534: ('7800', 120.0),
    2340: ('fc01', {'RoomHeatingRaw': 'fc', 'StateDHWHeating': 'on'}),
    2421: ('f6ff', -1.0),
    2424: ('0000', 0.0),
    2555: ('68100000', 4200.0),
    2935: ('0a', 10),
    3486: ('b00408075802', {'Heating': 1200.0, 'Cooling': 1800.0, 'DomesticHotWater': 600.0}),
    3539: (
        '05ff050f050a',
        {
            'HeatingIncrease': 5,
            'HeatingDecrease': 255,
            'CoolingIncrease': 5,
            'CoolingDecrease': 15,
            'DomesticHotWaterIncrease': 5,
            'DomesticHotWaterDecrease': 10,
        },
    ),
}


class _Device:
    def __init__(self):
        self.dataIdentifiers = dict(dataIdentifiers['dids'])


class TestCustomDids(unittest.TestCase):
    def setUp(self):
        raw_mode = codecs.flag_rawmode
        codecs.flag_rawmode = False
        self.addCleanup(setattr, codecs, 'flag_rawmode', raw_mode)

    def test_decode_samples(self):
        definitions = _build_definitions()
        for did, (raw, expected) in SAMPLES.items():
            with self.subTest(did=did):
                self.assertEqual(definitions[did].decode(bytes.fromhex(raw)), expected)

    def test_length_matches_open3e(self):
        for did, codec in _build_definitions().items():
            if did in dataIdentifiers['dids']:
                with self.subTest(did=did):
                    self.assertEqual(len(codec), len(dataIdentifiers['dids'][did]))

    def test_struct_sub_paths_exist_in_codec(self):
        structs = YAML(typ='safe').load((PLUGIN_DIR / 'plugin.yaml').read_text(encoding='utf-8'))['item_structs']
        device = _Device()
        apply_custom_dids(device)
        # Struct -> Beispiel-DID aus dem Struct-Kommentar
        for struct, did in (('pumpe', 401), ('mischer', 475), ('heizkurve', 880)):
            fields = {sub.id for sub in device.dataIdentifiers[did].subTypes}
            for name, item in structs[struct].items():
                match = isinstance(item, dict) and re.search(r'\}\.(\w+)$', item.get('viess3e_did_', ''))
                if match:
                    with self.subTest(struct=struct, item=name):
                        self.assertIn(match[1], fields)


if __name__ == '__main__':
    unittest.main()
