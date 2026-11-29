/* Repond a chaque message de mesure par un ACK via la bibliotheque commune. */
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>
#include "net.h"

static int ack_port;
static void echo(const message_t *m, void *unused) {
    (void)unused;
    message_t ack;
    msg_init(&ack, EV_ACK, "ECHO");
    snprintf(ack.payload, sizeof ack.payload, "seq=%llu", (unsigned long long)m->id);
    if (net_send(ack_port, &ack)) fprintf(stderr, "ACK echec seq=%llu\n", (unsigned long long)m->id);
}
int main(int argc, char **argv) {
    if (argc != 3) return 1;
    ack_port = atoi(argv[2]);
    if (net_serve_start(atoi(argv[1]), echo, NULL)) return 1;
    puts("READY"); fflush(stdout);
    for (;;) pause();
}
