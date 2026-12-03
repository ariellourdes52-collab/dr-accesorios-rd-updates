import copy
import unittest
from autonomous_transport_preview import preview, SOURCE

NOW = 1800000000000
EVENT = {"schema": "dr-radar-autonomous-candidate-v1", "source": SOURCE,
         "mode": "shadow", "publicAlertAuthorized": False,
         "id": "dr-auto-" + "a"*24, "magnitudeEstimate": 4.2,
         "latitude": 18.5, "longitude": -68.5, "pStations": 8,
         "amplitudeStations": 3, "eventTimeMs": NOW-30000,
         "decisionTimeMs": NOW-10000}

class PreviewTests(unittest.TestCase):
    def test_dry_run(self):
        result = preview(EVENT, NOW)
        for k in ("nodopin_android", "dr_android"):
            self.assertIs(result[k]["validate_only"], True)
            self.assertEqual(result[k]["message"]["data"]["source"], SOURCE)
        self.assertIs(result["publicAlertAuthorized"], False)
        self.assertIn("PRUEBA INTERNA", result["dr_web_preview"]["title"])

    def test_reject_invalid_inputs(self):
        for key, value in (("source", "EMSC-RTS"), ("mode", "live"),
                           ("publicAlertAuthorized", True),
                           ("magnitudeEstimate", 3.99),
                           ("magnitudeEstimate", float("nan")),
                           ("pStations", 7), ("amplitudeStations", 2),
                           ("eventTimeMs", NOW-180001),
                           ("id", "earthquake-emsc-fake")):
            with self.subTest(key=key, value=value):
                e = copy.deepcopy(EVENT)
                e[key] = value
                with self.assertRaises(ValueError):
                    preview(e, NOW)

if __name__ == "__main__":
    unittest.main()
