/*
 * Unsnarl - unsnarl.c: command line entry point.
 *
 *   unsnarl snap   [-p prefix] [-r ranks]            one live snapshot, human report
 *   unsnarl watch  [-i ms] [-n count] [-p prefix] [-r ranks] [-l ms] [-c ms]
 *                  [-P prio] [-j] [-d] [-o rec.snap]  continuous analysis
 *   unsnarl replay FILE [-r ranks] [-l ms] [-c ms] [-t]  re-analyse recorded snapshots
 *
 *   -l ms  report SEND/REPLY/MUTEX/JOIN waits longer than this (default 2000)
 *   -c ms  also report CONDVAR/SEM waits longer than this (default off: idle
 *          worker pools legitimately wait on condition variables forever)
 *
 * On QNX, `watch` is driven by a kernel timer that delivers pulses to a
 * private channel, and `-d` publishes the latest report as a resource
 * manager at /dev/unsnarl (`cat /dev/unsnarl` from any shell on the target).
 *
 * SPDX-License-Identifier: MIT
 */
#include "io.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <pthread.h>
#include <errno.h>

#ifdef __QNX__
#include <sys/neutrino.h>
#include <sys/iofunc.h>
#include <sys/dispatch.h>
#include <sched.h>
#include <signal.h>
#include <time.h>
#endif

static us_snapshot_t g_snap;
static us_history_t  g_hist;
static us_report_t   g_rep;

static pthread_mutex_t g_text_lock;
static char   g_text[65536];
static size_t g_text_len;

static void usage(void)
{
    fprintf(stderr,
        "usage:\n"
        "  unsnarl snap   [-p prefix] [-r ranks]\n"
        "  unsnarl watch  [-i ms] [-n count] [-p prefix] [-r ranks] [-l ms] [-c ms] [-P prio] [-j] [-d] [-o rec.snap]\n"
        "  unsnarl replay FILE [-r ranks] [-l ms] [-c ms] [-t]\n");
}

static void publish_text(void)
{
    pthread_mutex_lock(&g_text_lock);
    g_text_len = us_format_text(g_text, sizeof g_text, &g_snap, &g_rep);
    if (g_text_len >= sizeof g_text) g_text_len = sizeof g_text - 1;
    pthread_mutex_unlock(&g_text_lock);
}

/* ------------------------------------------------------------------ */
#ifdef __QNX__

static resmgr_connect_funcs_t g_cfuncs;
static resmgr_io_funcs_t      g_iofuncs;
static iofunc_attr_t          g_attr;

static int io_read(resmgr_context_t *ctp, io_read_t *msg, RESMGR_OCB_T *ocb)
{
    int status = iofunc_read_verify(ctp, msg, ocb, NULL);
    if (status != EOK) return status;
    if ((msg->i.xtype & _IO_XTYPE_MASK) != _IO_XTYPE_NONE) return ENOSYS;

    pthread_mutex_lock(&g_text_lock);
    size_t off = (size_t)ocb->offset, n = 0;
    if (off < g_text_len) {
        n = g_text_len - off;
        if (n > (size_t)msg->i.nbytes) n = (size_t)msg->i.nbytes;
    }
    MsgReply(ctp->rcvid, (long)n, g_text + off, n);
    pthread_mutex_unlock(&g_text_lock);
    ocb->offset += (off_t)n;
    return _RESMGR_NOREPLY;
}

static void *resmgr_thread(void *arg)
{
    (void)arg;
    dispatch_t *dpp = dispatch_create();
    if (!dpp) { perror("unsnarl: dispatch_create"); return NULL; }
    resmgr_attr_t rattr;
    memset(&rattr, 0, sizeof rattr);
    rattr.nparts_max = 1;
    rattr.msg_max_size = 2048;
    iofunc_func_init(_RESMGR_CONNECT_NFUNCS, &g_cfuncs, _RESMGR_IO_NFUNCS, &g_iofuncs);
    g_iofuncs.read = io_read;
    iofunc_attr_init(&g_attr, S_IFNAM | 0444, NULL, NULL);
    if (resmgr_attach(dpp, &rattr, "/dev/unsnarl", _FTYPE_ANY, 0, &g_cfuncs, &g_iofuncs, &g_attr) == -1) {
        perror("unsnarl: resmgr_attach /dev/unsnarl (run as root)");
        return NULL;
    }
    dispatch_context_t *ctp = dispatch_context_alloc(dpp);
    for (;;) {
        if ((ctp = dispatch_block(ctp)) == NULL) { perror("unsnarl: dispatch_block"); break; }
        dispatch_handler(ctp);
    }
    return NULL;
}

/* Periodic sampling driven by a kernel timer pulse. */
typedef struct { int chid, coid; timer_t timer; } ticker_t;

static int ticker_start(ticker_t *tk, int period_ms)
{
    tk->chid = ChannelCreate(_NTO_CHF_PRIVATE);
    if (tk->chid == -1) return -1;
    tk->coid = ConnectAttach(0, 0, tk->chid, _NTO_SIDE_CHANNEL, 0);
    if (tk->coid == -1) return -1;
    struct sigevent ev;
    SIGEV_PULSE_INIT(&ev, tk->coid, SIGEV_PULSE_PRIO_INHERIT, _PULSE_CODE_MINAVAIL, 0);
    if (timer_create(CLOCK_MONOTONIC, &ev, &tk->timer) == -1) return -1;
    struct itimerspec its;
    its.it_value.tv_sec = period_ms / 1000;
    its.it_value.tv_nsec = (period_ms % 1000) * 1000000L;
    its.it_interval = its.it_value;
    return timer_settime(tk->timer, 0, &its, NULL);
}

static void ticker_wait(ticker_t *tk)
{
    struct _pulse p;
    MsgReceivePulse(tk->chid, &p, sizeof p, NULL);
}

static void set_priority(int prio)
{
    struct sched_param sp;
    memset(&sp, 0, sizeof sp);
    sp.sched_priority = prio;
    if (pthread_setschedparam(pthread_self(), SCHED_FIFO, &sp) != EOK)
        fprintf(stderr, "unsnarl: could not set priority %d\n", prio);
}

#endif /* __QNX__ */

/* ------------------------------------------------------------------ */

static int cmd_replay(int argc, char **argv)
{
    const char *file = NULL, *ranks = NULL;
    int text = 0;
    long lb = 2000, sb = 0;
    for (int i = 0; i < argc; i++) {
        if (!strcmp(argv[i], "-r") && i + 1 < argc) ranks = argv[++i];
        else if (!strcmp(argv[i], "-l") && i + 1 < argc) lb = atol(argv[++i]);
        else if (!strcmp(argv[i], "-c") && i + 1 < argc) sb = atol(argv[++i]);
        else if (!strcmp(argv[i], "-t")) text = 1;
        else if (argv[i][0] != '-' || !argv[i][1]) file = argv[i];   /* - is stdin */
        else { usage(); return 2; }
    }
    if (!file) { usage(); return 2; }
    FILE *fp = strcmp(file, "-") ? fopen(file, "r") : stdin;
    if (!fp) { perror(file); return 1; }
    us_history_init(&g_hist);
    g_hist.long_block_ns = (uint64_t)lb * 1000000ull;
    g_hist.sync_block_ns = sb > 0 ? (uint64_t)sb * 1000000ull : 0;
    if (ranks && us_history_load_ranks(&g_hist, ranks) != 0) { perror(ranks); return 1; }
    char pending[512]; int have = 0, worst = 0;
    while (us_read_snapshot(fp, &g_snap, &have, pending, sizeof pending)) {
        us_analyse(&g_snap, &g_hist, &g_rep);
        if (text) { publish_text(); fwrite(g_text, 1, g_text_len, stdout); }
        else us_write_json(stdout, &g_snap, &g_rep, &g_hist);
        if (fp == stdin) fflush(stdout);   /* streaming (live trace mode): one record at a time */
        int v = !strcmp(g_rep.verdict, "DEADLOCK") || !strcmp(g_rep.verdict, "INVERSION") ? 3
              : !strcmp(g_rep.verdict, "RISK") || !strcmp(g_rep.verdict, "INCOMPLETE") ? 1 : 0;
        if (v > worst) worst = v;
    }
    if (fp != stdin) fclose(fp);
    return worst;   /* exit status usable as a CI gate: 0 ok, 1 risk, 3 critical */
}

static int cmd_live(int watch, int argc, char **argv)
{
#ifdef __QNX__
    const char *prefix = NULL, *ranks = NULL, *rec = NULL;
    int period = 200, count = watch ? -1 : 1, json = 0, dev = 0, prio = 30;
    long lb = 2000, sb = 0;
    for (int i = 0; i < argc; i++) {
        if (!strcmp(argv[i], "-p") && i + 1 < argc) prefix = argv[++i];
        else if (!strcmp(argv[i], "-c") && i + 1 < argc) sb = atol(argv[++i]);
        else if (!strcmp(argv[i], "-r") && i + 1 < argc) ranks = argv[++i];
        else if (!strcmp(argv[i], "-i") && i + 1 < argc) period = atoi(argv[++i]);
        else if (!strcmp(argv[i], "-n") && i + 1 < argc) count = atoi(argv[++i]);
        else if (!strcmp(argv[i], "-l") && i + 1 < argc) lb = atol(argv[++i]);
        else if (!strcmp(argv[i], "-P") && i + 1 < argc) prio = atoi(argv[++i]);
        else if (!strcmp(argv[i], "-o") && i + 1 < argc) rec = argv[++i];
        else if (!strcmp(argv[i], "-j")) json = 1;
        else if (!strcmp(argv[i], "-d")) dev = 1;
        else { usage(); return 2; }
    }
    if (period < 10) period = 10;
    us_history_init(&g_hist);
    g_hist.long_block_ns = (uint64_t)lb * 1000000ull;
    g_hist.sync_block_ns = sb > 0 ? (uint64_t)sb * 1000000ull : 0;
    if (ranks && us_history_load_ranks(&g_hist, ranks) != 0) { perror(ranks); return 1; }
    FILE *recf = rec ? fopen(rec, "w") : NULL;
    if (rec && !recf) { perror(rec); return 1; }

    set_priority(prio);
    if (dev) {
        pthread_t th;
        pthread_create(&th, NULL, resmgr_thread, NULL);
    }
    ticker_t tk;
    if (watch && ticker_start(&tk, period) == -1) { perror("unsnarl: timer"); return 1; }

    char last[16] = "";
    for (int n = 0; count < 0 || n < count; n++) {
        if (watch && n) ticker_wait(&tk);
        if (us_capture(&g_snap, prefix) != 0) { perror("unsnarl: capture"); return 1; }
        us_analyse(&g_snap, &g_hist, &g_rep);
        publish_text();
        if (recf) { us_write_snapshot_text(recf, &g_snap); fflush(recf); }
        if (json) { us_write_json(stdout, &g_snap, &g_rep, &g_hist); fflush(stdout); }
        else if (!watch || strcmp(last, g_rep.verdict)) {
            pthread_mutex_lock(&g_text_lock);
            fwrite(g_text, 1, g_text_len, json ? stderr : stdout);
            pthread_mutex_unlock(&g_text_lock);
            fflush(stdout);
        }
        snprintf(last, sizeof last, "%s", g_rep.verdict);
    }
    if (recf) fclose(recf);
    return 0;
#else
    (void)watch; (void)argc; (void)argv;
    return us_capture(&g_snap, NULL) == 0 ? 0 : 1;
#endif
}

int main(int argc, char **argv)
{
    pthread_mutexattr_t ma;
    pthread_mutexattr_init(&ma);
    pthread_mutexattr_setprotocol(&ma, PTHREAD_PRIO_INHERIT);
    pthread_mutex_init(&g_text_lock, &ma);

    if (argc < 2) { usage(); return 2; }
    if (!strcmp(argv[1], "replay")) return cmd_replay(argc - 2, argv + 2);
    if (!strcmp(argv[1], "snap"))   return cmd_live(0, argc - 2, argv + 2);
    if (!strcmp(argv[1], "watch"))  return cmd_live(1, argc - 2, argv + 2);
    usage();
    return 2;
}
