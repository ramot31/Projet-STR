/* Noeud A : reception des vols et attribution des portes (M6). */
#define _GNU_SOURCE
#include <pthread.h>
#include <signal.h>
#include <stdlib.h>
#include <unistd.h>
#include "net.h"
#include "resources.h"
#ifdef AIRPORT_RT
#include <stdatomic.h>
#include "msg_queue.h"
#include "rt_task.h"
#include "rt_time.h"
#include "ai_policy.h"
static msg_queue_t incoming_flights, outgoing_flights;
static msg_queue_t alert_queue;
static rt_task_t t1_task, alert_task;
static atomic_int rt_stop;
#endif

#define MAX_A_FLIGHTS 512
typedef struct {
    char id[16];
    int waiting;
    uint64_t src_ts;
    char gate[GATE_NAME_LEN];
    char payload[160];
    unsigned revision;
    unsigned delay_revision;
    uint64_t last_delay_ts;
    int completed;
    double risk;
    uint64_t risk_version;
    int ai_policy;
    uint64_t wait_order;
} a_flight_t;

static a_flight_t flights[MAX_A_FLIGHTS];
static int flight_count;
static uint64_t wait_sequence;
static pthread_mutex_t flight_mu = PTHREAD_MUTEX_INITIALIZER;
static volatile sig_atomic_t stop;

/* Catalogue unique de reference, lu au demarrage. La distance est une estimation
 * avant attribution, et non une distance mesuree entre deux portes connues. */
typedef struct { char id[16], aircraft[16], planned[8], connection[8]; int buffer, passengers; } flight_data_t;
static flight_data_t catalog[MAX_A_FLIGHTS];
static int catalog_count;
typedef struct { char from[8], to[8]; int distance; } distance_t;
static distance_t distances[256];
static int distance_count;
static int lookup_distance(const char *from, const char *to) {
    if (!strcmp(from, to)) return 0;
    for (int i = 0; i < distance_count; i++)
        if ((!strcmp(from, distances[i].from) && !strcmp(to, distances[i].to)) ||
            (!strcmp(to, distances[i].from) && !strcmp(from, distances[i].to))) return distances[i].distance;
    return -1;
}
static int load_distances(void) {
    const char *path = getenv("AIRPORT_GATE_DISTANCES_FILE");
    if (!path) path = "scenarios/gate_distances.csv";
    FILE *file = fopen(path, "r"); if (!file) { perror(path); return -1; }
    char line[256];
    while (fgets(line, sizeof line, file)) {
        if (line[0] == '#' || line[0] == '\n' || line[0] == '\r') continue;
        distance_t d;
        if (distance_count == 256 || sscanf(line, "%7[^,],%7[^,],%d", d.from, d.to, &d.distance) != 3 ||
            d.distance < 0 || lookup_distance(d.from, d.to) >= 0) {
            fprintf(stderr, "[A] distance invalide ou dupliquee : %s", line); fclose(file); return -1;
        }
        distances[distance_count++] = d;
    }
    fclose(file); return distance_count ? 0 : -1;
}
static int load_catalog(void) {
    const char *path = getenv("AIRPORT_FLIGHTS_FILE");
    if (!path) path = "scenarios/flights.csv";
    FILE *file = fopen(path, "r");
    if (!file) { perror(path); return -1; }
    char line[256];
    while (fgets(line, sizeof line, file)) {
        if (line[0] == '#' || line[0] == '\n' || line[0] == '\r') continue;
        flight_data_t data;
        if (catalog_count == MAX_A_FLIGHTS ||
            sscanf(line, "%15[^,],%d,%d,%7[^,],%7[^,],%15[^,\r\n]", data.id, &data.buffer,
                   &data.passengers, data.planned, data.connection, data.aircraft) != 6 ||
            data.buffer <= 0 || data.passengers < 0 || lookup_distance(data.planned, data.connection) < 0) {
            fprintf(stderr, "[A] catalogue invalide : %s", line); fclose(file); return -1;
        }
        for (int i = 0; i < catalog_count; i++) if (!strcmp(catalog[i].id, data.id)) {
            fprintf(stderr, "[A] vol duplique dans le catalogue : %s\n", data.id); fclose(file); return -1;
        }
        for (int i = 0; i < NB_GATES; i++) {
            const char *gate = gate_name_at(i);
            if (lookup_distance(gate, data.connection) < 0) {
                fprintf(stderr, "[A] distance manquante : %s -> %s\n", gate, data.connection);
                fclose(file); return -1;
            }
        }
        catalog[catalog_count++] = data;
    }
    fclose(file);
    if (!catalog_count) { fprintf(stderr, "[A] catalogue vide\n"); return -1; }
    return 0;
}
static const flight_data_t *find_data(const char *id) {
    for (int i = 0; i < catalog_count; i++) {
        size_t n = strlen(catalog[i].id);
        if (!strcmp(id, catalog[i].id)) return &catalog[i];
        /* Les copies --load utilisent le suffixe xN. */
        if (!strncmp(id, catalog[i].id, n) && id[n] == 'x' && id[n+1]) {
            const char *p = id + n + 1;
            while (*p >= '0' && *p <= '9') p++;
            if (!*p) return &catalog[i];
        }
    }
    return NULL;
}
static int reserve_best_gate(const char *id, char gate[GATE_NAME_LEN]) {
    const flight_data_t *data = find_data(id);
    if (!data) { fprintf(stderr, "[A] vol absent du catalogue : %s\n", id); return RES_INVALID; }
    int options[NB_GATES];
    for (int i = 0; i < NB_GATES; i++) options[i] = lookup_distance(gate_name_at(i), data->connection);
    int rc = gate_reserve_nearest(id, 0, options, gate);
    if (rc == RES_OK)
        printf("[A] PORTE CHOISIE %s -> %s distance vers %s : %d m\n",
               id, gate, data->connection, lookup_distance(gate, data->connection));
    return rc;
}
static int add_missing(char *payload, size_t capacity, const char *key, const char *val) {
    char existing[64];
    if (!kv_get(payload, key, existing, sizeof existing)) return 0;
    size_t len = strlen(payload);
    int n = snprintf(payload + len, capacity - len, ",%s=%s", key, val);
    return n < 0 || (size_t)n >= capacity - len ? -1 : 0;
}

static int replace_field(char *payload, size_t cap, const char *key, const char *value) {
    char copy[160], result[160] = "", *save = NULL;
    snprintf(copy, sizeof copy, "%s", payload);
    size_t keylen = strlen(key); int found = 0;
    for (char *s = strtok_r(copy, ",", &save); s; s = strtok_r(NULL, ",", &save)) {
        char field[80];
        if (!strncmp(s, key, keylen) && s[keylen] == '=') {
            int n = snprintf(field, sizeof field, "%s=%s", key, value);
            if (n < 0 || (size_t)n >= sizeof field) return -1;
            s = field; found = 1;
        }
        size_t len = strlen(result); int n = snprintf(result + len, sizeof result - len, "%s%s", len ? "," : "", s);
        if (n < 0 || (size_t)n >= sizeof result - len) return -1;
    }
    if (!found && add_missing(result, sizeof result, key, value)) return -1;
    if (strlen(result) >= cap) return -1;
    snprintf(payload, cap, "%s", result); return 0;
}

static int replace_distance(const char *payload, int distance, unsigned revision, char *out, size_t cap) {
    char copy[160], *save = NULL;
    snprintf(copy, sizeof copy, "%s", payload); out[0] = 0;
    for (char *s = strtok_r(copy, ",", &save); s; s = strtok_r(NULL, ",", &save)) {
        if (!strncmp(s, "gate_distance_m=", 16)) continue;
        size_t len = strlen(out); int n = snprintf(out + len, cap - len, "%s%s", len ? "," : "", s);
        if (n < 0 || (size_t)n >= cap - len) return -1;
    }
    size_t len = strlen(out);
    int n = snprintf(out + len, cap - len, ",gate_distance_m=%d,revision=%u", distance, revision);
    return n < 0 || (size_t)n >= cap - len ? -1 : 0;
}

static void send_assignment(const char *id, const char *gate, uint64_t src_ts) {
    message_t out; msg_init(&out, EV_GATE_ASSIGNED, "NODE_A");
    char stored[160] = ""; unsigned revision = 0; int distance = -1, stale = 0;
    pthread_mutex_lock(&flight_mu);
    for (int i = 0; i < flight_count; i++) if (!strcmp(flights[i].id, id)) {
        if (strcmp(gate, "NONE") && strcmp(flights[i].gate, gate)) stale = 1;
        if (strcmp(gate, "NONE") && !strcmp(flights[i].gate, gate)) {
            const flight_data_t *data = find_data(id);
            distance = data ? lookup_distance(gate, data->connection) : -1;
            if (distance >= 0 && flights[i].payload[0]) {
                revision = ++flights[i].revision;
                snprintf(stored, sizeof stored, "%s", flights[i].payload);
            }
        }
        break;
    }
    pthread_mutex_unlock(&flight_mu);
    if (stale) return;
    int n = src_ts ? snprintf(out.payload, sizeof out.payload, "flight=%s,gate=%s,src_ts=%llu",
                              id, gate, (unsigned long long)src_ts)
                   : snprintf(out.payload, sizeof out.payload, "flight=%s,gate=%s", id, gate);
    if (revision && n > 0 && (size_t)n < sizeof out.payload) {
        int extra = snprintf(out.payload + n, sizeof out.payload - n, ",revision=%u,distance=%d", revision, distance);
        if (extra < 0 || (size_t)extra >= sizeof out.payload - n) n = -1;
    }
    if (n < 0 || (size_t)n >= sizeof out.payload || net_send(PORT_NODE_C, &out))
        fprintf(stderr, "[A] echec envoi GATE_ASSIGNED vers C\n");
    printf("[A] GATE_ASSIGNED %s -> %s\n", id, gate); fflush(stdout);
    if (revision) {
        message_t prediction; msg_init(&prediction, EV_FLIGHT_DELAY, "NODE_A");
        if (replace_distance(stored, distance, revision, prediction.payload, sizeof prediction.payload) ||
            net_send(PORT_NODE_B, &prediction))
            fprintf(stderr, "[A] recalcul IA impossible pour %s revision %u\n", id, revision);
        else printf("[A] RECALCUL %s porte=%s distance=%d revision=%u\n", id, gate, distance, revision);
    } else if (strcmp(gate, "NONE") && stored[0]) {
        fprintf(stderr, "[A] distance introuvable pour %s porte %s\n", id, gate);
    }
}

/* Une porte devenue inutilisable ne reste pas attribuee a un vol en attente. */
static int invalidate_gate(const char *gate) {
    char id[16] = ""; uint64_t src = 0; unsigned rev = 0;
    pthread_mutex_lock(&flight_mu);
    int rc = gate_set_unavailable(gate);
    if (rc == RES_OK) for (int i = 0; i < flight_count; i++) {
        a_flight_t *f = &flights[i];
        if (!strcmp(f->gate, gate)) {
            if (!f->completed) { snprintf(id, sizeof id, "%s", f->id); src = f->src_ts; rev = ++f->revision; }
            gate_release(gate); f->gate[0] = 0;
            f->waiting = !f->completed;
            if (f->waiting) f->wait_order = ++wait_sequence;
            break;
        }
    }
    pthread_mutex_unlock(&flight_mu);
    if (id[0]) {
        message_t m; msg_init(&m, EV_GATE_ASSIGNED, "NODE_A");
        snprintf(m.payload, sizeof m.payload, "flight=%s,gate=NONE,src_ts=%llu,revision=%u",
                 id, (unsigned long long)src, rev);
        if (net_send(PORT_NODE_C, &m)) fprintf(stderr, "[A] echec notification porte indisponible %s\n", id);
        printf("[A] PORTE RETIREE %s gate=%s revision=%u\n", id, gate, rev); fflush(stdout);
    }
    return rc;
}

/* Reessaie les vols en attente sans bloquer la reception des autres messages. */
static void *retry_gates(void *arg) {
    (void)arg;
    while (!stop) {
        for (int step = 0; step < MAX_A_FLIGHTS && !stop; step++) {
            char id[16] = "", gate[GATE_NAME_LEN] = ""; uint64_t src = 0;
            pthread_mutex_lock(&flight_mu);
            int best = -1;
            for (int i = 0; i < flight_count; i++) if (flights[i].waiting) {
                int higher = best >= 0 && flights[i].ai_policy && flights[best].ai_policy &&
                             flights[i].risk > flights[best].risk;
                int equal = best >= 0 && (!flights[i].ai_policy || !flights[best].ai_policy ||
                                          flights[i].risk == flights[best].risk);
                if (best < 0 || higher || (equal && flights[i].wait_order < flights[best].wait_order)) best = i;
            }
            if (best >= 0 && reserve_best_gate(flights[best].id, gate) == RES_OK) {
                snprintf(flights[best].gate, sizeof flights[best].gate, "%s", gate);
                flights[best].waiting = 0; src = flights[best].src_ts;
                snprintf(id, sizeof id, "%s", flights[best].id);
            }
            pthread_mutex_unlock(&flight_mu);
            if (id[0]) send_assignment(id, gate, src);
            else break;
        }
        usleep(100000);
    }
    return NULL;
}

#ifdef AIRPORT_RT
static void process_message(const message_t *m, void *arg);
/* T1 surveille les vols toutes les 100 ms ; le reseau est traite ailleurs. */
static void t1_body(void *arg) {
    (void)arg; message_t m;
    while (mq_size(&incoming_flights) > 0 && mq_pop(&incoming_flights, &m) == 0) {
        if (mq_push(&outgoing_flights, &m, 0))
            fprintf(stderr, "[A] file de transmission pleine : retard rejete\n");
    }
}
static void *flight_sender(void *arg) {
    (void)arg; message_t m;
    while (mq_pop(&outgoing_flights, &m) == 0) process_message(&m, NULL);
    return NULL;
}
static void *alert_worker(void *arg) {
    (void)arg; message_t m;
    while (mq_pop(&alert_queue, &m) == 0) {
        uint64_t start = mono_ns(), cpu = thread_cpu_ns();
        char gate[16];
        if (kv_get(m.payload, "gate", gate, sizeof gate)) continue;
        int rc = invalidate_gate(gate);
        uint64_t end = mono_ns();
        int miss = rt_task_record(&alert_task, m.timestamp_ns, start, end, thread_cpu_ns() - cpu);
        printf("[A] GATE_UNAVAILABLE %s : %s\n", gate, rc == RES_OK ? "OK" : "INVALIDE");
        printf("[A] ALERTE %s : R=%.3f ms D=50 ms%s\n", gate,
               (double)(end - m.timestamp_ns) / 1e6, miss ? " DEPASSEE" : "");
        fflush(stdout);
    }
    return NULL;
}
static void *gate_job(void *arg) {
    process_message((const message_t *)arg, NULL);
    return NULL;
}
static void on_message(const message_t *m, void *arg) {
    if (m->type == EV_FLIGHT_DELAY) {
        if (mq_push(&incoming_flights, m, 0))
            fprintf(stderr, "[A] file T1 pleine : retard rejete\n");
    } else if (m->type == EV_GATE_UNAVAILABLE) {
        message_t alert = *m; alert.timestamp_ns = mono_ns();
        if (mq_push(&alert_queue, &alert, 0)) fprintf(stderr, "[A] file d'alertes pleine\n");
    } else if (m->type == EV_RECHERCHE_PORTE) {
        message_t request = *m;
        char policy_s[12], flight[16] = "?";
        policy_t policy = !kv_get(m->payload, "policy", policy_s, sizeof policy_s) &&
                          !strcmp(policy_s, "ai") ? POLICY_AI : POLICY_FIXED;
        int rank = (int)kv_get_long(m->payload, "rank", 0);
        double boost = m5_boost(kv_get_double(m->payload, "risk", 0.0), policy);
        int fifo = job_fifo_prio(policy, boost, rank), nice = job_nice(policy, boost, rank);
        kv_get(m->payload, "flight", flight, sizeof flight);
        printf("[A] TRAVAIL PORTE %s : %s %d\n", flight,
               rt_sched_fifo_active() ? "FIFO" : "nice", rt_sched_fifo_active() ? fifo : nice);
        fflush(stdout);
        pthread_t worker;
        if (rt_thread_start(&worker, fifo, nice, gate_job, &request) == 0) pthread_join(worker, NULL);
        else { fprintf(stderr, "[A] thread de porte impossible, traitement direct\n"); process_message(m, arg); }
    } else process_message(m, arg);
}
#define HANDLE_MESSAGE process_message
#else
#define HANDLE_MESSAGE process_message
static pthread_mutex_t g_delay_mu = PTHREAD_MUTEX_INITIALIZER;
static void process_message(const message_t *m, void *arg);
static void on_message(const message_t *m, void *arg) {
    if (m->type == EV_FLIGHT_DELAY) pthread_mutex_lock(&g_delay_mu);
    process_message(m, arg);
    if (m->type == EV_FLIGHT_DELAY) pthread_mutex_unlock(&g_delay_mu);
}
#endif

/* Appeler avec flight_mu verrouille. */
static a_flight_t *flight_get(const char *id) {
    for (int i = 0; i < flight_count; i++)
        if (!strcmp(flights[i].id, id)) return &flights[i];
    if (flight_count == MAX_A_FLIGHTS) return NULL;
    a_flight_t *f = &flights[flight_count++];
    memset(f, 0, sizeof *f);
    snprintf(f->id, sizeof f->id, "%s", id);
    return f;
}

static void HANDLE_MESSAGE(const message_t *m, void *arg) {
    (void)arg;
    char id[16], value[160];
    if (m->type == EV_GATE_UNAVAILABLE) {
        if (kv_get(m->payload, "gate", value, sizeof value)) return;
        int rc = invalidate_gate(value);
        printf("[A] GATE_UNAVAILABLE %s : %s\n", value, rc == RES_OK ? "OK" : "INVALIDE");
    } else if (m->type == EV_GATE_RELEASE) {
        if (kv_get(m->payload, "gate", value, sizeof value)) return;
        pthread_mutex_lock(&flight_mu);
        int rc = gate_release(value);
        if (rc == RES_OK) for (int i = 0; i < flight_count; i++)
            if (!strcmp(flights[i].gate, value)) flights[i].gate[0] = 0;
        pthread_mutex_unlock(&flight_mu);
        printf("[A] GATE_RELEASE %s : %s\n", value, rc == RES_OK ? "OK" : "INVALIDE");
    } else if (m->type == EV_FLIGHT_DELAY) {
        if (kv_get(m->payload, "flight", id, sizeof id) || !id[0] ||
            kv_get(m->payload, "delay", value, sizeof value)) return;
        char *end; long delay = strtol(value, &end, 10);
        if (!*value || *end || delay < 0 || delay > 100000) return;
        if (!kv_get(m->payload, "gate_distance_m", value, sizeof value) ||
            !kv_get(m->payload, "revision", value, sizeof value) ||
            !kv_get(m->payload, "drev", value, sizeof value)) {
            fprintf(stderr, "[A] distance ou revision fournie interdite pour %s\n", id); return;
        }
        pthread_mutex_lock(&flight_mu);
        a_flight_t *f = flight_get(id);
        if (f && f->completed) {
            pthread_mutex_unlock(&flight_mu);
            printf("[A] retard ignore pour %s : trajet termine\n", id); fflush(stdout); return;
        }
        if (f && f->payload[0]) {
            if (m->timestamp_ns < f->last_delay_ts) {
                pthread_mutex_unlock(&flight_mu); printf("[A] retard perime ignore pour %s\n", id); return;
            }
            char base[160], outbuf[160], delay_s[24], drev_s[24];
            snprintf(base, sizeof base, "%s", f->payload);
            const char *overrides[] = { "scheduled_buffer_min", "connecting_pax", "aircraft_type" };
            for (unsigned i = 0; i < sizeof overrides / sizeof overrides[0]; i++) {
                if (!kv_get(m->payload, overrides[i], value, sizeof value) &&
                    replace_field(base, sizeof base, overrides[i], value)) {
                    pthread_mutex_unlock(&flight_mu); fprintf(stderr, "[A] mise a jour invalide pour %s\n", id); return;
                }
            }
            snprintf(delay_s, sizeof delay_s, "%ld", delay);
            snprintf(drev_s, sizeof drev_s, "%u", f->delay_revision + 1);
            const flight_data_t *known = find_data(id);
            int distance = lookup_distance(f->gate[0] ? f->gate : known->planned, known->connection);
            char distance_s[24]; snprintf(distance_s, sizeof distance_s, "%d", distance);
            if (distance < 0 || replace_field(base, sizeof base, "delay", delay_s) ||
                replace_field(base, sizeof base, "drev", drev_s) ||
                replace_field(base, sizeof base, "gate_distance_m", distance_s) ||
                kv_get_long(base, "scheduled_buffer_min", -1) <= 0 ||
                kv_get_long(base, "scheduled_buffer_min", -1) > 100000 ||
                kv_get_long(base, "connecting_pax", -1) < 0 ||
                kv_get_long(base, "connecting_pax", -1) > 100000) {
                pthread_mutex_unlock(&flight_mu); fprintf(stderr, "[A] mise a jour trop longue ou distance absente pour %s\n", id); return;
            }
            if (f->revision ? replace_distance(base, distance, f->revision, outbuf, sizeof outbuf) :
                              (snprintf(outbuf, sizeof outbuf, "%s", base) < 0)) {
                pthread_mutex_unlock(&flight_mu); fprintf(stderr, "[A] mise a jour trop longue pour %s\n", id); return;
            }
            f->delay_revision++; f->last_delay_ts = m->timestamp_ns;
            snprintf(f->payload, sizeof f->payload, "%s", base);
            pthread_mutex_unlock(&flight_mu);
            message_t update; msg_init(&update, EV_FLIGHT_DELAY, "NODE_A");
            snprintf(update.payload, sizeof update.payload, "%s", outbuf);
            if (net_send(PORT_NODE_C, &update)) fprintf(stderr, "[A] echec mise a jour de %s vers C\n", id);
            if (net_send(PORT_NODE_B, &update)) fprintf(stderr, "[A] echec mise a jour de %s vers B\n", id);
            printf("[A] NOUVEAU RETARD %s retard=%ld drev=%s distance=%d\n", id, delay, drev_s, distance);
            fflush(stdout); return;
        }
        pthread_mutex_unlock(&flight_mu);
        if (!f) { fprintf(stderr, "[A] limite de vols atteinte\n"); return; }
        message_t out;
        msg_init(&out, EV_FLIGHT_DELAY, "NODE_A");
        int n;
        if (kv_get(m->payload, "src_ts", value, sizeof value) == 0)
            n = snprintf(out.payload, sizeof out.payload, "%s", m->payload);
        else
            n = snprintf(out.payload, sizeof out.payload, "%s,src_ts=%llu", m->payload,
                         (unsigned long long)m->timestamp_ns);
        if (n < 0 || (size_t)n >= sizeof out.payload) {
            fprintf(stderr, "[A] FLIGHT_DELAY trop long, non transmis\n"); return;
        }
        const flight_data_t *data = find_data(id);
        if (!data) { fprintf(stderr, "[A] vol absent du catalogue : %s\n", id); return; }
        char buffer[16], passengers[16], distance[16];
        snprintf(buffer, sizeof buffer, "%d", data->buffer);
        snprintf(passengers, sizeof passengers, "%d", data->passengers);
        snprintf(distance, sizeof distance, "%d", lookup_distance(data->planned, data->connection));
        if (add_missing(out.payload, sizeof out.payload, "scheduled_buffer_min", buffer) ||
            add_missing(out.payload, sizeof out.payload, "connecting_pax", passengers) ||
            add_missing(out.payload, sizeof out.payload, "gate_distance_m", distance) ||
            add_missing(out.payload, sizeof out.payload, "aircraft_type", data->aircraft)) {
            fprintf(stderr, "[A] donnees de vol trop longues pour %s\n", id); return;
        }
        if (kv_get_long(out.payload, "scheduled_buffer_min", -1) <= 0 ||
            kv_get_long(out.payload, "scheduled_buffer_min", -1) > 100000 ||
            kv_get_long(out.payload, "connecting_pax", -1) < 0 ||
            kv_get_long(out.payload, "connecting_pax", -1) > 100000 ||
            kv_get_long(out.payload, "gate_distance_m", -1) < 0) {
            fprintf(stderr, "[A] donnees de vol invalides : %s\n", id); return;
        }
        pthread_mutex_lock(&flight_mu);
        snprintf(f->payload, sizeof f->payload, "%s", out.payload);
        f->last_delay_ts = m->timestamp_ns;
        f->src_ts = kv_get_u64(out.payload, "src_ts", m->timestamp_ns);
        pthread_mutex_unlock(&flight_mu);
        /* Informer C d'abord : son timeout doit demarrer meme si B est absent. */
        if (net_send(PORT_NODE_C, &out)) fprintf(stderr, "[A] echec envoi vers C\n");
        if (net_send(PORT_NODE_B, &out)) fprintf(stderr, "[A] echec envoi vers B\n");
        printf("[A] FLIGHT_DELAY %s retard=%ld\n", id, delay);
    } else if (m->type == EV_GROUP_ARRIVED) {
        if (kv_get(m->payload, "flight", id, sizeof id)) return;
        uint64_t src = kv_get_u64(m->payload, "src_ts", 0);
        pthread_mutex_lock(&flight_mu);
        for (int i = 0; i < flight_count; i++) if (!strcmp(flights[i].id, id) && flights[i].src_ts == src) {
            flights[i].completed = 1; flights[i].waiting = 0; break;
        }
        pthread_mutex_unlock(&flight_mu);
    } else if (m->type == EV_PRIORITY_UPDATE) {
        if (kv_get(m->payload, "flight", id, sizeof id) || !id[0]) return;
        uint64_t version = kv_get_u64(m->payload, "ctx", 0);
        double risk = kv_get_double(m->payload, "risk", -1);
        if (!version || risk < 0 || risk > 1) return;
        pthread_mutex_lock(&flight_mu);
        a_flight_t *f = flight_get(id);
        if (f && version > f->risk_version) { f->risk = risk; f->risk_version = version; }
        pthread_mutex_unlock(&flight_mu);
        printf("[A] PRIORITE ACTUALISEE %s risque=%.3f pour attente de porte\n", id, risk);
    } else if (m->type == EV_RECHERCHE_PORTE) {
        if (kv_get(m->payload, "flight", id, sizeof id) || !id[0]) return;
        char gate[GATE_NAME_LEN] = "";
        pthread_mutex_lock(&flight_mu);
        a_flight_t *f = flight_get(id);
        if (f) {
            char policy[12] = "";
            if (!kv_get(m->payload, "policy", policy, sizeof policy)) f->ai_policy = !strcmp(policy, "ai");
            uint64_t version = kv_get_u64(m->payload, "ctx", 0);
            if (version >= f->risk_version) {
                f->risk = kv_get_double(m->payload, "risk", 0.0); f->risk_version = version;
            }
            if (!f->gate[0] && !f->waiting) {
                int rc = reserve_best_gate(id, f->gate);
                if (rc == RES_TIMEOUT) { f->waiting = 1; f->wait_order = ++wait_sequence; }
                else if (rc != RES_OK) fprintf(stderr, "[A] attribution impossible pour %s\n", id);
                f->src_ts = kv_get_u64(m->payload, "src_ts", 0);
            }
            snprintf(gate, sizeof gate, "%s", f->gate);
        }
        pthread_mutex_unlock(&flight_mu);
        send_assignment(id, gate[0] ? gate : "NONE", kv_get_u64(m->payload, "src_ts", 0));
    }
    fflush(stdout);
}

static void on_signal(int sig) { (void)sig; stop = 1; }

int main(void) {
    signal(SIGINT, on_signal); signal(SIGTERM, on_signal);
    if (load_distances() || load_catalog()) return 1;
    resources_init();
#ifdef AIRPORT_RT
    mq_init(&incoming_flights); mq_init(&outgoing_flights); mq_init(&alert_queue);
    const rt_task_def_t def = { "T1", "surveillance vols", "haute", RT_PERIODIC, 100, 100, PRIO_T1, 0 };
    const rt_task_def_t alert_def = { "ALR", "alerte porte", "critique", RT_SPORADIC, 0, 50, PRIO_ALERT, 0 };
    rt_task_init(&t1_task, &def);
    rt_task_init(&alert_task, &alert_def);
    rt_sched_setup(1, -1);
    printf("[A] mode T1 : %s\n", rt_sched_mode());
    rt_periodic_t periodic = { &t1_task, t1_body, NULL, &rt_stop, 0 };
    pthread_t monitor, sender, alert;
    if (pthread_create(&sender, NULL, flight_sender, NULL)) return 1;
    if (rt_thread_start(&alert, PRIO_ALERT, 0, alert_worker, NULL)) return 1;
    if (rt_thread_start(&monitor, PRIO_T1, 0, rt_periodic_main, &periodic)) return 1;
#endif
    pthread_t retry;
    if (pthread_create(&retry, NULL, retry_gates, NULL)) return 1;
    if (net_serve_start(PORT_NODE_A, on_message, NULL)) return 1;
    printf("[A] pret sur le port %d\n", PORT_NODE_A); fflush(stdout);
    while (!stop) pause();
    pthread_join(retry, NULL);
#ifdef AIRPORT_RT
    atomic_store(&rt_stop, 1);
    pthread_join(monitor, NULL);
    mq_close(&outgoing_flights);
    pthread_join(sender, NULL);
    mq_close(&alert_queue); pthread_join(alert, NULL);
    rt_task_t *tasks[] = { &t1_task, &alert_task };
    printf("[A] Mesures T1 distribue et alerte :\n");
    rt_task_print_table(stdout, tasks, 2);
#endif
    return 0;
}
