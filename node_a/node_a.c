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
} a_flight_t;

static a_flight_t flights[MAX_A_FLIGHTS];
static int flight_count;
static pthread_mutex_t flight_mu = PTHREAD_MUTEX_INITIALIZER;
static volatile sig_atomic_t stop;

static void send_assignment(const char *id, const char *gate, uint64_t src_ts) {
    message_t out; msg_init(&out, EV_GATE_ASSIGNED, "NODE_A");
    int n = src_ts ? snprintf(out.payload, sizeof out.payload, "flight=%s,gate=%s,src_ts=%llu",
                              id, gate, (unsigned long long)src_ts)
                   : snprintf(out.payload, sizeof out.payload, "flight=%s,gate=%s", id, gate);
    if (n < 0 || (size_t)n >= sizeof out.payload || net_send(PORT_NODE_C, &out))
        fprintf(stderr, "[A] echec envoi GATE_ASSIGNED vers C\n");
    printf("[A] GATE_ASSIGNED %s -> %s\n", id, gate); fflush(stdout);
}

/* Reessaie les vols en attente sans bloquer la reception des autres messages. */
static void *retry_gates(void *arg) {
    (void)arg;
    while (!stop) {
        for (int i = 0; i < MAX_A_FLIGHTS && !stop; i++) {
            char id[16] = "", gate[GATE_NAME_LEN] = ""; uint64_t src = 0;
            pthread_mutex_lock(&flight_mu);
            if (i >= flight_count) { pthread_mutex_unlock(&flight_mu); break; }
            if (flights[i].waiting &&
                gate_reserve(flights[i].id, 0, gate) == RES_OK) {
                snprintf(flights[i].gate, sizeof flights[i].gate, "%s", gate);
                flights[i].waiting = 0; src = flights[i].src_ts;
                snprintf(id, sizeof id, "%s", flights[i].id);
            }
            pthread_mutex_unlock(&flight_mu);
            if (id[0]) send_assignment(id, gate, src);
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
        int rc = gate_set_unavailable(gate);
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
#define HANDLE_MESSAGE on_message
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
        int rc = gate_set_unavailable(value);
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
        pthread_mutex_lock(&flight_mu);
        a_flight_t *f = flight_get(id);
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
        /* Informer C d'abord : son timeout doit demarrer meme si B est absent. */
        if (net_send(PORT_NODE_C, &out)) fprintf(stderr, "[A] echec envoi vers C\n");
        if (net_send(PORT_NODE_B, &out)) fprintf(stderr, "[A] echec envoi vers B\n");
        printf("[A] FLIGHT_DELAY %s retard=%ld\n", id, delay);
    } else if (m->type == EV_RECHERCHE_PORTE) {
        if (kv_get(m->payload, "flight", id, sizeof id) || !id[0]) return;
        char gate[GATE_NAME_LEN] = "";
        pthread_mutex_lock(&flight_mu);
        a_flight_t *f = flight_get(id);
        if (f) {
            if (!f->gate[0] && !f->waiting) {
                if (gate_reserve(id, 0, f->gate) != RES_OK) f->waiting = 1;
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
