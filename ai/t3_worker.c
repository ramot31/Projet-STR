/* Execute le vrai predict Python dans un thread POSIX cree en C.
 * La fonction Python passee en callback conserve la responsabilite du modele. */
#define _GNU_SOURCE
#include <errno.h>
#include <pthread.h>
#include <sched.h>
#include <stdint.h>
#include <time.h>
#include "ai_policy.h"

typedef int (*t3_callback_t)(void);
typedef struct {
    uint64_t wall_ns, cpu_ns;
    int sched_error, callback_result;
} t3_result_t;
typedef struct { t3_callback_t callback; int want_fifo; t3_result_t *out; } t3_job_t;

static uint64_t read_ns(clockid_t clock_id) {
    struct timespec t;
    if (clock_gettime(clock_id, &t)) return 0;
    return (uint64_t)t.tv_sec * 1000000000ULL + (uint64_t)t.tv_nsec;
}

static void *t3_main(void *arg) {
    t3_job_t *job = arg;
    if (job->want_fifo) {
        struct sched_param params = { .sched_priority = PRIO_T3 };
        job->out->sched_error = pthread_setschedparam(pthread_self(), SCHED_FIFO, &params);
    }
    uint64_t start = read_ns(CLOCK_MONOTONIC), cpu = read_ns(CLOCK_THREAD_CPUTIME_ID);
    job->out->callback_result = job->callback();
    job->out->cpu_ns = read_ns(CLOCK_THREAD_CPUTIME_ID) - cpu;
    job->out->wall_ns = read_ns(CLOCK_MONOTONIC) - start;
    return NULL;
}

/* Bloque jusqu'a la fin de ce seul calcul ; renvoie une erreur pthread si la
 * creation ou la jointure echoue. Aucun thread de traitement n'est detache. */
int airport_t3_run(t3_callback_t callback, int want_fifo, t3_result_t *out) {
    if (!callback || !out) return EINVAL;
    *out = (t3_result_t){ 0 };
    t3_job_t job = { callback, want_fifo, out };
    pthread_t thread;
    int rc = pthread_create(&thread, NULL, t3_main, &job);
    if (rc) return rc;
    return pthread_join(thread, NULL);
}
