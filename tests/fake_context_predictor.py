"""Serveur B reel avec modele deterministe de test, sans dependances ML."""
import runpy
import sys
import types
from pathlib import Path

fake = types.ModuleType("predict")
fake.load_model = lambda: None


def predict(features):
    delay = float(features.get("delay_min", 0))
    wait = float(features.get("security_wait_min", 0))
    buses = float(features.get("buses_available", 5))
    # La file penalise davantage le vol plus retarde pour tester un renversement d'ordre.
    if delay >= 30:
        return {"risk": 0.95}
    return {"risk": min(0.99, (0.1 if delay >= 15 else 0.4) +
                         (0.03 * wait if delay >= 15 else 0) + max(0, 5 - buses) * 0.01)}


fake.predict = predict
sys.modules["predict"] = fake
runpy.run_path(str(Path(__file__).resolve().parents[1] / "ai/node_b.py"), run_name="__main__")
