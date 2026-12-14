/*
 * knotlab - reproducible QNX message-passing failure scenarios for Unsnarl.
 *
 * One binary, many roles. When invoked through a copy named knot-<role>
 * (make lab creates them) it runs that role; when invoked as `knotlab
 * <scenario>` it spawns the roles that make up the scenario.
 *
 * Every role uses raw QNX Neutrino IPC: ChannelCreate / ConnectAttach /
 * MsgSend / MsgReceive / MsgReply. A robot-perception pipeline is the theme:
 *
 *      knot-ui  ->  knot-planner  ->  knot-fusion  ->  knot-lidar
 *                        |
 *                        +-------->  knot-logger
 *
 * Scenarios
 *   healthy    sends go up the hierarchy; every wait resolves
 *   latent     logger also queries planner (send cycle that has not locked yet)
 *   deadlock   same topology + a log-rotation handler that calls the planner
 *   inversion  fixed-priority server + CPU hog: priority is NOT inherited
 *   inherit    same load, default channel: the kernel inherits priority
 *   lostreply  a server "forgets" MsgReply for one request
 *   mutex      two threads take two mutexes in opposite order
 *
 * SPDX-License-Identifier: MIT
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <errno.h>
#include <unistd.h>

#ifndef __QNX__
int main(void)
{
    fprintf(stderr, "knotlab uses QNX Neutrino message passing and only runs on QNX.\n");
    return 1;
}
#else

#include <pthread.h>
#include <sched.h>
#include <signal.h>
#include <spawn.h>
#include <time.h>
#include <libgen.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <sys/neutrino.h>
#include <sys/syspage.h>

#define RENDEZVOUS "/tmp/knotlab"
#define MSG_WORK   0x4b01   /* above _IO_MAX: never confused with I/O messages */

typedef struct { uint16_t type; uint16_t pad; uint32_t seq; } knot_msg_t;

/* ---------------- role configuration (parsed from argv) ---------------- */
static const char *g_role;
static int   g_prio = 10;
static int   g_work_ms = -1;        /* -s: serve, work per request         */
static int   g_spin;                /* -S: work is CPU-bound (spin)        */
static int   g_fixed;               /* -F: _NTO_CHF_FIXED_PRIORITY channel */
static const char *g_down[4];       /* -d: downstream calls per request    */
static int   g_ndown;
static struct { const char *to; int period_ms; } g_cli[4];   /* -c to:period */
static int   g_ncli;
static const char *g_rot_to;        /* -L to:every  rotation bug           */
static int   g_rot_every;
static int   g_forget_after = -1;   /* -X n: never reply to request n+1    */
static int   g_hog;                 /* -H: duty-cycled CPU hog             */
static int   g_mutex;               /* -M: lock-order deadlock             */

static uint64_t now_ns(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ull + (uint64_t)ts.tv_nsec;
}

static void spin_ms(int ms)
{
    uint64_t cps = SYSPAGE_ENTRY(qtime)->cycles_per_sec;
    uint64_t end = ClockCycles() + cps * (uint64_t)ms / 1000u;
    while (ClockCycles() < end) { /* burn CPU at our current priority */ }
}

static void work(int ms)
{
    if (ms <= 0) return;
    if (g_spin) spin_ms(ms);
    else { struct timespec ts = { ms / 1000, (ms % 1000) * 1000000L }; nanosleep(&ts, NULL); }
}

static void set_prio(int prio)
{
    struct sched_param sp = { .sched_priority = prio };
    pthread_setschedparam(pthread_self(), SCHED_RR, &sp);
}

/* Publish "pid chid" so clients can ConnectAttach without a name server. */
static void publish(int chid)
{
    char path[128], tmp[140];
    mkdir(RENDEZVOUS, 0777);
    snprintf(path, sizeof path, RENDEZVOUS "/%s", g_role);
    snprintf(tmp, sizeof tmp, "%s.tmp", path);
    FILE *f = fopen(tmp, "w");
    if (!f) { perror(tmp); exit(1); }
    fprintf(f, "%d %d\n", getpid(), chid);
    fclose(f);
    rename(tmp, path);
}

static int connect_to(const char *role)
{
    char path[128];
    snprintf(path, sizeof path, RENDEZVOUS "/knot-%s", role);
    for (int tries = 0; tries < 200; tries++) {
        FILE *f = fopen(path, "r");
        int pid, chid;
        if (f && fscanf(f, "%d %d", &pid, &chid) == 2) {
            fclose(f);
            int coid = ConnectAttach(0, pid, chid, _NTO_SIDE_CHANNEL, 0);
            if (coid != -1) return coid;
        } else if (f) fclose(f);
        usleep(50000);
    }
    fprintf(stderr, "%s: cannot reach knot-%s\n", g_role, role);
    exit(1);
}

static int call(int coid, uint32_t seq)
{
    knot_msg_t m = { MSG_WORK, 0, seq }, r;
    return MsgSend(coid, &m, sizeof m, &r, sizeof r) == -1 ? -1 : 0;
}

/* ---------------- server ---------------- */
static void *server(void *arg)
{
    (void)arg;
    set_prio(g_prio);
    int chid = ChannelCreate(g_fixed ? _NTO_CHF_FIXED_PRIORITY : 0);
    if (chid == -1) { perror("ChannelCreate"); exit(1); }
    publish(chid);
    int down[4], rot = -1;
    for (int i = 0; i < g_ndown; i++) down[i] = connect_to(g_down[i]);
    if (g_rot_to) rot = connect_to(g_rot_to);
    uint32_t n = 0;
    for (;;) {
        knot_msg_t m;
        struct _msg_info info;
        int rcvid = MsgReceive(chid, &m, sizeof m, &info);
        if (rcvid == -1) { perror("MsgReceive"); continue; }
        if (rcvid == 0) continue;                       /* pulse */
        if (m.type != MSG_WORK) { MsgError(rcvid, ENOSYS); continue; }
        n++;
        work(g_work_ms);
        for (int i = 0; i < g_ndown; i++) call(down[i], n);
        if (rot >= 0 && g_rot_every > 0 && n % (uint32_t)g_rot_every == 0) {
            fprintf(stderr, "[%s] request %u: rotating log, asking knot-%s for config\n", g_role, n, g_rot_to);
            call(rot, n);                               /* the injected bug */
        }
        if (g_forget_after >= 0 && n == (uint32_t)g_forget_after + 1) {
            fprintf(stderr, "[%s] request %u: dropping it without MsgReply (injected bug)\n", g_role, n);
            continue;                                   /* rcvid leaked: client stays REPLY-blocked */
        }
        MsgReply(rcvid, EOK, &m, sizeof m);
    }
    return NULL;
}

/* ---------------- periodic client ---------------- */
static void *client(void *arg)
{
    int idx = (int)(intptr_t)arg;
    set_prio(g_prio);
    int coid = connect_to(g_cli[idx].to);
    uint64_t worst = 0, sum = 0; uint32_t n = 0, window = 0;
    uint64_t report_at = now_ns() + 5000000000ull;
    for (uint32_t seq = 1;; seq++) {
        uint64_t t0 = now_ns();
        if (call(coid, seq) == -1) { perror("MsgSend"); sleep(1); continue; }
        uint64_t dt = now_ns() - t0;
        if (dt > worst) worst = dt;
        sum += dt; n++; window++;
        if (now_ns() >= report_at) {
            printf("[%s -> knot-%s] prio %d  n=%u  mean %.2f ms  worst %.2f ms\n", g_role, g_cli[idx].to,
                   g_prio, window, sum / 1e6 / window, worst / 1e6);
            fflush(stdout);
            worst = sum = 0; window = 0;
            report_at += 5000000000ull;
        }
        struct timespec ts = { g_cli[idx].period_ms / 1000, (g_cli[idx].period_ms % 1000) * 1000000L };
        nanosleep(&ts, NULL);
    }
    return NULL;
}

/* ---------------- CPU hog: one spinner per CPU, 200 ms on / 50 ms off ---------------- */
static void *hog(void *arg)
{
    int cpu = (int)(intptr_t)arg;
    ThreadCtl(_NTO_TCTL_RUNMASK, (void *)(uintptr_t)(1u << cpu));
    set_prio(g_prio);
    for (;;) {
        spin_ms(200);
        struct timespec ts = { 0, 50000000L };
        nanosleep(&ts, NULL);
    }
    return NULL;
}

/* ---------------- lock-order deadlock ---------------- */
static pthread_mutex_t mA = PTHREAD_MUTEX_INITIALIZER, mB = PTHREAD_MUTEX_INITIALIZER;
static void *lock_ab(void *arg)
{
    int ab = (int)(intptr_t)arg;
    pthread_mutex_t *first = ab ? &mA : &mB, *second = ab ? &mB : &mA;
    for (;;) {
        pthread_mutex_lock(first);
        usleep(200000);                 /* widen the window so the race always hits */
        pthread_mutex_lock(second);
        pthread_mutex_unlock(second);
        pthread_mutex_unlock(first);
    }
    return NULL;
}

static int run_role(int argc, char **argv)
{
    int c;
    while ((c = getopt(argc, argv, "p:s:SFd:c:L:X:HM")) != -1) {
        switch (c) {
        case 'p': g_prio = atoi(optarg); break;
        case 's': g_work_ms = atoi(optarg); break;
        case 'S': g_spin = 1; break;
        case 'F': g_fixed = 1; break;
        case 'd': if (g_ndown < 4) g_down[g_ndown++] = optarg; break;
        case 'c': if (g_ncli < 4) {
                      char *col = strchr(optarg, ':');
                      g_cli[g_ncli].period_ms = col ? atoi(col + 1) : 500;
                      if (col) *col = 0;
                      g_cli[g_ncli++].to = optarg;
                  } break;
        case 'L': { char *col = strchr(optarg, ':');
                    g_rot_every = col ? atoi(col + 1) : 10;
                    if (col) *col = 0;
                    g_rot_to = optarg; } break;
        case 'X': g_forget_after = atoi(optarg); break;
        case 'H': g_hog = 1; break;
        case 'M': g_mutex = 1; break;
        default: return 2;
        }
    }
    set_prio(g_prio);
    pthread_t th;
    if (g_hog) {
        int ncpu = _syspage_ptr->num_cpu;
        for (int i = 0; i < ncpu && i < 32; i++) pthread_create(&th, NULL, hog, (void *)(intptr_t)i);
    }
    if (g_mutex) {
        pthread_create(&th, NULL, lock_ab, (void *)1);
        pthread_create(&th, NULL, lock_ab, (void *)0);
    }
    for (int i = 0; i < g_ncli; i++) pthread_create(&th, NULL, client, (void *)(intptr_t)i);
    if (g_work_ms >= 0) server(NULL);      /* server runs on the main thread */
    for (;;) pause();
}

/* ---------------- orchestrator ---------------- */
typedef struct { const char *name; const char *argv[12]; } role_t;
typedef struct { const char *scenario; const char *blurb; role_t roles[8]; } scenario_t;

#define PIPELINE_TAIL \
    { "knot-lidar",  { "-p", "12", "-s", "30", NULL } }, \
    { "knot-fusion", { "-p", "12", "-s", "5", "-d", "lidar", NULL } }

static const scenario_t scenarios[] = {
    { "healthy", "sends go up the hierarchy; every wait resolves", {
        PIPELINE_TAIL,
        { "knot-logger",  { "-p", "12", "-s", "15", NULL } },
        { "knot-planner", { "-p", "12", "-s", "5", "-d", "fusion", "-d", "logger", NULL } },
        { "knot-ui",      { "-p", "10", "-c", "planner:250", NULL } } } },
    { "latent", "logger queries planner from a second thread: a send cycle that has not locked up (yet)", {
        PIPELINE_TAIL,
        { "knot-logger",  { "-p", "12", "-s", "15", "-c", "planner:700", NULL } },
        { "knot-planner", { "-p", "12", "-s", "5", "-d", "fusion", "-d", "logger", NULL } },
        { "knot-ui",      { "-p", "10", "-c", "planner:250", NULL } } } },
    { "deadlock", "latent + the log-rotation handler calls planner while planner waits on logger", {
        PIPELINE_TAIL,
        { "knot-logger",  { "-p", "12", "-s", "15", "-c", "planner:700", "-L", "planner:40", NULL } },
        { "knot-planner", { "-p", "12", "-s", "5", "-d", "fusion", "-d", "logger", NULL } },
        { "knot-ui",      { "-p", "10", "-c", "planner:250", NULL } } } },
    { "flash", "latent's send cycle with no work anywhere: every wait lasts microseconds, invisible to sampling", {
        { "knot-lidar",   { "-p", "12", "-s", "0", NULL } },
        { "knot-fusion",  { "-p", "12", "-s", "0", "-d", "lidar", NULL } },
        { "knot-logger",  { "-p", "12", "-s", "0", "-c", "planner:1000", NULL } },
        { "knot-planner", { "-p", "12", "-s", "0", "-d", "fusion", "-d", "logger", NULL } },
        { "knot-ui",      { "-p", "10", "-c", "planner:250", NULL } } } },
    { "inversion", "fixed-priority server (prio 10) serves a prio-40 client while a prio-25 hog runs", {
        { "knot-fusion",  { "-p", "10", "-s", "20", "-S", "-F", NULL } },
        { "knot-hog",     { "-p", "25", "-H", NULL } },
        { "knot-ui",      { "-p", "40", "-c", "fusion:300", NULL } } } },
    { "inherit", "same load, default channel: the server inherits the client's priority", {
        { "knot-fusion",  { "-p", "10", "-s", "20", "-S", NULL } },
        { "knot-hog",     { "-p", "25", "-H", NULL } },
        { "knot-ui",      { "-p", "40", "-c", "fusion:300", NULL } } } },
    { "lostreply", "lidar drops request #6 without MsgReply", {
        { "knot-lidar",   { "-p", "12", "-s", "30", "-X", "5", NULL } },
        { "knot-fusion",  { "-p", "12", "-s", "5", "-d", "lidar", NULL } },
        { "knot-planner", { "-p", "12", "-s", "5", "-d", "fusion", NULL } },
        { "knot-ui",      { "-p", "10", "-c", "planner:250", NULL } } } },
    { "mutex", "two threads lock A->B and B->A", {
        { "knot-cam",     { "-p", "10", "-M", NULL } } } },
};
#define NSCEN (int)(sizeof scenarios / sizeof scenarios[0])

static pid_t g_kids[8];
static int   g_nkids;

static void stop_all(int sig)
{
    (void)sig;
    for (int i = 0; i < g_nkids; i++) kill(g_kids[i], SIGKILL);
    _exit(0);
}

int main(int argc, char **argv)
{
    const char *base = strrchr(argv[0], '/');
    base = base ? base + 1 : argv[0];
    if (strncmp(base, "knot-", 5) == 0) { g_role = base; return run_role(argc, argv); }

    if (argc < 2) {
        fprintf(stderr, "usage: knotlab <scenario>\n");
        for (int i = 0; i < NSCEN; i++) fprintf(stderr, "  %-10s %s\n", scenarios[i].scenario, scenarios[i].blurb);
        return 2;
    }
    const scenario_t *sc = NULL;
    for (int i = 0; i < NSCEN; i++) if (!strcmp(argv[1], scenarios[i].scenario)) sc = &scenarios[i];
    if (!sc) { fprintf(stderr, "knotlab: unknown scenario '%s'\n", argv[1]); return 2; }

    char dir[512];
    snprintf(dir, sizeof dir, "%s", argv[0]);
    char *d = strchr(argv[0], '/') ? dirname(dir) : ".";
    char cmd[640];
    snprintf(cmd, sizeof cmd, "rm -rf " RENDEZVOUS);
    system(cmd);

    signal(SIGINT, stop_all);
    signal(SIGTERM, stop_all);
    printf("knotlab: scenario '%s' - %s\n", sc->scenario, sc->blurb);
    for (int i = 0; i < 8 && sc->roles[i].name; i++) {
        char path[640];
        snprintf(path, sizeof path, "%s/%s", d, sc->roles[i].name);
        char *av[14]; int n = 0;
        av[n++] = path;
        for (int k = 0; k < 12 && sc->roles[i].argv[k]; k++) av[n++] = (char *)sc->roles[i].argv[k];
        av[n] = NULL;
        pid_t pid;
        if (posix_spawn(&pid, path, NULL, NULL, av, NULL) != 0) {
            fprintf(stderr, "knotlab: cannot spawn %s (did you run 'make lab'?)\n", path);
            stop_all(0);
        }
        g_kids[g_nkids++] = pid;
        printf("  spawned %-13s pid %d\n", sc->roles[i].name, pid);
    }
    printf("knotlab: running - inspect with 'unsnarl watch -p knot-' ; Ctrl-C stops every role\n");
    fflush(stdout);
    for (;;) { int st; if (wait(&st) == -1 && errno == ECHILD) break; }
    return 0;
}
#endif
