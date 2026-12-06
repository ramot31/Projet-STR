#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdlib.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <unistd.h>
#include "net.h"

static const char *NAMES[] = { "", "FLIGHT_DELAY", "GATE_UNAVAILABLE", "QUEUE_UPDATE", "BUS_BREAKDOWN",
  "SECURITY_SLOWDOWN", "RISK_RESULT", "RECHERCHE_PORTE", "GATE_ASSIGNED", "TRAITER_GROUPE", "ACK", "HEARTBEAT", "GATE_RELEASE", "GROUP_ARRIVED", "PRIORITY_UPDATE", "CONTEXT_REQUEST", "GROUP_WAITING" };
#define NNAMES (int)(sizeof NAMES / sizeof NAMES[0])

const char *event_name(event_type_t t) { return (t > 0 && (int)t < NNAMES) ? NAMES[t] : "?"; }
int event_from_name(const char *n) { for (int i = 1; i < NNAMES; i++) if (!strcmp(NAMES[i], n)) return i; return -1; }

static uint64_t g_id = 0;
static pthread_mutex_t g_id_mu = PTHREAD_MUTEX_INITIALIZER;
void msg_init(message_t *m, event_type_t t, const char *origin) {
    memset(m, 0, sizeof *m);
    pthread_mutex_lock(&g_id_mu); m->id = ++g_id; pthread_mutex_unlock(&g_id_mu);
    m->type = t; m->timestamp_ns = now_ns();
    strncpy(m->origin, origin, sizeof m->origin - 1);
}

int kv_get(const char *p, const char *key, char *out, size_t n) {
    size_t kl = strlen(key);
    for (const char *s = p; s && *s; ) {
        if (!strncmp(s, key, kl) && s[kl] == '=') {
            const char *v = s + kl + 1; size_t i = 0;
            while (v[i] && v[i] != ',' && i + 1 < n) { out[i] = v[i]; i++; }
            out[i] = 0; return 0;
        }
        s = strchr(s, ','); if (s) s++;
    }
    return -1;
}
long kv_get_long(const char *p, const char *k, long d) { char b[48]; return kv_get(p, k, b, sizeof b) ? d : atol(b); }
double kv_get_double(const char *p, const char *k, double d) { char b[48]; return kv_get(p, k, b, sizeof b) ? d : atof(b); }
uint64_t kv_get_u64(const char *p, const char *k, uint64_t d) {
    char b[48], *end;
    if (kv_get(p, k, b, sizeof b) || b[0] < '0' || b[0] > '9') return d;
    errno = 0;
    unsigned long long value = strtoull(b, &end, 10);
    return errno || *end ? d : (uint64_t)value;
}

#define NET_TIMEOUT_MS 1000
/* La limite de connexion evite qu'un noeud distant bloque indefiniment. */
static int connect_with_timeout(int fd, const struct sockaddr_in *a) {
    int flags = fcntl(fd, F_GETFL, 0);
    if (flags < 0 || fcntl(fd, F_SETFL, flags | O_NONBLOCK) < 0) return -1;
    int rc = connect(fd, (const struct sockaddr *)a, sizeof *a);
    if (rc < 0 && errno == EINPROGRESS) {
        struct pollfd p = { .fd = fd, .events = POLLOUT };
        do { rc = poll(&p, 1, NET_TIMEOUT_MS); } while (rc < 0 && errno == EINTR);
        if (rc > 0) {
            int err = 0; socklen_t size = sizeof err;
            rc = getsockopt(fd, SOL_SOCKET, SO_ERROR, &err, &size);
            if (rc == 0 && err) { errno = err; rc = -1; }
        } else { if (rc == 0) errno = ETIMEDOUT; rc = -1; }
    }
    if (rc < 0) return -1;
    return fcntl(fd, F_SETFL, flags);
}

static int set_io_timeout(int fd) {
    struct timeval t = { .tv_sec = NET_TIMEOUT_MS / 1000,
                         .tv_usec = (NET_TIMEOUT_MS % 1000) * 1000 };
    return setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &t, sizeof t) ||
           setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &t, sizeof t) ? -1 : 0;
}

int net_send(int port, const message_t *m) {
    signal(SIGPIPE, SIG_IGN);
    char line[MSG_MAX]; int len = msg_format(m, line, sizeof line);
    if (len < 0 || (size_t)len >= sizeof line) { errno = EMSGSIZE; return -1; }
    const char *host = getenv("AIRPORT_HOST"); if (!host) host = "127.0.0.1";
    struct sockaddr_in a = { .sin_family = AF_INET, .sin_port = htons(port) };
    if (inet_pton(AF_INET, host, &a.sin_addr) != 1) { errno = EINVAL; return -1; }
    for (int attempt = 0; attempt < 3; attempt++) {
        int fd = socket(AF_INET, SOCK_STREAM, 0); if (fd < 0) return -1;
        if (set_io_timeout(fd) == 0 && connect_with_timeout(fd, &a) == 0) {
            size_t sent = 0;
            while (sent < (size_t)len) {
                ssize_t n = send(fd, line + sent, (size_t)len - sent, 0);
                if (n > 0) sent += (size_t)n;
                else if (n < 0 && errno == EINTR) continue;
                else break;
            }
            close(fd);
            if (sent == (size_t)len) return 0;
            /* Apres un envoi partiel la reception est incertaine : ne pas rejouer. */
            if (sent) return -1;
        } else close(fd);
        usleep(20000);
    }
    return -1;
}

typedef struct { int fd; msg_handler_t cb; void *arg; } conn_t;
typedef struct { int lfd; msg_handler_t cb; void *arg; } srv_t;

/* Memoire bornee, propre au processus : pas de garantie apres redemarrage.
 * Les demandes de ressources gardent leur gestion specifique de reponse. */
#define SEEN_CAPACITY 1024
static message_t seen[SEEN_CAPACITY];
static unsigned seen_count, seen_next;
static pthread_mutex_t seen_mu = PTHREAD_MUTEX_INITIALIZER;
static int should_deliver(const message_t *m) {
    int replay_request = m->type == EV_RECHERCHE_PORTE || m->type == EV_TRAITER_GROUPE;
    pthread_mutex_lock(&seen_mu);
    for (unsigned i = 0; i < seen_count; i++) {
        const message_t *s = &seen[i];
        if (s->id == m->id && s->timestamp_ns == m->timestamp_ns && !strcmp(s->origin, m->origin)) {
            int same = s->type == m->type && !strcmp(s->payload, m->payload);
            if (!same)
                fprintf(stderr, "[net] identite de message en conflit, ignoree\n");
            pthread_mutex_unlock(&seen_mu);
            /* Les demandes identiques atteignent le noeud qui rejoue sa reponse. */
            return same && replay_request;
        }
    }
    seen[seen_next] = *m;
    seen_next = (seen_next + 1) % SEEN_CAPACITY;
    if (seen_count < SEEN_CAPACITY) seen_count++;
    pthread_mutex_unlock(&seen_mu);
    return 1;
}

static void *conn_thread(void *p) {
    conn_t c = *(conn_t *)p; free(p);
    char buf[MSG_MAX], line[MSG_MAX]; size_t used = 0; int oversized = 0;
    (void)set_io_timeout(c.fd);
    for (;;) {
        ssize_t n = recv(c.fd, buf, sizeof buf, 0);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) break;
        for (ssize_t i = 0; i < n; i++) {
            if (buf[i] == '\n') {
                if (!oversized) {
                    message_t m; line[used] = 0;
                    if (msg_parse(line, &m) == 0 && should_deliver(&m)) c.cb(&m, c.arg);
                }
                used = 0; oversized = 0;
            } else if (!oversized) {
                if (buf[i] == '\0' || used + 1 >= sizeof line) oversized = 1;
                else line[used++] = buf[i];
            }
        }
    }
    close(c.fd);
    return NULL;
}
static void *accept_thread(void *p) {
    srv_t s = *(srv_t *)p; free(p);
    for (;;) {
        int fd = accept(s.lfd, NULL, NULL); if (fd < 0) continue;
        conn_t *c = malloc(sizeof *c);
        if (!c) { close(fd); continue; }
        *c = (conn_t){ fd, s.cb, s.arg };
        pthread_t t;
        if (pthread_create(&t, NULL, conn_thread, c)) { free(c); close(fd); continue; }
        pthread_detach(t);
    }
    return NULL;
}
int net_serve_start(int port, msg_handler_t cb, void *arg) {
    signal(SIGPIPE, SIG_IGN);
    int fd = socket(AF_INET, SOCK_STREAM, 0); int one = 1;
    if (fd < 0 || !cb) { if (fd >= 0) close(fd); return -1; }
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof one);
    struct sockaddr_in a = { .sin_family = AF_INET, .sin_port = htons(port), .sin_addr.s_addr = htonl(INADDR_ANY) };
    if (bind(fd, (struct sockaddr *)&a, sizeof a) < 0 || listen(fd, 64) < 0) { perror("bind/listen"); close(fd); return -1; }
    srv_t *s = malloc(sizeof *s); if (!s) { close(fd); return -1; }
    *s = (srv_t){ fd, cb, arg };
    pthread_t t;
    if (pthread_create(&t, NULL, accept_thread, s)) { free(s); close(fd); return -1; }
    pthread_detach(t);
    return 0;
}
