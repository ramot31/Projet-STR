/* Serveur de test de la bibliotheque TCP, pas un noeud de production. */
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>
#include "net.h"

static void received(const message_t *m, void *arg) {
    (void)arg;
    printf("MESSAGE %llu %s\n", (unsigned long long)m->id, m->payload);
    fflush(stdout);
}

int main(int argc, char **argv) {
    if (argc != 2 || net_serve_start(atoi(argv[1]), received, NULL)) return 1;
    puts("READY"); fflush(stdout);
    for (;;) pause();
}
