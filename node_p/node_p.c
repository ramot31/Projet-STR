/* node_p.c - Noeud Passagers (M4), port 5004 : file de securite, groupes de correspondance, bus.
 *
 * Entrees :  SIM --QUEUE_UPDATE queue=N-->            P   (taille de la file de securite)
 *            SIM --SECURITY_SLOWDOWN factor=K-->      P   (attente x K)
 *            SIM --BUS_BREAKDOWN buses=N-->           P   (capacite des bus ramenee a N)
 *            C   --TRAITER_GROUPE flight,conn,level,src_ts--> P
 * Sorties :  P --ACK flight,bus,status,wait_ms,src_ts--> C   (status = OK | NO_BUS)
 *            P --QUEUE_UPDATE queue,security_wait_min,buses_available--> B   (contexte du modele IA, cles de ai/node_b.py)
 *
 * Concurrence : les threads reseau deposent les groupes dans un moniteur borne.
 * Tant qu'aucun bus n'est libre, les groupes restent dans la file, reordonnables
 * par risque en mode IA. La selection et la reservation sont faites ensemble ;
 * un trajet commence n'est pas interrompu. Un delai d'attente expire renvoie NO_BUS. */
#define _GNU_SOURCE
#include <pthread.h>
#include <signal.h>
#include <stdarg.h>
#include <stdlib.h>
#include <errno.h>
#include <unistd.h>
#include "fallback.h"
#include "msg_queue.h"
#include "net.h"
#include "resources.h"
#ifdef AIRPORT_RT
#include <stdatomic.h>
#include "rt_task.h"
#include "ai_policy.h"
static rt_task_t t2_task;
static atomic_int rt_stop;
static int t2_queue, t2_buses;
static double t2_wait;
#endif

#define MAX_WORKERS 64
#define PUSH_TIMEOUT_MS 200
#define REQUEST_CACHE_SIZE 512

static int    g_workers = 8;
static int    g_trip_ms = 300;
static int    g_bus_timeout_ms = -1;   /* attente sans limite, sauf delai explicite */
static double g_throughput = 10.0;      /* pax/min : 120 en file -> 12 min, comme l'enonce */
static int    g_idle_ms = 0;

typedef struct {
    int    queue;
    double slowdown;
    int    has_weather;
    char   weather[24];
    int    has_peak;
    int    peak_hour;
} security_t;

static security_t g_sec = { 0, 1.0, 0, "", 0, 0 };
static struct { int ok, no_bus, rejected, inflight; double wait_sum_ms, wait_max_ms; } g_stats;
static uint64_t g_t0, g_last_msg;
static volatile sig_atomic_t g_stop;
static msg_queue_t g_q;
static uint64_t g_queued_at[MQ_CAPACITY];
typedef struct { char flight[16]; double risk; uint64_t version; } priority_entry_t;
static priority_entry_t g_priorities[REQUEST_CACHE_SIZE];
static pthread_mutex_t g_mu = PTHREAD_MUTEX_INITIALIZER, g_logmu = PTHREAD_MUTEX_INITIALIZER;
static pthread_mutex_t g_context_mu = PTHREAD_MUTEX_INITIALIZER;
static void say(const char *fmt, ...);

static uint64_t monotonic_ms(void) {
    struct timespec ts; clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000 + (uint64_t)ts.tv_nsec / 1000000;
}
/* g_q.mu protege la file et les priorites mises a jour. */
static priority_entry_t *priority_for(const char *flight, int create) {
    priority_entry_t *empty = NULL;
    for (int i = 0; i < REQUEST_CACHE_SIZE; i++) {
        if (!strcmp(g_priorities[i].flight, flight)) return &g_priorities[i];
        if (!g_priorities[i].flight[0] && !empty) empty = &g_priorities[i];
    }
    if (create && empty) { snprintf(empty->flight, sizeof empty->flight, "%s", flight); return empty; }
    return NULL;
}
static int enqueue_group(const message_t *m) {
    struct timespec deadline; clock_gettime(CLOCK_REALTIME, &deadline);
    deadline.tv_nsec += PUSH_TIMEOUT_MS * 1000000L;
    if (deadline.tv_nsec >= 1000000000L) { deadline.tv_sec++; deadline.tv_nsec -= 1000000000L; }
    pthread_mutex_lock(&g_q.mu);
    int rc = 0;
    while (g_q.count == MQ_CAPACITY && !g_q.closed && rc == 0)
        rc = pthread_cond_timedwait(&g_q.not_full, &g_q.mu, &deadline);
    if (g_q.closed || g_q.count == MQ_CAPACITY) { pthread_mutex_unlock(&g_q.mu); return -1; }
    int pos = (g_q.head + g_q.count) % MQ_CAPACITY;
    g_q.buf[pos] = *m; g_queued_at[pos] = monotonic_ms(); g_q.count++;
    pthread_cond_broadcast(&g_q.not_empty); pthread_mutex_unlock(&g_q.mu); return 0;
}
/* Un worker ne retire un groupe qu'apres avoir obtenu un bus, afin que tous
 * les groupes qui attendent restent reordonnables. Les ties restent FIFO. */
static int take_group(message_t *out, int *bus, double *risk, double *wait_ms) {
    pthread_mutex_lock(&g_q.mu);
    for (;;) {
        if (!g_q.count && g_q.closed) { pthread_mutex_unlock(&g_q.mu); return -1; }
        uint64_t now = monotonic_ms(); int expired = -1, best = -1; double best_risk = -1;
        for (int i = 0; i < g_q.count; i++) {
            int pos = (g_q.head + i) % MQ_CAPACITY; message_t *m = &g_q.buf[pos];
            if (g_bus_timeout_ms > 0 && now - g_queued_at[pos] >= (uint64_t)g_bus_timeout_ms) {
                expired = i; break;
            }
            char flight[16] = "", policy[12] = "";
            kv_get(m->payload, "flight", flight, sizeof flight);
            kv_get(m->payload, "policy", policy, sizeof policy);
            priority_entry_t *p = priority_for(flight, 0);
            uint64_t base = kv_get_u64(m->payload, "ctx", 0);
            double r = p && p->version > base ? p->risk : kv_get_double(m->payload, "risk", 0.0);
            if (strcmp(policy, "ai")) r = 0.0;
            if (best < 0 || r > best_risk) { best = i; best_risk = r; }
        }
        int selected = expired, reserved = 0;
        if (selected < 0 && best >= 0 && bus_reserve(0, &reserved) == RES_OK) selected = best;
        if (selected < 0 && g_bus_timeout_ms == 0 && best >= 0) selected = best;
        if (selected < 0 && g_q.closed && best >= 0) selected = best;
        if (selected >= 0) {
            int pos = (g_q.head + selected) % MQ_CAPACITY;
            *out = g_q.buf[pos]; *bus = reserved;
            *wait_ms = (double)(now - g_queued_at[pos]);
            char flight[16] = ""; kv_get(out->payload, "flight", flight, sizeof flight);
            priority_entry_t *p = priority_for(flight, 0);
            uint64_t base = kv_get_u64(out->payload, "ctx", 0);
            *risk = p && p->version > base ? p->risk : kv_get_double(out->payload, "risk", 0.0);
            say("FILE BUS : selection %s risque=%.3f %s", flight, *risk,
                reserved ? "bus reserve" : "delai expire");
            for (int i = selected; i + 1 < g_q.count; i++) {
                int dst = (g_q.head + i) % MQ_CAPACITY, src = (g_q.head + i + 1) % MQ_CAPACITY;
                g_q.buf[dst] = g_q.buf[src]; g_queued_at[dst] = g_queued_at[src];
            }
            g_q.count--; pthread_cond_signal(&g_q.not_full);
            pthread_mutex_unlock(&g_q.mu); return 0;
        }
        struct timespec wake; clock_gettime(CLOCK_REALTIME, &wake); wake.tv_nsec += 20000000L;
        if (wake.tv_nsec >= 1000000000L) { wake.tv_sec++; wake.tv_nsec -= 1000000000L; }
        pthread_cond_timedwait(&g_q.not_empty, &g_q.mu, &wake);
    }
}

/* Memoire bornee des demandes. Un ACK termine peut etre rejoue sans reserver
 * un second bus. La cle inclut l'horodatage pour distinguer les redemarrages. */
typedef struct { int state; message_t request, ack; } request_entry_t;
static request_entry_t g_requests[REQUEST_CACHE_SIZE];
static pthread_mutex_t g_request_mu = PTHREAD_MUTEX_INITIALIZER;
static unsigned g_request_next;

static int same_request(const message_t *a, const message_t *b) {
    return a->id == b->id && a->timestamp_ns == b->timestamp_ns &&
           !strcmp(a->origin, b->origin);
}

/* 0 = nouveau, 1 = en cours, 2 = ACK memorise, -1 = plein, -2 = cle en conflit. */
static int claim_request(const message_t *m, message_t *ack) {
    int candidate = -1, rc = -1;
    pthread_mutex_lock(&g_request_mu);
    for (unsigned i = 0; i < REQUEST_CACHE_SIZE; i++) {
        request_entry_t *e = &g_requests[i];
        if (e->state && same_request(&e->request, m)) {
            if (strcmp(e->request.payload, m->payload)) rc = -2;
            else if (e->state == 2) { *ack = e->ack; rc = 2; }
            else rc = 1;
            goto done;
        }
    }
    for (unsigned i = 0; i < REQUEST_CACHE_SIZE; i++) {
        unsigned pos = (g_request_next + i) % REQUEST_CACHE_SIZE;
        if (g_requests[pos].state != 1) { candidate = (int)pos; break; }
    }
    if (candidate >= 0) {
        request_entry_t *e = &g_requests[candidate];
        e->request = *m; e->state = 1;
        g_request_next = ((unsigned)candidate + 1) % REQUEST_CACHE_SIZE;
        rc = 0;
    }
done:
    pthread_mutex_unlock(&g_request_mu);
    return rc;
}

static void finish_request(const message_t *m, const message_t *ack) {
    pthread_mutex_lock(&g_request_mu);
    for (unsigned i = 0; i < REQUEST_CACHE_SIZE; i++) {
        request_entry_t *e = &g_requests[i];
        if (e->state == 1 && same_request(&e->request, m)) {
            if (ack) { e->ack = *ack; e->state = 2; }
            else e->state = 0;
            break;
        }
    }
    pthread_mutex_unlock(&g_request_mu);
}

static void say(const char *fmt, ...) {
    pthread_mutex_lock(&g_logmu);
    if (!g_t0) g_t0 = now_ns();
    printf("[P +%8.1f ms] ", (now_ns() - g_t0) / 1e6);
    va_list ap; va_start(ap, fmt); vprintf(fmt, ap); va_end(ap);
    printf("\n"); fflush(stdout);
    pthread_mutex_unlock(&g_logmu);
}

/* attente estimee au controle de securite = variable "security_wait_min" du vecteur d'entree de l'IA */
static double security_wait_min_locked(void) { return g_sec.queue / g_throughput * g_sec.slowdown; }

#ifdef AIRPORT_RT
/* T2 observe les ressources de P sans faire d'entree-sortie reseau. */
static void t2_body(void *arg) {
    (void)arg;
    pthread_mutex_lock(&g_mu);
    t2_queue = g_sec.queue;
    t2_wait = security_wait_min_locked();
    pthread_mutex_unlock(&g_mu);
    t2_buses = buses_free_count();
}
#endif

static void publish_context(void) {
    pthread_mutex_lock(&g_context_mu);
    pthread_mutex_lock(&g_mu);
    int queue = g_sec.queue; double wait = security_wait_min_locked();
    int has_w = g_sec.has_weather, has_p = g_sec.has_peak, peak = g_sec.peak_hour;
    char weather[24]; snprintf(weather, sizeof weather, "%s", g_sec.weather);
    pthread_mutex_unlock(&g_mu);
    message_t o; msg_init(&o, EV_QUEUE_UPDATE, "NODE_P");
    int n = snprintf(o.payload, sizeof o.payload, "queue=%d,security_wait_min=%.1f,buses_available=%d",
                     queue, wait, buses_free_count());
    if (has_w && n > 0 && (size_t)n < sizeof o.payload)
        n += snprintf(o.payload + n, sizeof o.payload - n, ",weather=%s", weather);
    if (has_p && n > 0 && (size_t)n < sizeof o.payload)
        snprintf(o.payload + n, sizeof o.payload - n, ",peak_hour=%d", peak);
    if (net_send(PORT_NODE_B, &o)) say("B injoignable : contexte (file=%d, attente=%.1f min) non transmis", queue, wait);
    pthread_mutex_unlock(&g_context_mu);
}

typedef struct { message_t m; int bus; double risk, wait_ms; } group_job_t;
static void handle_group(const group_job_t *job) {
    const message_t *m = &job->m;
    char flight[16], level[12], status[8];
    kv_get(m->payload, "flight", flight, sizeof flight);
    if (kv_get(m->payload, "level", level, sizeof level)) snprintf(level, sizeof level, "?");
    long conn = kv_get_long(m->payload, "conn", 0);
    unsigned long long src = (unsigned long long)kv_get_u64(m->payload, "src_ts", 0);

    int bus = job->bus, rc = bus ? RES_OK : RES_TIMEOUT;
    double wait_ms = job->wait_ms;
    risk_level_t current_level = risk_to_level(job->risk);
    snprintf(level, sizeof level, "%s", current_level == RISK_CRITICAL ? "CRITIQUE" :
             current_level == RISK_MEDIUM ? "MOYEN" : "FAIBLE");

    snprintf(status, sizeof status, "%s", rc == RES_OK ? "OK" : "NO_BUS");
    message_t ack; msg_init(&ack, EV_ACK, "NODE_P");
    snprintf(ack.payload, sizeof ack.payload, "flight=%s,bus=%d,status=%s,wait_ms=%.1f,src_ts=%llu,req=%llu", flight, bus, status, wait_ms, src, (unsigned long long)m->id);
    finish_request(m, &ack);
    net_send(PORT_NODE_C, &ack);

    pthread_mutex_lock(&g_mu);
    if (rc == RES_OK) g_stats.ok++; else g_stats.no_bus++;
    g_stats.wait_sum_ms += wait_ms; if (wait_ms > g_stats.wait_max_ms) g_stats.wait_max_ms = wait_ms;
    pthread_mutex_unlock(&g_mu);

    if (rc != RES_OK) {
        say("GROUPE %s (%ld correspondances, %s) : AUCUN BUS apres %.0f ms -> attente d'une nouvelle decision", flight, conn, level, wait_ms);
        publish_context(); return;
    }
    say("GROUPE %s (%ld correspondances, %s) : bus %d obtenu apres %.1f ms d'attente (bus libres restants : %d)", flight, conn, level, bus, wait_ms, buses_free_count());
    publish_context(); /* une reservation modifie aussi le nombre de bus libres */
    usleep((useconds_t)g_trip_ms * 1000);
    bus_release(bus);
    pthread_mutex_lock(&g_q.mu); pthread_cond_broadcast(&g_q.not_empty); pthread_mutex_unlock(&g_q.mu);
    say("GROUPE %s : arrive, bus %d libere", flight, bus);
    /* Le projet ne dispose pas d'un service externe de notification : on
     * simule celle-ci et on signale explicitement la fin du trajet a C. */
    message_t arrival; msg_init(&arrival, EV_GROUP_ARRIVED, "NODE_P");
    snprintf(arrival.payload, sizeof arrival.payload, "flight=%s,bus=%d,src_ts=%llu,notification=simulee", flight, bus, src);
    if (net_send(PORT_NODE_C, &arrival)) say("ECHEC notification simulee de %s vers C", flight);
    else say("NOTIFICATION SIMULEE : trajet termine pour %s", flight);
    if (net_send(PORT_NODE_B, &arrival)) say("B injoignable : fin de trajet %s non transmise", flight);
    if (net_send(PORT_NODE_A, &arrival)) say("A injoignable : fin de trajet %s non transmise", flight);
    publish_context();
}

#ifdef AIRPORT_RT
static void *priority_group(void *arg) {
    handle_group((const group_job_t *)arg);
    return NULL;
}
#endif
static void *worker(void *arg) {
    (void)arg; group_job_t job;
    while (take_group(&job.m, &job.bus, &job.risk, &job.wait_ms) == 0) {
#ifdef AIRPORT_RT
        message_t m = job.m;
        char policy_name[12], flight[16] = "?";
        double risk = job.risk;
        int rank = (int)kv_get_long(m.payload, "rank", 0);
        policy_t policy = !kv_get(m.payload, "policy", policy_name, sizeof policy_name) &&
                          !strcmp(policy_name, "ai") ? POLICY_AI : POLICY_FIXED;
        double boost = m5_boost(risk, policy);
        int fifo_prio = job_fifo_prio(policy, boost, rank);
        int nice = job_nice(policy, boost, rank);
        kv_get(m.payload, "flight", flight, sizeof flight);
        say("TRAVAIL VOL %s : politique %s, %s %d", flight, policy == POLICY_AI ? "IA" : "fixe",
            rt_sched_fifo_active() ? "FIFO" : "nice", rt_sched_fifo_active() ? fifo_prio : nice);
        pthread_t thread;
        if (rt_thread_start(&thread, fifo_prio, nice, priority_group, &job) == 0)
            pthread_join(thread, NULL);
        else {
            say("Creation du thread de vol impossible : traitement par le worker");
            handle_group(&job);
        }
#else
        handle_group(&job);
#endif
        pthread_mutex_lock(&g_mu); g_stats.inflight--; pthread_mutex_unlock(&g_mu);
    }
    return NULL;
}

static void on_msg(const message_t *m, void *arg) {
    (void)arg;
    pthread_mutex_lock(&g_mu); g_last_msg = now_ns(); pthread_mutex_unlock(&g_mu);
    switch (m->type) {
    case EV_QUEUE_UPDATE: {
        char q_s[24], w_s[24], p_s[24];
        int has_q = !kv_get(m->payload, "queue", q_s, sizeof q_s);
        int has_w = !kv_get(m->payload, "weather", w_s, sizeof w_s);
        int has_p = !kv_get(m->payload, "peak_hour", p_s, sizeof p_s);
        long q = has_q ? kv_get_long(m->payload, "queue", -1) : -1;
        long p = has_p ? kv_get_long(m->payload, "peak_hour", -1) : -1;
        int valid_w = has_w && (!strcmp(w_s, "normal") || !strcmp(w_s, "rain") || !strcmp(w_s, "strong_wind"));
        int valid_p = has_p && (p == 0 || p == 1);
        if ((has_q && q < 0) || (has_w && !valid_w) || (has_p && !valid_p) || (!has_q && !has_w && !has_p)) {
            say("QUEUE_UPDATE invalide ignore (%s)", m->payload); break;
        }
        pthread_mutex_lock(&g_mu);
        if (has_q) g_sec.queue = (int)q;
        if (valid_w) { snprintf(g_sec.weather, sizeof g_sec.weather, "%s", w_s); g_sec.has_weather = 1; }
        if (valid_p) { g_sec.peak_hour = (int)p; g_sec.has_peak = 1; }
        double w = security_wait_min_locked();
        int cur_q = g_sec.queue;
        pthread_mutex_unlock(&g_mu);
        if (has_q) say("FILE DE SECURITE : %d personnes -> attente estimee %.1f min", cur_q, w);
        if (valid_w || valid_p) say("CONTEXTE SOL : meteo=%s, pointe=%s", valid_w ? w_s : "-", valid_p ? p_s : "-");
        publish_context(); break; }
    case EV_SECURITY_SLOWDOWN: {
        double f = kv_get_double(m->payload, "factor", 0.0);
        if (f < 1.0) { say("SECURITY_SLOWDOWN invalide ignore (%s)", m->payload); break; }
        pthread_mutex_lock(&g_mu); g_sec.slowdown = f; double w = security_wait_min_locked(); pthread_mutex_unlock(&g_mu);
        say("CONTROLE RALENTI x%.1f -> attente estimee %.1f min", f, w);
        publish_context(); break; }
    case EV_BUS_BREAKDOWN: {
        int cap = bus_set_capacity((int)kv_get_long(m->payload, "buses", buses_capacity() - 1));
        say("PANNE DE BUS : capacite %d bus (libres : %d)", cap, buses_free_count());
        publish_context(); break; }
    case EV_TRAITER_GROUPE: {
        message_t saved_ack;
        int claim = claim_request(m, &saved_ack);
        if (claim == 2) {
            say("DOUBLON TRAITER_GROUPE : renvoi de l'ACK memorise");
            if (net_send(PORT_NODE_C, &saved_ack)) say("echec renvoi ACK");
            break;
        }
        if (claim != 0) {
            say("TRAITER_GROUPE non ajoute : %s", claim == 1 ? "doublon en cours" :
                claim == -2 ? "identifiant en conflit" : "memoire de demandes pleine");
            break;
        }
        pthread_mutex_lock(&g_mu); g_stats.inflight++; pthread_mutex_unlock(&g_mu);
        if (enqueue_group(m)) {     /* echec bruyant, jamais de perte silencieuse */
            finish_request(m, NULL);
            pthread_mutex_lock(&g_mu); g_stats.inflight--; g_stats.rejected++; pthread_mutex_unlock(&g_mu);
            say("FILE PLEINE : TRAITER_GROUPE rejete (%s)", m->payload);
            char flight[16] = ""; kv_get(m->payload, "flight", flight, sizeof flight);
            message_t rejected; msg_init(&rejected, EV_ACK, "NODE_P");
            snprintf(rejected.payload, sizeof rejected.payload, "flight=%s,status=REJECT,req=%llu",
                     flight, (unsigned long long)m->id);
            if (net_send(PORT_NODE_C, &rejected)) say("Echec confirmation rejet pour %s", flight);
        } else {
            char flight[16] = ""; kv_get(m->payload, "flight", flight, sizeof flight);
            message_t waiting; msg_init(&waiting, EV_GROUP_WAITING, "NODE_P");
            snprintf(waiting.payload, sizeof waiting.payload, "flight=%s,req=%llu",
                     flight, (unsigned long long)m->id);
            if (net_send(PORT_NODE_C, &waiting)) say("Echec confirmation d'attente pour %s", flight);
        }
        break;
    }
    case EV_PRIORITY_UPDATE: {
        char flight[16] = "";
        if (kv_get(m->payload, "flight", flight, sizeof flight) || !flight[0]) break;
        uint64_t version = kv_get_u64(m->payload, "ctx", 0);
        double risk = kv_get_double(m->payload, "risk", -1);
        if (!version || risk < 0.0 || risk > 1.0) break;
        pthread_mutex_lock(&g_q.mu);
        priority_entry_t *p = priority_for(flight, 1);
        if (p && version > p->version) { p->version = version; p->risk = risk; }
        pthread_cond_broadcast(&g_q.not_empty);
        pthread_mutex_unlock(&g_q.mu);
        if (p) say("PRIORITE ACTUALISEE %s risque=%.3f : appliquee si groupe encore en attente", flight, risk);
        else say("PRIORITE non memorisee : capacite atteinte pour %s", flight);
        break;
    }
    case EV_CONTEXT_REQUEST: publish_context(); break;
    default: say("message ignore : %s (%s)", event_name(m->type), m->payload);
    }
}

static void summary(void) {
    pthread_mutex_lock(&g_mu);
    int n = g_stats.ok + g_stats.no_bus;
    printf("\n=========== RESUME NOEUD P ===========\n");
    printf("Groupes traites : %d (bus obtenu : %d, sans bus : %d, rejetes : %d)\n", n, g_stats.ok, g_stats.no_bus, g_stats.rejected);
    printf("Attente d'un bus : moyenne %.1f ms, max %.1f ms | bus en etat : %d/%d | file de securite : %d pers. (x%.1f)\n",
           n ? g_stats.wait_sum_ms / n : 0.0, g_stats.wait_max_ms, buses_capacity(), NB_BUSES, g_sec.queue, g_sec.slowdown);
    pthread_mutex_unlock(&g_mu);
}

static void on_sig(int s) { (void)s; g_stop = 1; }

static int usage(const char *p) {
    fprintf(stderr, "usage: %s [--workers N] [--trip-ms N] [--bus-timeout-ms N] [--throughput PAX_PAR_MIN] [--idle-exit S]\n", p);
    return 1;
}

int main(int argc, char **argv) {
    for (int i = 1; i < argc; i++) {
        if (i + 1 >= argc) return usage(argv[0]);
        if (!strcmp(argv[i], "--workers")) g_workers = atoi(argv[++i]);
        else if (!strcmp(argv[i], "--trip-ms")) g_trip_ms = atoi(argv[++i]);
        else if (!strcmp(argv[i], "--bus-timeout-ms")) g_bus_timeout_ms = atoi(argv[++i]);
        else if (!strcmp(argv[i], "--throughput")) g_throughput = atof(argv[++i]);
        else if (!strcmp(argv[i], "--idle-exit")) g_idle_ms = (int)(atof(argv[++i]) * 1000);
        else return usage(argv[0]);
    }
    if (g_workers < 1 || g_workers > MAX_WORKERS || g_trip_ms < 0 || g_throughput <= 0) return usage(argv[0]);

    signal(SIGINT, on_sig); signal(SIGTERM, on_sig);
    resources_init(); mq_init(&g_q);
#ifdef AIRPORT_RT
    const rt_task_def_t def = { "T2", "surveillance files", "moyenne", RT_PERIODIC, 500, 500, PRIO_T2, 1 };
    rt_task_init(&t2_task, &def);
    rt_sched_setup(1, -1);
    printf("[P] mode T2 : %s\n", rt_sched_mode());
    rt_periodic_t periodic = { &t2_task, t2_body, NULL, &rt_stop, 0 };
    pthread_t monitor;
    if (rt_thread_start(&monitor, PRIO_T2, 1, rt_periodic_main, &periodic)) return 1;
#endif
    pthread_t w[MAX_WORKERS];
    for (int i = 0; i < g_workers; i++) pthread_create(&w[i], NULL, worker, NULL);
    if (net_serve_start(PORT_NODE_P, on_msg, NULL)) return 1;
    say("Noeud P pret (port %d) : %d bus, %d workers, trajet %d ms, debit securite %.0f pers/min", PORT_NODE_P, buses_capacity(), g_workers, g_trip_ms, g_throughput);

    while (!g_stop) {
        usleep(100000);
        pthread_mutex_lock(&g_mu);
        int handled = g_stats.ok + g_stats.no_bus + g_stats.rejected > 0;
        int idle = g_idle_ms && handled && g_stats.inflight == 0 && (now_ns() - g_last_msg) / 1000000 > (uint64_t)g_idle_ms;
        pthread_mutex_unlock(&g_mu);
        if (idle) break;
    }
    mq_close(&g_q);                              /* les workers finissent les groupes deja recus */
    for (int i = 0; i < g_workers; i++) pthread_join(w[i], NULL);
#ifdef AIRPORT_RT
    atomic_store(&rt_stop, 1);
    pthread_join(monitor, NULL);
    printf("[P] dernier releve T2 : file=%d attente=%.1f min bus_libres=%d\n", t2_queue, t2_wait, t2_buses);
    rt_task_t *tasks[] = { &t2_task };
    printf("[P] Mesures T2 distribue :\n");
    rt_task_print_table(stdout, tasks, 1);
#endif
    summary();
    return 0;
}
