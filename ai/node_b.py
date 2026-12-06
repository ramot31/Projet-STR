"""
node_b.py - Nœud B (IA) du système AI Smart Airport (M2).

Écoute en TCP sur le port 5002 (PORT_NODE_B). Protocole de M1 (protocol.h) :
une ligne texte terminée par '\\n' :   id;type;origin;timestamp_ns;payload
avec payload = cle=valeur,cle=valeur.

Flux :
    A  --FLIGHT_DELAY (type 1)-->  B     ex. flight=TU701,delay=20,src_ts=...
    P  --QUEUE_UPDATE (type 3)-->  B     met à jour le contexte au sol (cache)
    B  --RISK_RESULT  (type 6)-->  C     flight=TU701,risk=0.83,src_ts=...

B ne répond jamais avec un risque inventé : en cas d'erreur (champ obligatoire absent,
modèle illisible), il n'envoie rien et le nœud C passe en mode dégradé après son délai.
Le champ de protocole delay est converti en delay_min ; les autres variables doivent
utiliser les noms du modèle.

Usage :  python node_b.py [--port 5002] [--c-port 5003]
Variable d'environnement : AIRPORT_HOST (défaut 127.0.0.1), comme dans net.c.
"""
import argparse
from collections import OrderedDict
from contextlib import contextmanager
import ctypes
import itertools
import logging
import os
import socket
import socketserver
import threading
import time
from pathlib import Path

from predict import load_model, predict

PORT_NODE_B = 5002
PORT_NODE_C = 5003
EV_FLIGHT_DELAY, EV_QUEUE_UPDATE, EV_RISK_RESULT = 1, 3, 6
T3_DEADLINE_MS = 200.0
T3_FIFO_PRIORITY = 70  # PRIO_T3 dans rt/ai_policy.h

logger = logging.getLogger("airport.nodeB")

# Contexte au sol mémorisé (dernières valeurs reçues). Vide au départ : un champ jamais reçu
# est remplacé par la valeur par défaut du modèle, avec un avertissement.
CONTEXT = {}
CONTEXT_LOCK = threading.Lock()
FLIGHT_INPUTS = {}
COMPLETED = OrderedDict()
FLIGHT_LOCK = threading.RLock()
CONTEXT_VERSION = 0
SEEN_LOCK = threading.Lock()
SEEN = OrderedDict()
SEEN_CAPACITY = 1024
CONTEXT_KEYS = {"security_wait_min", "buses_available", "weather", "peak_hour"}
CONTEXT_PROTOCOL_KEYS = {"queue", "factor", "slowdown", "flight", "src_ts"}

_ids = itertools.count(1)
_C_PORT = PORT_NODE_C
_T3_FIFO_REQUESTED = False
_T3_C_LIBRARY = None


class T3Result(ctypes.Structure):
    _fields_ = [("wall_ns", ctypes.c_uint64), ("cpu_ns", ctypes.c_uint64),
                ("sched_error", ctypes.c_int), ("callback_result", ctypes.c_int)]


T3Callback = ctypes.CFUNCTYPE(ctypes.c_int)


def load_c_t3():
    path = Path(__file__).resolve().parents[1] / "bin" / "libairport_t3.so"
    lib = ctypes.CDLL(str(path))
    lib.airport_t3_run.argtypes = (T3Callback, ctypes.c_int, ctypes.POINTER(T3Result))
    lib.airport_t3_run.restype = ctypes.c_int
    return lib


def predict_c_t3(features):
    """Execute predict dans un pthread C ; ctypes libere le GIL pendant l'attente."""
    result, failure = {}, []
    @T3Callback
    def callback():
        try:
            result.update(predict(features))
            return 0
        except Exception as exc:
            failure.append(exc)
            return -1
    timing = T3Result()
    rc = _T3_C_LIBRARY.airport_t3_run(callback, int(_T3_FIFO_REQUESTED), ctypes.byref(timing))
    if rc:
        raise RuntimeError(f"Creation ou jointure du thread T3 impossible : {os.strerror(rc)}")
    if _T3_FIFO_REQUESTED:
        if timing.sched_error:
            logger.warning("T3 SCHED_FIFO indisponible, politique courante conservee : %s",
                           os.strerror(timing.sched_error))
        else:
            logger.info("T3 ordonnancement : SCHED_FIFO priorite %d", T3_FIFO_PRIORITY)
    if failure:
        raise failure[0]
    if timing.callback_result:
        raise RuntimeError("Echec du callback T3")
    return result["risk"], timing.wall_ns / 1_000_000, timing.cpu_ns / 1_000_000


@contextmanager
def t3_scheduling():
    """Politique temporaire du thread d'inference Linux, avec repli explicite.

    PID 0 cible le thread courant sous Linux. Ce reglage ne s'applique pas aux
    eventuels threads internes des bibliotheques numeriques.
    """
    if not _T3_FIFO_REQUESTED:
        yield
        return
    previous = None
    try:
        policy = os.sched_getscheduler(0)
        params = os.sched_getparam(0)
        os.sched_setscheduler(0, os.SCHED_FIFO, os.sched_param(T3_FIFO_PRIORITY))
        previous = (policy, params)
        logger.info("T3 ordonnancement : SCHED_FIFO priorite %d", T3_FIFO_PRIORITY)
    except (AttributeError, OSError) as exc:
        logger.warning("T3 SCHED_FIFO indisponible, politique courante conservee : %s", exc)
    try:
        yield
    finally:
        if previous is not None:
            try:
                os.sched_setscheduler(0, previous[0], previous[1])
            except OSError:
                logger.exception("T3 : impossible de restaurer la politique precedente")


def parse_line(line):
    """'id;type;origin;ts;payload' -> (type, origin, ts, dict payload)."""
    parts = line.rstrip("\n").split(";", 4)
    if len(parts) != 5:
        raise ValueError(f"Ligne invalide : {line!r}")
    _, msg_type, origin, ts, payload = parts
    fields = dict(kv.split("=", 1) for kv in payload.split(",") if "=" in kv)
    return int(msg_type), origin, int(ts), fields


def send(port, msg_type, payload):
    """Envoie un message (une connexion TCP par message, 3 essais, comme net_send en C)."""
    line = f"{next(_ids)};{msg_type};NODE_B;{time.time_ns()};{payload}\n"
    host = os.environ.get("AIRPORT_HOST", "127.0.0.1")
    for _ in range(3):
        try:
            with socket.create_connection((host, port), timeout=1.0) as conn:
                conn.sendall(line.encode())
            return True
        except OSError:
            time.sleep(0.02)
    return False


def update_context(fields):
    """Mémorise le contexte au sol reçu (file de sécurité, bus, météo, heure de pointe)."""
    unknown = set(fields) - CONTEXT_KEYS - CONTEXT_PROTOCOL_KEYS
    if unknown:
        raise ValueError(f"Champs de contexte inconnus : {', '.join(sorted(unknown))}")
    updates = {k: v for k, v in fields.items() if k in CONTEXT_KEYS}
    if "queue" in fields and "security_wait_min" not in updates:
        # attente = personnes x 0,1 min x facteur de ralentissement (documents de M1)
        factor = float(fields.get("factor", fields.get("slowdown", 1.0)))
        updates["security_wait_min"] = float(fields["queue"]) * 0.1 * factor
    if updates:
        with CONTEXT_LOCK:
            CONTEXT.update(updates)
        logger.info("Contexte mis à jour : %s", updates)


def on_flight_delay(fields, context_event=None):
    flight = fields.get("flight")
    if not flight:
        raise ValueError("FLIGHT_DELAY sans clé flight")
    features = {}
    with CONTEXT_LOCK:
        features.update(CONTEXT)
    received = {k: v for k, v in fields.items() if k not in ("flight", "src_ts", "revision", "drev")}
    if context_event is not None:
        # Le nouveau contexte au sol remplace les anciennes valeurs du message de vol.
        for key in CONTEXT_KEYS:
            if key in features:
                received.pop(key, None)
    if "delay" in received:
        if "delay_min" in received:
            raise ValueError("FLIGHT_DELAY contient à la fois delay et delay_min")
        received["delay_min"] = received.pop("delay")
    # les valeurs reçues dans le message l'emportent sur le reste
    features.update(received)
    logger.info("Donnees du vol %s : passagers=%s, marge=%s min, distance estimee=%s m",
                flight, features.get("connecting_pax"), features.get("scheduled_buffer_min"),
                features.get("gate_distance_m"))

    if _T3_C_LIBRARY is not None:
        risk, ms, cpu_ms = predict_c_t3(features)
        logger.info("T3 execution : thread POSIX cree en C")
    else:
        with t3_scheduling():
            start = time.perf_counter_ns()
            cpu_start = time.thread_time_ns()
            risk = predict(features)["risk"]
            cpu_ms = (time.thread_time_ns() - cpu_start) / 1_000_000
            ms = (time.perf_counter_ns() - start) / 1_000_000
    # En mode C, la mesure inclut le passage du callback et l'attente du GIL ;
    # elle ne comprend pas la reception ni l'envoi du message reseau.
    logger.info("T3 calcul %s : inference=%.3f ms cpu=%.3f ms D=%.0f ms%s "
                "(callback et attente GIL possibles, hors reception et envoi reseau)", flight, ms, cpu_ms,
                T3_DEADLINE_MS, " CALCUL DEPASSE" if ms > T3_DEADLINE_MS else "")

    payload = f"flight={flight},risk={risk:.2f}"
    if "revision" in fields:
        payload += f",revision={fields['revision']}"
    if "drev" in fields:
        payload += f",drev={fields['drev']}"
    if context_event is not None:
        payload += f",update=ctx,ctx={context_event}"
    elif CONTEXT_VERSION:
        payload += f",ctx={CONTEXT_VERSION}"
    if "buses_available" in features:
        payload += f",buses_available={features['buses_available']}"
    if "src_ts" in fields:
        payload += f",src_ts={fields['src_ts']}"
    ok = send(_C_PORT, EV_RISK_RESULT, payload)
    logger.info("RISK_RESULT %s risque=%.2f (inférence %.1f ms)%s",
                flight, risk, ms, "" if ok else " [ECHEC ENVOI]")
    return ok


def claim_message(key, payload):
    """Deduplication bornee ; ne remplace pas une garantie durable."""
    with SEEN_LOCK:
        if key in SEEN:
            if SEEN[key][0] != payload:
                logger.error("Identite de message en conflit : %s", key)
            return False
        if len(SEEN) >= SEEN_CAPACITY:
            completed = next((k for k, value in SEEN.items() if value[1]), None)
            if completed is None:
                logger.error("Cache de messages plein : message rejete")
                return False
            del SEEN[completed]
        SEEN[key] = (payload, False)
        return True


def finish_message(key, success):
    with SEEN_LOCK:
        if key not in SEEN:
            return
        if success:
            SEEN[key] = (SEEN[key][0], True)
        else:
            del SEEN[key]


def handle_line(line):
    global CONTEXT_VERSION
    key = None
    try:
        msg_type, origin, timestamp, fields = parse_line(line)
        parts = line.rstrip("\n").split(";", 4)
        key = (origin, int(parts[0]), timestamp)
        if not claim_message(key, (msg_type, parts[4])):
            return
        with FLIGHT_LOCK:
            if msg_type == EV_FLIGHT_DELAY:
                logger.info("RECU FLIGHT_DELAY de %s : %s", origin, fields)
                flight = fields.get("flight")
                old = FLIGHT_INPUTS.get(flight)
                revision = int(fields.get("revision", 0))
                drev = int(fields.get("drev", 0))
                if (flight, fields.get("src_ts")) in COMPLETED:
                    logger.info("Vol termine ignore : %s", flight)
                    success = True
                elif old is not None and (revision < int(old.get("revision", 0)) or
                                          drev < int(old.get("drev", 0))):
                    logger.info("Donnees de vol perimees ignorees : %s revision %s", flight, revision)
                    success = True
                else:
                    success = on_flight_delay(fields)
                    if flight:
                        FLIGHT_INPUTS[flight] = dict(fields)
            elif msg_type == EV_QUEUE_UPDATE:
                if timestamp <= CONTEXT_VERSION:
                    logger.info("Contexte perime ignore : %s", timestamp)
                else:
                    update_context(fields)
                    CONTEXT_VERSION = timestamp
                    for flight, data in list(FLIGHT_INPUTS.items()):
                        try:
                            on_flight_delay(data, context_event=timestamp)
                        except Exception:
                            logger.exception("Recalcul de contexte impossible pour %s", flight)
                success = True
            elif msg_type == 13:  # GROUP_ARRIVED : ce vol n'a plus besoin de recalculs.
                completed_key = (fields.get("flight"), fields.get("src_ts"))
                if all(completed_key):
                    COMPLETED[completed_key] = True
                    if len(COMPLETED) > SEEN_CAPACITY:
                        COMPLETED.popitem(last=False)
                cached = FLIGHT_INPUTS.get(fields.get("flight"))
                if cached and cached.get("src_ts") == fields.get("src_ts"):
                    FLIGHT_INPUTS.pop(fields.get("flight"), None)
                success = True
            else:
                logger.debug("Message de type %s ignoré", msg_type)
                success = True
        finish_message(key, success)
    except Exception as exc:                      # pas de réponse -> C bascule en repli
        if key is not None:
            finish_message(key, False)
        logger.error("Message non traité (%s) : %r", exc, line.strip())


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        for raw in self.rfile:                    # une ligne par message, jusqu'à la fermeture
            handle_line(raw.decode("utf-8", errors="replace"))


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 64


def main():
    global _C_PORT, _T3_FIFO_REQUESTED, _T3_C_LIBRARY
    parser = argparse.ArgumentParser(description="Nœud B (IA)")
    parser.add_argument("--port", type=int, default=PORT_NODE_B)
    parser.add_argument("--c-port", type=int, default=PORT_NODE_C)
    parser.add_argument("--rt-priority", action="store_true",
                        help="tenter SCHED_FIFO 70 pendant l'inference sur Linux")
    parser.add_argument("--c-t3", action="store_true",
                        help="executer l'inference dans un thread POSIX cree en C")
    args = parser.parse_args()
    _C_PORT = args.c_port
    _T3_FIFO_REQUESTED = args.rt_priority
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")

    if args.c_t3:
        _T3_C_LIBRARY = load_c_t3()

    load_model()                                  # échoue tout de suite si le modèle est absent
    try:                                          # échauffement : le 1er appel est plus lent
        predict({"delay_min": 10, "scheduled_buffer_min": 60})
    except Exception as exc:
        logger.warning("Échauffement impossible : %s", exc)
    with Server(("0.0.0.0", args.port), Handler) as server:
        logger.info("Nœud B prêt (port %d, résultats vers le port %d)", args.port, _C_PORT)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            logger.info("Arrêt du nœud B")


if __name__ == "__main__":
    main()
