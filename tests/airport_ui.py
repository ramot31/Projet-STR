"""Interface visuelle mono-page liee directement a `run_scenario_cli.py`.

Aucune logique metier n'est reimplementee ici : l'interface appelle `run_scenario(...)`
de `run_scenario_cli.py` et anime les logs reels retournes par le systeme.

Usage (sous Ubuntu/WSL) :
    python3 tests/airport_ui.py
Puis ouvrir http://127.0.0.1:8765 dans le navigateur.
"""
import argparse
import http.server
import json
import re
import socketserver
import urllib.parse

from run_scenario_cli import run_scenario

SCENARIO_NOTES = {
    "scenarios/scenario_dynamique.txt": (
        "<strong>Scénario dynamique (3 phases) :</strong><br>"
        "• <strong>Phase 1 (t=0..1s) :</strong> Contexte normal (file=60, météo=normal, pointe=OUI). "
        "TU703 arrive seul et reçoit une porte + un bus.<br>"
        "• <strong>Phase 2 (t=3s) — Incidents :</strong> G12 tombe HS (alerte 50 ms), file passe à 180, "
        "météo=rain, fin de pointe (0), panne de bus (4 bus). Il ne reste que G15 et G18.<br>"
        "• <strong>Phase 3 (t=4s) — Arrivée simultanée :</strong> TU702 (risque faible) arrive en premier, "
        "suivi de TU701 et TU704 (critiques). L'IA fait passer TU704 et TU701 devant TU702 !"
    ),
    "scenarios/demo_tu701.txt": (
        "<strong>Démo TU701 :</strong><br>"
        "• G12 devient indisponible (t=0s).<br>"
        "• File de sécurité à 120 personnes = 12 min (t=1s).<br>"
        "• Retard de TU701 (+20 min) traité par l'IA → porte G15 + bus B1."
    ),
    "scenarios/incidents_simultanes.txt": (
        "<strong>Incidents simultanés :</strong><br>"
        "• Panne de porte G12, panne de bus (4 bus) et 3 vols retardés au même instant."
    ),
    "scenarios/multi_flights.txt": (
        "<strong>Multi-vols :</strong><br>"
        "• Plusieurs vols simultanés pour comparer la politique IA (risque décroissant) et la politique fixe (FIFO)."
    ),
}


def _parse_timeline(result):
    """Transforme les journaux retournes par run_scenario_cli en etapes animees pour l'UI."""
    events = []
    logs = result["logs"]

    # 1. Evenements du simulateur
    for line in logs.get("SIM", "").splitlines():
        m = re.search(r"\[t=\s*([0-9.]+)s\]\s*->\s*noeud\s+(\w)\s+(\S+)\s+(.*)", line)
        if not m:
            continue
        t_ms = float(m.group(1)) * 1000.0
        _, ev_type, payload = m.group(2), m.group(3), m.group(4).strip()
        kv = dict(item.split("=", 1) for item in payload.split(",") if "=" in item)
        if ev_type == "FLIGHT_DELAY":
            events.append({
                "t_ms": t_ms,
                "kind": "FLIGHT_ARRIVAL",
                "node": "A",
                "title": f"Arrivee vol {kv.get('flight', '?')} (+{kv.get('delay', '?')} min)",
                "detail": payload,
                "flight": kv.get("flight"),
                "delay": kv.get("delay"),
            })
        elif ev_type == "GATE_UNAVAILABLE":
            events.append({
                "t_ms": t_ms,
                "kind": "GATE_DOWN",
                "node": "A",
                "title": f"Alerte critique : Porte {kv.get('gate', '?')} HS",
                "detail": "Deadline D = 50 ms — porte retiree du pool",
                "gate": kv.get("gate"),
            })
        elif ev_type == "BUS_BREAKDOWN":
            events.append({
                "t_ms": t_ms,
                "kind": "BUS_DOWN",
                "node": "P",
                "title": f"Panne de bus : capacite reduite a {kv.get('buses', '?')} bus",
                "detail": payload,
                "buses": int(kv.get("buses", 4)),
            })
        elif ev_type == "QUEUE_UPDATE":
            events.append({
                "t_ms": t_ms,
                "kind": "GROUND_UPDATE",
                "node": "P",
                "title": "Mise a jour contexte au sol",
                "detail": payload,
                "queue": int(kv["queue"]) if "queue" in kv else None,
                "weather": kv.get("weather"),
                "peak_hour": kv.get("peak_hour"),
            })

    # 2. Attente securite et allocation/liberation de bus (Noeud P)
    for line in logs.get("P", "").splitlines():
        m_sec = re.search(r"\[P \+\s*([0-9.]+) ms\]\s*FILE DE SECURITE : (\d+) personnes -> attente estimee ([0-9.]+) min", line)
        if m_sec:
            events.append({
                "t_ms": float(m_sec.group(1)),
                "kind": "SECURITY_WAIT",
                "node": "P",
                "title": f"File securite : {m_sec.group(2)} pers. ({m_sec.group(3)} min)",
                "detail": line.strip(),
                "queue": int(m_sec.group(2)),
                "wait_min": float(m_sec.group(3)),
            })
            continue
        m_bus = re.search(
            r"\[P \+\s*([0-9.]+) ms\]\s*GROUPE (\S+) .*?: bus (\d+) obtenu apres ([0-9.]+) ms d'attente \(bus libres restants : (\d+)\)",
            line,
        )
        if m_bus:
            events.append({
                "t_ms": float(m_bus.group(1)),
                "kind": "BUS_ALLOCATED",
                "node": "P",
                "title": f"Bus B{m_bus.group(3)} alloue au vol {m_bus.group(2)}",
                "detail": f"Attente {m_bus.group(4)} ms — bus libres restants : {m_bus.group(5)}",
                "flight": m_bus.group(2),
                "bus": int(m_bus.group(3)),
                "buses_left": int(m_bus.group(5)),
            })
            continue
        m_rel = re.search(r"\[P \+\s*([0-9.]+) ms\]\s*GROUPE (\S+) : arrive, bus (\d+) libere", line)
        if m_rel:
            events.append({
                "t_ms": float(m_rel.group(1)),
                "kind": "BUS_RELEASED",
                "node": "P",
                "title": f"Bus B{m_rel.group(3)} libere ({m_rel.group(2)} arrive)",
                "detail": line.strip(),
                "flight": m_rel.group(2),
                "bus": int(m_rel.group(3)),
            })

    # 3. Predictions & recalculs IA (Noeud B)
    for idx, line in enumerate(logs.get("B", "").splitlines()):
        m = re.search(r"RISK_RESULT (\S+) risque=([0-9.]+) \(inf[eé]rence ([0-9.]+) ms\)", line)
        if m:
            events.append({
                "t_ms": 500.0 + idx * 15.0,
                "kind": "AI_RISK",
                "node": "B",
                "title": f"Prediction IA {m.group(1)} : risque {m.group(2)}",
                "detail": f"Inference locale en {m.group(3)} ms (D = 200 ms)",
                "flight": m.group(1),
                "risk": float(m.group(2)),
            })

    # 4. Decisions, portes et ACK bus (Noeud C)
    for line in logs.get("C", "").splitlines():
        m_ts = re.search(r"\[\+\s*([0-9.]+) ms\]\s*(.*)", line)
        if not m_ts:
            continue
        t_ms = float(m_ts.group(1))
        msg = m_ts.group(2).strip()

        m_dec = re.search(r"DECISION .*?:\s*(.*)", msg)
        m_gate = re.search(r"RECU GATE_ASSIGNED (\S+) -> porte (\S+)", msg)
        m_ack = re.search(r"RECU ACK (\S+) \(reservation bus : (\S+)\)", msg)
        m_upd = re.search(r"RISQUE ACTUALISE (\S+) .*?risque=([0-9.]+) niveau (\S+)", msg)

        if m_dec:
            events.append({
                "t_ms": t_ms,
                "kind": "DECISION",
                "node": "C",
                "title": f"Decision C : {m_dec.group(1)}",
                "detail": msg,
            })
        elif m_upd:
            events.append({
                "t_ms": t_ms,
                "kind": "RISK_UPDATE",
                "node": "C",
                "title": f"Reallocation {m_upd.group(1)} : {m_upd.group(2)} ({m_upd.group(3)})",
                "detail": msg,
                "flight": m_upd.group(1),
                "risk": float(m_upd.group(2)),
                "level": m_upd.group(3),
            })
        elif m_gate:
            events.append({
                "t_ms": t_ms,
                "kind": "GATE_ASSIGNED",
                "node": "C",
                "title": f"Porte attribuee : {m_gate.group(1)} -> {m_gate.group(2)}",
                "detail": msg,
                "flight": m_gate.group(1),
                "gate": m_gate.group(2),
            })
        elif m_ack:
            events.append({
                "t_ms": t_ms,
                "kind": "FLIGHT_TREATED",
                "node": "C",
                "title": f"Vol traite {m_ack.group(1)} (bus : {m_ack.group(2)})",
                "detail": "Le vol quitte la carte",
                "flight": m_ack.group(1),
                "bus_status": m_ack.group(2),
            })

    kind_order = {
        "GROUND_UPDATE": 0,
        "SECURITY_WAIT": 1,
        "GATE_DOWN": 2,
        "BUS_DOWN": 3,
        "FLIGHT_ARRIVAL": 4,
        "AI_RISK": 5,
        "DECISION": 6,
        "GATE_ASSIGNED": 7,
        "BUS_ALLOCATED": 8,
        "RISK_UPDATE": 9,
        "FLIGHT_TREATED": 10,
        "BUS_RELEASED": 11,
    }
    events.sort(key=lambda e: (round(e["t_ms"], 1), kind_order.get(e["kind"], 99)))
    return events


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="UTF-8">
<title>AI Smart Airport — Tour de Contrôle</title>
<style>
  :root {
    --bg: #f1f5f9;
    --panel: #ffffff;
    --border: #dbe3ee;
    --text: #0f172a;
    --muted: #64748b;
    --accent: #0284c7;
    --ok: #16a34a;
    --warn: #d97706;
    --danger: #dc2626;
    --ai: #9333ea;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; font-family: Inter, Segoe UI, system-ui, sans-serif; }
  body { background: var(--bg); color: var(--text); height: 100vh; display: flex; flex-direction: column; overflow: hidden; }

  header {
    display: flex; align-items: center; justify-content: space-between; gap: 12px;
    padding: 10px 18px; background: var(--panel); border-bottom: 1px solid var(--border);
    box-shadow: 0 1px 4px rgba(15, 23, 42, 0.04);
  }
  .brand { display: flex; align-items: center; gap: 10px; font-weight: 700; font-size: 16px; color: #0f172a; }
  .controls { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  select, button {
    background: #ffffff; color: var(--text); border: 1px solid #cbd5e1;
    border-radius: 8px; padding: 7px 11px; font-size: 13px; cursor: pointer;
  }
  button.primary { background: #0284c7; color: #ffffff; border-color: #0284c7; font-weight: 600; }
  button.primary:hover { background: #0369a1; }
  button:disabled { opacity: 0.55; cursor: wait; }

  .note-wrap { position: relative; display: inline-flex; align-items: center; }
  .note-badge {
    background: #e0f2fe; border: 1px solid #7dd3fc; color: #0369a1;
    padding: 6px 11px; border-radius: 999px; font-size: 12px; font-weight: 600; cursor: help;
  }
  .note-tooltip {
    visibility: hidden; opacity: 0; transition: opacity 0.18s ease;
    position: absolute; top: 125%; right: 0; width: 360px; z-index: 50;
    background: #ffffff; border: 1px solid #38bdf8; border-radius: 10px;
    padding: 12px 14px; font-size: 12.5px; line-height: 1.5; color: var(--text);
    box-shadow: 0 12px 28px rgba(15, 23, 42, 0.15);
  }
  .note-wrap:hover .note-tooltip { visibility: visible; opacity: 1; }

  main { flex: 1; display: grid; grid-template-columns: 1.6fr 1fr; gap: 14px; padding: 14px; overflow: hidden; }

  .map-card {
    background: var(--panel); border: 1px solid var(--border); border-radius: 14px;
    display: flex; flex-direction: column; overflow: hidden; position: relative;
    box-shadow: 0 2px 10px rgba(15, 23, 42, 0.04);
  }
  .ground-bar {
    display: flex; gap: 8px; padding: 10px 14px; border-bottom: 1px solid var(--border);
    background: #f8fafc; flex-wrap: wrap;
  }
  .pill {
    display: inline-flex; align-items: center; gap: 6px; padding: 5px 10px;
    border-radius: 8px; background: #ffffff; border: 1px solid var(--border); font-size: 12.5px;
    transition: all 0.25s ease;
  }
  .pill.alert { border-color: #fca5a5; background: #fef2f2; color: #b91c1c; }
  .pill.rain { border-color: #93c5fd; background: #eff6ff; color: #1d4ed8; }

  /* Carte graphique claire */
  .radar-stage {
    position: relative; flex: 1; overflow: hidden;
    background:
      radial-gradient(circle at 20% 50%, rgba(14, 165, 233, 0.07), transparent 45%),
      linear-gradient(180deg, #f8fafc 0%, #eef4fb 100%);
  }
  .map-grid {
    position: absolute; inset: 0; pointer-events: none;
    background-image:
      linear-gradient(to right, rgba(148, 163, 184, 0.15) 1px, transparent 1px),
      linear-gradient(to bottom, rgba(148, 163, 184, 0.15) 1px, transparent 1px);
    background-size: 44px 44px;
  }
  .runway {
    position: absolute; left: 4%; right: 33%; top: 44%; height: 58px; transform: translateY(-50%);
    background: #e2e8f0; border-top: 2px dashed #94a3b8; border-bottom: 2px dashed #94a3b8;
    border-radius: 8px; display: flex; align-items: center; padding-left: 16px;
    color: #475569; font-size: 11px; font-weight: 600; letter-spacing: 2px; text-transform: uppercase;
  }
  .gates-col {
    position: absolute; right: 18px; top: 16px; bottom: 86px; width: 210px;
    display: flex; flex-direction: column; justify-content: space-between;
  }
  .gate-box {
    height: 30%; background: #ffffff; border: 2px solid #22c55e; border-radius: 10px;
    padding: 9px 12px; display: flex; flex-direction: column; justify-content: space-between;
    box-shadow: 0 2px 8px rgba(15, 23, 42, 0.05); transition: all 0.25s ease;
  }
  .gate-box.busy { border-color: #0284c7; background: #f0f9ff; }
  .gate-box.down { border-color: #dc2626; background: #fef2f2; }
  .gate-title { display: flex; justify-content: space-between; font-weight: 700; font-size: 13.5px; }
  .gate-status { font-size: 12px; color: var(--muted); }

  /* Station de bus visible en bas de la carte */
  .bus-bay-bar {
    position: absolute; left: 18px; right: 18px; bottom: 14px; height: 56px;
    background: #ffffff; border: 1px solid var(--border); border-radius: 10px;
    padding: 6px 12px; display: flex; align-items: center; justify-content: space-between; gap: 10px;
    box-shadow: 0 2px 8px rgba(15, 23, 42, 0.05);
  }
  .bus-slots { display: flex; gap: 8px; flex: 1; }
  .bus-slot {
    flex: 1; height: 38px; border-radius: 8px; border: 1.5px solid #22c55e; background: #f0fdf4;
    display: flex; align-items: center; justify-content: center; gap: 5px;
    font-size: 12px; font-weight: 600; color: #166534; transition: all 0.25s ease;
  }
  .bus-slot.busy { border-color: #0284c7; background: #e0f2fe; color: #075985; }
  .bus-slot.down { border-color: #dc2626; background: #fef2f2; color: #b91c1c; text-decoration: line-through; }

  /* Avions façon radar (icone avion + etiquette compacte, sans grosse carte) */
  .plane {
    position: absolute; display: inline-flex; align-items: center; gap: 6px;
    transition: left 0.75s cubic-bezier(.22,.8,.36,1), top 0.75s cubic-bezier(.22,.8,.36,1), opacity 0.55s ease, transform 0.55s ease;
    z-index: 10; pointer-events: none;
  }
  .plane.leaving { opacity: 0; transform: translateX(90px) scale(0.75); }
  .plane-svg { width: 32px; height: 32px; filter: drop-shadow(0 2px 4px rgba(15,23,42,0.22)); }
  .plane-tag {
    background: rgba(255, 255, 255, 0.95); border: 1.5px solid #0284c7;
    border-radius: 6px; padding: 2px 7px; font-size: 11.5px; font-weight: 700; color: #0f172a;
    white-space: nowrap; box-shadow: 0 2px 6px rgba(15,23,42,0.12);
  }
  .plane-state {
    font-size: 11px; color: #64748b; font-style: italic;
    background: rgba(255, 255, 255, 0.82); padding: 1px 6px; border-radius: 4px;
    white-space: nowrap;
  }
  .plane.crit .plane-svg path { fill: #dc2626; }
  .plane.crit .plane-tag { border-color: #dc2626; color: #991b1b; background: #fef2f2; }
  .plane.med .plane-svg path { fill: #d97706; }
  .plane.med .plane-tag { border-color: #d97706; color: #92400e; background: #fffbeb; }
  .plane.low .plane-svg path { fill: #16a34a; }
  .plane.low .plane-tag { border-color: #16a34a; color: #166534; background: #f0fdf4; }

  /* Pluie animee */
  .rain-overlay {
    position: absolute; inset: 0; pointer-events: none; opacity: 0; transition: opacity 0.4s;
    background-image: repeating-linear-gradient(105deg, transparent, transparent 14px, rgba(37,99,235,0.12) 14px, rgba(37,99,235,0.12) 16px);
  }
  .rain-overlay.active { opacity: 1; }

  /* Panneau des evenements separes */
  .events-card {
    background: var(--panel); border: 1px solid var(--border); border-radius: 14px;
    display: flex; flex-direction: column; overflow: hidden;
    box-shadow: 0 2px 10px rgba(15, 23, 42, 0.04);
  }
  .events-head {
    padding: 10px 14px; border-bottom: 1px solid var(--border); background: #f8fafc;
    display: flex; justify-content: space-between; align-items: center; font-weight: 600; font-size: 14px;
  }
  .events-list {
    flex: 1; overflow-y: auto; padding: 12px; display: flex; flex-direction: column; gap: 9px; background: #ffffff;
  }
  .ev-item {
    background: #f8fafc; border: 1px solid var(--border); border-left: 5px solid var(--accent);
    border-radius: 10px; padding: 8px 11px; animation: fadeIn 0.25s ease;
  }
  .ev-item.kind-GATE_DOWN, .ev-item.kind-BUS_DOWN { border-left-color: var(--danger); background: #fef2f2; }
  .ev-item.kind-GROUND_UPDATE, .ev-item.kind-SECURITY_WAIT { border-left-color: var(--warn); background: #fffbeb; }
  .ev-item.kind-AI_RISK { border-left-color: var(--ai); background: #faf5ff; }
  .ev-item.kind-BUS_ALLOCATED { border-left-color: #0284c7; background: #f0f9ff; }
  .ev-item.kind-FLIGHT_TREATED, .ev-item.kind-BUS_RELEASED { border-left-color: var(--ok); background: #f0fdf4; }
  .ev-top { display: flex; justify-content: space-between; align-items: center; gap: 8px; font-size: 12.5px; font-weight: 600; }
  .ev-node {
    font-size: 10.5px; padding: 2px 7px; border-radius: 999px; background: #ffffff; border: 1px solid var(--border); color: var(--muted);
  }
  .ev-detail { font-size: 11.5px; color: var(--muted); margin-top: 3px; word-break: break-word; }
  @keyframes fadeIn { from { opacity: 0; transform: translateY(6px); } to { opacity: 1; transform: translateY(0); } }
</style>
</head>
<body>
<header>
  <div class="brand">🛫 AI Smart Airport — Tour de Contrôle</div>
  <div class="controls">
    <select id="scenarioSelect" onchange="updateNote()">
      <option value="scenarios/scenario_dynamique.txt">Scénario dynamique (complet)</option>
      <option value="scenarios/demo_tu701.txt">Démo TU701</option>
      <option value="scenarios/incidents_simultanes.txt">Incidents simultanés</option>
      <option value="scenarios/multi_flights.txt">Multi-vols</option>
    </select>
    <select id="policySelect">
      <option value="ai">Politique IA (risque)</option>
      <option value="fixed">Politique fixe (FIFO)</option>
    </select>
    <select id="nodeBSelect">
      <option value="1">Nœud B actif</option>
      <option value="0">Sans B (mode dégradé)</option>
    </select>
    <button id="runBtn" class="primary" onclick="launchScenario()">▶ Lancer le scénario</button>
    <div class="note-wrap">
      <span class="note-badge">ℹ️ Note du scénario</span>
      <div id="noteTooltip" class="note-tooltip"></div>
    </div>
  </div>
</header>

<main>
  <section class="map-card">
    <div class="ground-bar">
      <div id="pillQueue" class="pill">🔒 File sécurité : <strong>0</strong> pers. (0 min)</div>
      <div id="pillWeather" class="pill">☀️ Météo : <strong>normal</strong></div>
      <div id="pillPeak" class="pill">🕒 Pointe : <strong>0</strong></div>
      <div id="pillBus" class="pill">🚌 Bus dispos : <strong>5</strong></div>
    </div>
    <div id="radarStage" class="radar-stage">
      <div class="map-grid"></div>
      <div id="rainOverlay" class="rain-overlay"></div>
      <div class="runway">Piste d'arrivée &amp; approche</div>
      <div class="gates-col">
        <div id="gate-G12" class="gate-box"><div class="gate-title"><span>Porte G12</span><span>400 m</span></div><div class="gate-status">Libre</div></div>
        <div id="gate-G15" class="gate-box"><div class="gate-title"><span>Porte G15</span><span>450 m</span></div><div class="gate-status">Libre</div></div>
        <div id="gate-G18" class="gate-box"><div class="gate-title"><span>Porte G18</span><span>500 m</span></div><div class="gate-status">Libre</div></div>
      </div>
      <div class="bus-bay-bar">
        <span style="font-size:12px; font-weight:700; color:#475569;">Flotte Bus (Nœud P)</span>
        <div class="bus-slots">
          <div id="bus-1" class="bus-slot">🚌 B1 · Libre</div>
          <div id="bus-2" class="bus-slot">🚌 B2 · Libre</div>
          <div id="bus-3" class="bus-slot">🚌 B3 · Libre</div>
          <div id="bus-4" class="bus-slot">🚌 B4 · Libre</div>
          <div id="bus-5" class="bus-slot">🚌 B5 · Libre</div>
        </div>
      </div>
    </div>
  </section>

  <section class="events-card">
    <div class="events-head">
      <span>Chronologie des événements</span>
      <span id="statusText" style="font-size:12px; color:var(--muted);">Prêt</span>
    </div>
    <div id="eventsList" class="events-list"></div>
  </section>
</main>

<script>
const NOTES = __NOTES_JSON__;
const GATE_Y = { G12: "10%", G15: "37%", G18: "64%" };
let timers = [];
let planes = {};
let arrivalSlot = 0;

function updateNote() {
  const s = document.getElementById("scenarioSelect").value;
  document.getElementById("noteTooltip").innerHTML = NOTES[s] || "Scénario personnalisé.";
}
updateNote();

function resetBoard() {
  timers.forEach(clearTimeout);
  timers = [];
  planes = {};
  arrivalSlot = 0;
  document.querySelectorAll(".plane").forEach(el => el.remove());
  document.getElementById("eventsList").innerHTML = "";
  ["G12", "G15", "G18"].forEach(g => {
    const box = document.getElementById("gate-" + g);
    box.className = "gate-box";
    box.querySelector(".gate-status").textContent = "Libre";
  });
  for (let i = 1; i <= 5; i++) {
    const b = document.getElementById("bus-" + i);
    b.className = "bus-slot";
    b.textContent = `🚌 B${i} · Libre`;
  }
  document.getElementById("pillQueue").innerHTML = "🔒 File sécurité : <strong>0</strong> pers. (0 min)";
  document.getElementById("pillQueue").className = "pill";
  document.getElementById("pillWeather").innerHTML = "☀️ Météo : <strong>normal</strong>";
  document.getElementById("pillWeather").className = "pill";
  document.getElementById("pillPeak").innerHTML = "🕒 Pointe : <strong>0</strong>";
  document.getElementById("pillBus").innerHTML = "🚌 Bus dispos : <strong>5</strong>";
  document.getElementById("pillBus").className = "pill";
  document.getElementById("rainOverlay").className = "rain-overlay";
}

function getOrCreatePlane(flight, delay) {
  if (planes[flight]) return planes[flight];
  const el = document.createElement("div");
  el.className = "plane";
  const topPct = 10 + (arrivalSlot % 4) * 16;
  arrivalSlot++;
  el.style.left = "5%";
  el.style.top = topPct + "%";
  el.innerHTML = `
    <svg class="plane-svg" viewBox="0 0 24 24">
      <path fill="#0284c7" d="M21 16v-2l-8-5V3.5c0-.83-.67-1.5-1.5-1.5S10 2.67 10 3.5V9l-8 5v2l8-2.5V19l-2 1.5V22l3.5-1 3.5 1v-1.5L13 19v-5.5l8 2.5z"/>
    </svg>
    <span class="plane-tag">${flight}${delay ? " (+" + delay + "m)" : ""}</span>
    <span class="plane-state">Arrivée sur piste</span>`;
  document.getElementById("radarStage").appendChild(el);
  planes[flight] = el;
  return el;
}

function setPlaneState(flight, text) {
  const el = planes[flight];
  if (el) el.querySelector(".plane-state").textContent = text;
}

function setPlaneRisk(flight, risk) {
  const el = getOrCreatePlane(flight);
  el.classList.remove("crit", "med", "low");
  if (risk >= 0.85) el.classList.add("crit");
  else if (risk >= 0.35) el.classList.add("med");
  else el.classList.add("low");
  const tag = el.querySelector(".plane-tag");
  const base = tag.textContent.split(" · ")[0];
  tag.textContent = `${base} · ${risk.toFixed(2)}`;
  setPlaneState(flight, "Risque évalué");
}

function applyVisualEvent(ev) {
  const item = document.createElement("div");
  item.className = `ev-item kind-${ev.kind}`;
  item.innerHTML = `
    <div class="ev-top"><span>${ev.title}</span><span class="ev-node">Nœud ${ev.node}</span></div>
    <div class="ev-detail">${ev.detail}</div>
  `;
  const list = document.getElementById("eventsList");
  list.appendChild(item);
  list.scrollTop = list.scrollHeight;

  if (ev.kind === "FLIGHT_ARRIVAL") {
    getOrCreatePlane(ev.flight, ev.delay);
  } else if (ev.kind === "AI_RISK" || ev.kind === "RISK_UPDATE") {
    setPlaneRisk(ev.flight, ev.risk);
  } else if (ev.kind === "GATE_DOWN") {
    const box = document.getElementById("gate-" + ev.gate);
    if (box) {
      box.className = "gate-box down";
      box.querySelector(".gate-status").textContent = "🚨 HORS SERVICE";
    }
  } else if (ev.kind === "BUS_DOWN") {
    const p = document.getElementById("pillBus");
    p.className = "pill alert";
    p.innerHTML = `🚌 Bus dispos : <strong>${ev.buses}</strong> (panne !)`;
    for (let i = ev.buses + 1; i <= 5; i++) {
      const b = document.getElementById("bus-" + i);
      if (b) { b.className = "bus-slot down"; b.textContent = `🚌 B${i} · HS`; }
    }
  } else if (ev.kind === "GROUND_UPDATE") {
    if (ev.weather) {
      const pw = document.getElementById("pillWeather");
      const icon = ev.weather === "rain" ? "🌧️" : ev.weather === "strong_wind" ? "💨" : "☀️";
      pw.innerHTML = `${icon} Météo : <strong>${ev.weather}</strong>`;
      pw.className = ev.weather === "normal" ? "pill" : "pill rain";
      document.getElementById("rainOverlay").className = ev.weather === "rain" ? "rain-overlay active" : "rain-overlay";
    }
    if (ev.peak_hour !== undefined && ev.peak_hour !== null) {
      document.getElementById("pillPeak").innerHTML =
        ev.peak_hour === "1" ? "🔥 Pointe : <strong>OUI</strong>" : "🌙 Pointe : <strong>NON</strong>";
    }
  } else if (ev.kind === "SECURITY_WAIT") {
    const pq = document.getElementById("pillQueue");
    pq.innerHTML = `🔒 File sécurité : <strong>${ev.queue}</strong> pers. (${ev.wait_min.toFixed(1)} min)`;
    pq.className = ev.queue >= 150 ? "pill alert" : "pill";
  } else if (ev.kind === "GATE_ASSIGNED") {
    const el = getOrCreatePlane(ev.flight);
    const tag = el.querySelector(".plane-tag");
    if (ev.gate === "NONE") {
      el.style.left = "32%";
      tag.textContent = `${ev.flight} · ATTENTE`;
      setPlaneState(ev.flight, "En attente de porte");
    } else {
      el.style.left = "53%";
      el.style.top = GATE_Y[ev.gate] || "37%";
      tag.textContent = `${ev.flight} → ${ev.gate}`;
      setPlaneState(ev.flight, `En porte ${ev.gate}`);
      const box = document.getElementById("gate-" + ev.gate);
      if (box && !box.classList.contains("down")) {
        box.className = "gate-box busy";
        box.querySelector(".gate-status").textContent = "Occupée par " + ev.flight;
      }
    }
  } else if (ev.kind === "BUS_ALLOCATED") {
    const b = document.getElementById("bus-" + ev.bus);
    if (b && !b.classList.contains("down")) {
      b.className = "bus-slot busy";
      b.textContent = `🚌 B${ev.bus} → ${ev.flight}`;
    }
    const el = planes[ev.flight];
    if (el) {
      const tag = el.querySelector(".plane-tag");
      tag.textContent = `${tag.textContent} · 🚌B${ev.bus}`;
      setPlaneState(ev.flight, `Bus B${ev.bus} alloué`);
    }
    const pb = document.getElementById("pillBus");
    pb.className = "pill";
    pb.innerHTML = `🚌 Bus dispos : <strong>${ev.buses_left}</strong>`;
  } else if (ev.kind === "FLIGHT_TREATED") {
    const el = planes[ev.flight];
    if (el) {
      setPlaneState(ev.flight, "Traité — départ");
      el.classList.add("leaving");
      setTimeout(() => { el.remove(); delete planes[ev.flight]; }, 850);
    }
  } else if (ev.kind === "BUS_RELEASED") {
    const b = document.getElementById("bus-" + ev.bus);
    if (b && !b.classList.contains("down")) {
      b.className = "bus-slot";
      b.textContent = `🚌 B${ev.bus} · Libre`;
    }
  }
}

async function launchScenario() {
  const btn = document.getElementById("runBtn");
  const status = document.getElementById("statusText");
  btn.disabled = true;
  resetBoard();
  status.textContent = "Exécution via run_scenario_cli.py...";

  try {
    const params = new URLSearchParams({
      scenario: document.getElementById("scenarioSelect").value,
      policy: document.getElementById("policySelect").value,
      use_b: document.getElementById("nodeBSelect").value,
    });
    const resp = await fetch("/api/run?" + params.toString());
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.error || "Erreur serveur");

    const events = data.events || [];
    status.textContent = `${events.length} événements reçus — lecture...`;
    events.forEach((ev, idx) => {
      const id = setTimeout(() => {
        applyVisualEvent(ev);
        if (idx === events.length - 1) status.textContent = "Scénario terminé";
      }, idx * 550);
      timers.push(id);
    });
  } catch (err) {
    status.textContent = "Erreur : " + err.message;
  } finally {
    btn.disabled = false;
  }
}
</script>
</body>
</html>
"""


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/":
            body = HTML_PAGE.replace("__NOTES_JSON__", json.dumps(SCENARIO_NOTES, ensure_ascii=False)).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if parsed.path == "/api/run":
            qs = urllib.parse.parse_qs(parsed.query)
            scenario = qs.get("scenario", ["scenarios/scenario_dynamique.txt"])[0]
            policy = qs.get("policy", ["ai"])[0]
            use_b = qs.get("use_b", ["1"])[0] == "1"
            try:
                result = run_scenario(scenario=scenario, policy=policy, use_b=use_b)
                payload = json.dumps({"events": _parse_timeline(result)}, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
            except Exception as exc:
                payload = json.dumps({"error": str(exc)}, ensure_ascii=False).encode("utf-8")
                self.send_response(500)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return

        self.send_response(404)
        self.end_headers()

    def log_message(self, format, *args):
        return


def main():
    parser = argparse.ArgumentParser(description="Interface visuelle mono-page liee a run_scenario_cli.py")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    socketserver.TCPServer.allow_reuse_address = True
    with socketserver.TCPServer(("127.0.0.1", args.port), Handler) as srv:
        print(f"Interface prete : http://127.0.0.1:{args.port} (Ctrl+C pour arreter)")
        srv.serve_forever()


if __name__ == "__main__":
    main()
