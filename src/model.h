/*
 * Unsnarl - wait-for graph analysis for QNX message passing.
 * model.h: the portable snapshot model and analysis results.
 *
 * Everything in this header is plain C11 with no QNX dependency, so the same
 * analysis core runs on the QNX target (fed by the procfs collector) and on a
 * development host (fed by recorded snapshot files).
 *
 * SPDX-License-Identifier: MIT
 */
#ifndef UNSNARL_MODEL_H
#define UNSNARL_MODEL_H

#include <stdint.h>
#include <stddef.h>

#define US_NAME_MAX     48
#define US_MAX_THREADS  4096
#define US_MAX_PROCS    1024
#define US_MAX_PEDGES   2048    /* accumulated process-level send edges */
#define US_MAX_FINDINGS 256
#define US_MAX_CHAIN    16
#define US_MAX_CHANNELS 2048    /* server channels per snapshot */
#define US_MAX_HAZARDS  256     /* remembered no-inheritance channels */

#define US_CHF_FIXED_PRIORITY 0x0001u   /* = _NTO_CHF_FIXED_PRIORITY: no priority inheritance */
#define US_PROCNTO_PID        1         /* the kernel + process manager */
#define US_CHF_UNBLOCK        0x0002u   /* = _NTO_CHF_UNBLOCK: server is built to hold requests */

/* Thread states we distinguish. Names match QNX pidin vocabulary. */
typedef enum {
    ST_UNKNOWN = 0,
    ST_RUNNING, ST_READY,           /* making progress */
    ST_RECEIVE,                     /* server waiting for work: available */
    ST_SEND, ST_REPLY,              /* client waiting on a server process */
    ST_MUTEX, ST_JOIN,              /* waiting on a specific thread */
    ST_CONDVAR, ST_SEM,             /* waiting, no single owner (not analysable) */
    ST_NANOSLEEP, ST_SIGWAIT, ST_INTR, ST_STOPPED, ST_OTHER,
    ST__COUNT
} us_state_t;

const char *us_state_name(us_state_t s);
us_state_t  us_state_parse(const char *s);

typedef struct {
    int32_t   pid;
    int32_t   tid;
    char      name[US_NAME_MAX];   /* process name (basename of exefile) */
    uint8_t   prio;                /* current (possibly inherited) priority */
    uint8_t   rprio;               /* real (base) priority */
    us_state_t state;
    /* blocked-on information (meaning depends on state) */
    int32_t   on_pid;              /* SEND/REPLY: server pid; MUTEX/JOIN: owner pid */
    int32_t   on_tid;              /* MUTEX/JOIN: owner tid, 0 = unknown */
    int32_t   on_chid;             /* SEND/REPLY: channel id; RECEIVE: own chid */
    uint32_t  site;                /* where a blocked thread made the call: a return address in the
                                      process's own executable, as an offset into that file
                                      (resolve with addr2line on the unstripped binary); 0 = unknown */
} us_thread_t;

/* A server channel and its creation flags (DCMD_PROC_CHANNELS on QNX). */
typedef struct {
    int32_t   pid;
    int32_t   chid;
    uint32_t  flags;               /* US_CHF_FIXED_PRIORITY: receivers do not inherit */
} us_channel_t;

typedef struct {
    uint64_t     ts_ns;            /* CLOCK_MONOTONIC at capture */
    char         source[24];       /* "procfs", "fixture", ... */
    uint32_t     capture_us;       /* time the collector spent, 0 if unknown */
    int          nthreads;
    us_thread_t  t[US_MAX_THREADS];
    int          nchannels;
    us_channel_t ch[US_MAX_CHANNELS];
} us_snapshot_t;

typedef enum {
    F_DEADLOCK = 1,        /* cycle of blocked threads (proven stuck)          */
    F_STUCK_BEHIND,        /* blocked on a deadlocked set, not in the cycle    */
    F_LOST_REPLY,          /* REPLY-blocked on a process whose threads all wait
                              in RECEIVE: the server received and never replied */
    F_INVERSION,           /* waiter outranks the thread it ultimately waits on */
    F_LONG_BLOCK,          /* blocked longer than the configured threshold     */
    F_OWNER_UNKNOWN,       /* MUTEX wait whose owner could not be read         */
    F_LATENT_CYCLE,        /* cycle in the accumulated send graph (QNX send-
                              hierarchy violation) - a deadlock waiting to happen */
    F_RANK_VIOLATION,      /* send goes down/sideways in a declared hierarchy  */
    F_NO_INHERIT           /* a higher-priority client was seen calling a server
                              whose channel turns priority inheritance off
                              (_NTO_CHF_FIXED_PRIORITY): an inversion hazard,
                              remembered once seen                             */
} us_kind_t;

const char *us_kind_name(us_kind_t k);

typedef struct {
    us_kind_t kind;
    int       severity;              /* 3 critical, 2 warning, 1 info */
    int       nchain;                /* thread indices (snapshot) or proc pids */
    int32_t   chain_pid[US_MAX_CHAIN];
    int32_t   chain_tid[US_MAX_CHAIN];
    uint64_t  duration_ns;           /* for LONG_BLOCK / LOST_REPLY          */
    int       waiter_prio, root_prio;/* for INVERSION                        */
    char      detail[160];
} us_finding_t;

/* Accumulated process-level send edge ("A has been seen waiting on B"). */
typedef struct {
    int32_t  from_pid, to_pid;
    char     from_name[US_NAME_MAX], to_name[US_NAME_MAX];
    uint64_t first_ns, last_ns;
    uint32_t seen;
} us_pedge_t;

typedef struct { char name[US_NAME_MAX]; int rank; } us_rank_t;

/* A fixed-priority channel seen serving a client that outranks the server. */
typedef struct {
    int32_t  srv_pid, chid, cli_pid;
    int      srv_prio, cli_prio;
    char     srv_name[US_NAME_MAX], cli_name[US_NAME_MAX];
} us_hazard_t;

/* Long-lived analyser state carried between snapshots (watch mode). */
typedef struct {
    int         npedges;
    us_pedge_t  pedges[US_MAX_PEDGES];
    /* per-thread "blocked since" tracking keyed by (pid,tid,state,on_pid,on_tid) */
    int         nblk;
    struct { int32_t pid, tid, on_pid, on_tid; us_state_t st; uint64_t since; int live; } blk[US_MAX_THREADS];
    int         nranks;
    us_rank_t   ranks[128];
    uint64_t    long_block_ns;      /* threshold for F_LONG_BLOCK, 0 = off */
    uint64_t    sync_block_ns;      /* same for CONDVAR/SEM waits, 0 = off (default):
                                       idle worker pools wait on condvars forever */
    int         nhz;
    us_hazard_t hz[US_MAX_HAZARDS];
    uint64_t    nsnap;
} us_history_t;

typedef struct {
    int           nfind;
    us_finding_t  f[US_MAX_FINDINGS];
    int           nwaiting, ndeadlocked;
    char          verdict[16];      /* "OK", "RISK", "DEADLOCK", ... */
} us_report_t;

void us_history_init(us_history_t *h);
int  us_history_load_ranks(us_history_t *h, const char *path);

/* Analyse one snapshot, updating history. Deterministic: same snapshot
 * sequence in, same report out (this is what the host replay re-checks). */
void us_analyse(const us_snapshot_t *s, us_history_t *h, us_report_t *r);

#endif
