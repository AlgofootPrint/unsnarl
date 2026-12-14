/*
 * Unsnarl - analyse.c: portable wait-for graph analysis.
 *
 * Model (documented in docs/ANALYSIS.md, mirrored line-for-line by the
 * independent host implementation in host/unsnarl.py):
 *
 *   A thread is WAITING if it is SEND/REPLY (waits on a server *process*) or
 *   MUTEX/JOIN (waits on one owner *thread*).
 *
 *   targets(t): SEND/REPLY -> every thread of the server process (OR-model:
 *   any free server thread could make progress, so we never over-report);
 *   MUTEX/JOIN -> the owner thread, if it could be identified.
 *
 *   Deadlocked set D = greatest fixed point of
 *       t in D  <=>  t is WAITING, targets(t) != {} and targets(t) subset of D.
 *   Every thread in D provably cannot make progress from this state.
 *   Cycles are the strongly connected components of D; the rest of D is
 *   "stuck behind" a cycle.
 *
 * SPDX-License-Identifier: MIT
 */
#include "model.h"
#include <string.h>
#include <stdio.h>
#include <stdlib.h>
#include <ctype.h>

static const char *state_names[ST__COUNT] = {
    "UNKNOWN", "RUNNING", "READY", "RECEIVE", "SEND", "REPLY", "MUTEX",
    "JOIN", "CONDVAR", "SEM", "NANOSLEEP", "SIGWAIT", "INTR", "STOPPED", "OTHER"
};

const char *us_state_name(us_state_t s)
{
    return (s >= 0 && s < ST__COUNT) ? state_names[s] : "UNKNOWN";
}

us_state_t us_state_parse(const char *s)
{
    for (int i = 0; i < ST__COUNT; i++)
        if (strcmp(s, state_names[i]) == 0) return (us_state_t)i;
    return ST_UNKNOWN;
}

const char *us_kind_name(us_kind_t k)
{
    switch (k) {
    case F_DEADLOCK:       return "DEADLOCK";
    case F_STUCK_BEHIND:   return "STUCK_BEHIND";
    case F_LOST_REPLY:     return "LOST_REPLY";
    case F_INVERSION:      return "INVERSION";
    case F_LONG_BLOCK:     return "LONG_BLOCK";
    case F_OWNER_UNKNOWN:  return "OWNER_UNKNOWN";
    case F_LATENT_CYCLE:   return "LATENT_CYCLE";
    case F_RANK_VIOLATION: return "RANK_VIOLATION";
    case F_NO_INHERIT:     return "NO_INHERIT";
    }
    return "?";
}

void us_history_init(us_history_t *h)
{
    memset(h, 0, sizeof *h);
    h->long_block_ns = 2000ull * 1000000ull;
}

int us_history_load_ranks(us_history_t *h, const char *path)
{
    FILE *fp = fopen(path, "r");
    if (!fp) return -1;
    char line[256];
    while (fgets(line, sizeof line, fp) && h->nranks < 128) {
        char name[US_NAME_MAX]; int rank;
        char *p = line;
        while (isspace((unsigned char)*p)) p++;
        if (*p == '#' || *p == 0) continue;
        if (sscanf(p, "%47s %d", name, &rank) == 2) {
            snprintf(h->ranks[h->nranks].name, US_NAME_MAX, "%s", name);
            h->ranks[h->nranks].rank = rank;
            h->nranks++;
        }
    }
    fclose(fp);
    return 0;
}

/* ------------------------------------------------------------------ */

static int is_waiting(us_state_t s)
{
    return s == ST_SEND || s == ST_REPLY || s == ST_MUTEX || s == ST_JOIN;
}

/* Waits with no single owner: timed, never part of the wait-for graph. */
static int is_sync_wait(us_state_t s)
{
    return s == ST_CONDVAR || s == ST_SEM;
}

/* Scratch space for one analysis pass (static: the analyser is not reentrant). */
static int  g_n;
static int  g_tstart[US_MAX_THREADS], g_tcount[US_MAX_THREADS];
static int  g_tlist[US_MAX_THREADS * 8];
static int  g_tlist_n;
static char g_inD[US_MAX_THREADS];

/* Flags of a server channel, or -1 if the snapshot carries no channel table for it. */
static long chan_flags(const us_snapshot_t *s, int32_t pid, int32_t chid)
{
    for (int c = 0; c < s->nchannels; c++)
        if (s->ch[c].pid == pid && s->ch[c].chid == chid) return (long)s->ch[c].flags;
    return -1;
}

static int find_thread(const us_snapshot_t *s, int32_t pid, int32_t tid)
{
    for (int i = 0; i < s->nthreads; i++)
        if (s->t[i].pid == pid && s->t[i].tid == tid) return i;
    return -1;
}

static void build_targets(const us_snapshot_t *s)
{
    g_n = s->nthreads;
    g_tlist_n = 0;
    for (int i = 0; i < g_n; i++) {
        const us_thread_t *t = &s->t[i];
        g_tstart[i] = g_tlist_n;
        g_tcount[i] = 0;
        if (t->state == ST_SEND || t->state == ST_REPLY) {
            for (int j = 0; j < g_n; j++)
                if (s->t[j].pid == t->on_pid && g_tlist_n < (int)(sizeof g_tlist / sizeof *g_tlist)) {
                    g_tlist[g_tlist_n++] = j;
                    g_tcount[i]++;
                }
        } else if (t->state == ST_MUTEX || t->state == ST_JOIN) {
            if (t->on_tid > 0) {
                int j = find_thread(s, t->on_pid, t->on_tid);
                if (j >= 0) { g_tlist[g_tlist_n++] = j; g_tcount[i]++; }
            }
        }
    }
}

/* Tarjan SCC restricted to D. */
static int g_index[US_MAX_THREADS], g_low[US_MAX_THREADS], g_onstk[US_MAX_THREADS];
static int g_stk[US_MAX_THREADS], g_sp, g_idx;
static int g_comp[US_MAX_THREADS], g_ncomp;

static void strong(int v)
{
    g_index[v] = g_low[v] = g_idx++;
    g_stk[g_sp++] = v; g_onstk[v] = 1;
    for (int k = 0; k < g_tcount[v]; k++) {
        int w = g_tlist[g_tstart[v] + k];
        if (!g_inD[w]) continue;
        if (g_index[w] < 0) { strong(w); if (g_low[w] < g_low[v]) g_low[v] = g_low[w]; }
        else if (g_onstk[w] && g_index[w] < g_low[v]) g_low[v] = g_index[w];
    }
    if (g_low[v] == g_index[v]) {
        int w;
        do { w = g_stk[--g_sp]; g_onstk[w] = 0; g_comp[w] = g_ncomp; } while (w != v);
        g_ncomp++;
    }
}

static us_finding_t *add_finding(us_report_t *r, us_kind_t k, int sev)
{
    if (r->nfind >= US_MAX_FINDINGS) return NULL;
    us_finding_t *f = &r->f[r->nfind++];
    memset(f, 0, sizeof *f);
    f->kind = k; f->severity = sev;
    return f;
}

static void chain_add(us_finding_t *f, int32_t pid, int32_t tid)
{
    if (f->nchain < US_MAX_CHAIN) { f->chain_pid[f->nchain] = pid; f->chain_tid[f->nchain] = tid; f->nchain++; }
}

static int cmp_pt(const void *a, const void *b)
{
    const int32_t *x = a, *y = b;
    if (x[0] != y[0]) return x[0] < y[0] ? -1 : 1;
    return x[1] < y[1] ? -1 : x[1] > y[1];
}

/* Blame path: BFS from w over targets to the nearest non-waiting thread.
 * Root preference: a busy (non-RECEIVE) thread over an idle RECEIVE one;
 * ties broken by BFS order then snapshot order (deterministic). */
static int blame_path(const us_snapshot_t *s, int w, int *path, int maxp)
{
    static int prev[US_MAX_THREADS], queue[US_MAX_THREADS], seen[US_MAX_THREADS];
    for (int i = 0; i < g_n; i++) seen[i] = 0;
    int qh = 0, qt = 0, root = -1, idle_root = -1;
    queue[qt++] = w; seen[w] = 1; prev[w] = -1;
    while (qh < qt) {
        int v = queue[qh++];
        if (v != w && !is_waiting(s->t[v].state)) {
            if (s->t[v].state != ST_RECEIVE) { root = v; break; }
            if (idle_root < 0) idle_root = v;
            continue;
        }
        for (int k = 0; k < g_tcount[v]; k++) {
            int x = g_tlist[g_tstart[v] + k];
            if (!seen[x]) { seen[x] = 1; prev[x] = v; queue[qt++] = x; }
        }
    }
    if (root < 0) root = idle_root;
    if (root < 0) return 0;
    int tmp[US_MAX_THREADS > 64 ? 64 : US_MAX_THREADS], n = 0;
    for (int v = root; v >= 0 && n < 64; v = prev[v]) tmp[n++] = v;
    int m = 0;
    for (int i = n - 1; i >= 0 && m < maxp; i--) path[m++] = tmp[i];
    return m;
}

static int rank_of(const us_history_t *h, const char *name)
{
    for (int i = 0; i < h->nranks; i++)
        if (strcmp(h->ranks[i].name, name) == 0) return h->ranks[i].rank;
    return -9999;
}

static void update_history(const us_snapshot_t *s, us_history_t *h)
{
    /* process-level send edges. procnto (always pid 1) is left out as a
     * sender: its process-manager threads call file systems and drivers to
     * load programs while those same servers call procnto for memory. That is
     * QNX's own design, not an application breaking the send hierarchy (seen
     * as procnto <-> devb-eide on a real 8.0 system). Deadlock detection still
     * includes procnto's waits. */
    for (int i = 0; i < s->nthreads; i++) {
        const us_thread_t *t = &s->t[i];
        if (!(t->state == ST_SEND || t->state == ST_REPLY) || t->on_pid == t->pid) continue;
        if (t->pid == US_PROCNTO_PID) continue;
        int e;
        for (e = 0; e < h->npedges; e++)
            if (h->pedges[e].from_pid == t->pid && h->pedges[e].to_pid == t->on_pid) break;
        if (e == h->npedges) {
            if (h->npedges >= US_MAX_PEDGES) continue;
            us_pedge_t *p = &h->pedges[h->npedges++];
            memset(p, 0, sizeof *p);
            p->from_pid = t->pid; p->to_pid = t->on_pid;
            snprintf(p->from_name, US_NAME_MAX, "%s", t->name);
            snprintf(p->to_name, US_NAME_MAX, "pid-%d", (int)t->on_pid);
            for (int j = 0; j < s->nthreads; j++)
                if (s->t[j].pid == t->on_pid) { snprintf(p->to_name, US_NAME_MAX, "%s", s->t[j].name); break; }
            p->first_ns = s->ts_ns;
        }
        h->pedges[e].last_ns = s->ts_ns;
        h->pedges[e].seen++;
    }
    /* no-inheritance hazards: a client blocked on a fixed-priority channel
     * whose priority is above the server's own (base) priority */
    for (int i = 0; i < s->nthreads; i++) {
        const us_thread_t *t = &s->t[i];
        if (!(t->state == ST_SEND || t->state == ST_REPLY) || t->on_pid == t->pid) continue;
        int fixed = 0;
        for (int c = 0; c < s->nchannels; c++)
            if (s->ch[c].pid == t->on_pid && s->ch[c].chid == t->on_chid) { fixed = (s->ch[c].flags & US_CHF_FIXED_PRIORITY) != 0; break; }
        if (!fixed) continue;
        int srv_prio = -1; const char *srv_name = NULL;
        for (int j = 0; j < s->nthreads; j++)
            if (s->t[j].pid == t->on_pid) { if ((int)s->t[j].rprio > srv_prio) srv_prio = s->t[j].rprio; if (!srv_name) srv_name = s->t[j].name; }
        if (srv_prio < 0 || (int)t->prio <= srv_prio) continue;
        int k;
        for (k = 0; k < h->nhz; k++)
            if (h->hz[k].srv_pid == t->on_pid && h->hz[k].chid == t->on_chid) break;
        if (k == h->nhz) {
            if (h->nhz >= US_MAX_HAZARDS) continue;
            us_hazard_t *z = &h->hz[h->nhz++];
            memset(z, 0, sizeof *z);
            z->srv_pid = t->on_pid; z->chid = t->on_chid; z->srv_prio = srv_prio;
            snprintf(z->srv_name, US_NAME_MAX, "%s", srv_name);
            z->cli_prio = -1;
        }
        us_hazard_t *z = &h->hz[k];
        if ((int)t->prio > z->cli_prio) {
            z->cli_prio = t->prio; z->cli_pid = t->pid;
            snprintf(z->cli_name, US_NAME_MAX, "%s", t->name);
        }
    }
    /* blocked-since tracking */
    static struct { int32_t pid, tid, on_pid, on_tid; us_state_t st; uint64_t since; int live; } nb[US_MAX_THREADS];
    int nn = 0;
    for (int i = 0; i < s->nthreads; i++) {
        const us_thread_t *t = &s->t[i];
        if (!is_waiting(t->state) && !is_sync_wait(t->state)) continue;
        uint64_t since = s->ts_ns;
        for (int k = 0; k < h->nblk; k++)
            if (h->blk[k].pid == t->pid && h->blk[k].tid == t->tid && h->blk[k].st == t->state &&
                h->blk[k].on_pid == t->on_pid && h->blk[k].on_tid == t->on_tid) { since = h->blk[k].since; break; }
        nb[nn].pid = t->pid; nb[nn].tid = t->tid; nb[nn].on_pid = t->on_pid; nb[nn].on_tid = t->on_tid;
        nb[nn].st = t->state; nb[nn].since = since; nb[nn].live = 1; nn++;
    }
    h->nblk = nn;
    for (int k = 0; k < nn; k++) {
        h->blk[k].pid = nb[k].pid; h->blk[k].tid = nb[k].tid; h->blk[k].on_pid = nb[k].on_pid;
        h->blk[k].on_tid = nb[k].on_tid; h->blk[k].st = nb[k].st; h->blk[k].since = nb[k].since; h->blk[k].live = 1;
    }
    h->nsnap++;
}

static uint64_t blocked_for(const us_history_t *h, const us_snapshot_t *s, const us_thread_t *t)
{
    for (int k = 0; k < h->nblk; k++)
        if (h->blk[k].pid == t->pid && h->blk[k].tid == t->tid) return s->ts_ns - h->blk[k].since;
    return 0;
}

/* Process-level SCCs over accumulated edges. */
static int p_index[US_MAX_PROCS], p_low[US_MAX_PROCS], p_on[US_MAX_PROCS], p_stk[US_MAX_PROCS];
static int p_sp, p_idx, p_comp[US_MAX_PROCS], p_ncomp, p_n;
static int32_t p_pid[US_MAX_PROCS];

static int pnode(int32_t pid)
{
    for (int i = 0; i < p_n; i++) if (p_pid[i] == pid) return i;
    if (p_n >= US_MAX_PROCS) return -1;
    p_pid[p_n] = pid; return p_n++;
}

static void pstrong(const us_history_t *h, int v)
{
    p_index[v] = p_low[v] = p_idx++;
    p_stk[p_sp++] = v; p_on[v] = 1;
    for (int e = 0; e < h->npedges; e++) {
        if (h->pedges[e].from_pid != p_pid[v]) continue;
        int w = pnode(h->pedges[e].to_pid);
        if (w < 0) continue;
        if (p_index[w] < 0) { pstrong(h, w); if (p_low[w] < p_low[v]) p_low[v] = p_low[w]; }
        else if (p_on[w] && p_index[w] < p_low[v]) p_low[v] = p_index[w];
    }
    if (p_low[v] == p_index[v]) {
        int w;
        do { w = p_stk[--p_sp]; p_on[w] = 0; p_comp[w] = p_ncomp; } while (w != v);
        p_ncomp++;
    }
}

static const char *pname(const us_history_t *h, int32_t pid)
{
    for (int e = 0; e < h->npedges; e++) {
        if (h->pedges[e].from_pid == pid) return h->pedges[e].from_name;
        if (h->pedges[e].to_pid == pid) return h->pedges[e].to_name;
    }
    return "?";
}

void us_analyse(const us_snapshot_t *s, us_history_t *h, us_report_t *r)
{
    memset(r, 0, sizeof *r);
    update_history(s, h);
    build_targets(s);

    /* 1. greatest fixed point: deadlocked set */
    int nwait = 0;
    for (int i = 0; i < g_n; i++) {
        g_inD[i] = is_waiting(s->t[i].state) && g_tcount[i] > 0;
        if (is_waiting(s->t[i].state)) nwait++;
    }
    for (int changed = 1; changed;) {
        changed = 0;
        for (int i = 0; i < g_n; i++) {
            if (!g_inD[i]) continue;
            for (int k = 0; k < g_tcount[i]; k++)
                if (!g_inD[g_tlist[g_tstart[i] + k]]) { g_inD[i] = 0; changed = 1; break; }
        }
    }
    int nD = 0;
    for (int i = 0; i < g_n; i++) nD += g_inD[i];
    r->nwaiting = nwait; r->ndeadlocked = nD;

    /* 2. cycles = SCCs inside D */
    if (nD) {
        g_sp = 0; g_idx = 0; g_ncomp = 0;
        for (int i = 0; i < g_n; i++) { g_index[i] = -1; g_onstk[i] = 0; g_comp[i] = -1; }
        for (int i = 0; i < g_n; i++) if (g_inD[i] && g_index[i] < 0) strong(i);
        static int csize[US_MAX_THREADS], selfloop[US_MAX_THREADS];
        for (int c = 0; c < g_ncomp; c++) { csize[c] = 0; selfloop[c] = 0; }
        for (int i = 0; i < g_n; i++) if (g_inD[i]) {
            csize[g_comp[i]]++;
            for (int k = 0; k < g_tcount[i]; k++) if (g_tlist[g_tstart[i] + k] == i) selfloop[g_comp[i]] = 1;
        }
        for (int c = 0; c < g_ncomp; c++) {
            if (csize[c] < 2 && !selfloop[c]) continue;
            us_finding_t *f = add_finding(r, F_DEADLOCK, 3);
            if (!f) break;
            int32_t pts[US_MAX_CHAIN][2]; int np = 0;
            for (int i = 0; i < g_n && np < US_MAX_CHAIN; i++)
                if (g_inD[i] && g_comp[i] == c) { pts[np][0] = s->t[i].pid; pts[np][1] = s->t[i].tid; np++; }
            qsort(pts, np, sizeof pts[0], cmp_pt);
            for (int i = 0; i < np; i++) chain_add(f, pts[i][0], pts[i][1]);
            snprintf(f->detail, sizeof f->detail, "%d threads wait on each other in a cycle; none can ever run", csize[c]);
        }
        for (int i = 0; i < g_n; i++) {
            if (!g_inD[i]) continue;
            int c = g_comp[i];
            if (csize[c] >= 2 || selfloop[c]) continue;
            us_finding_t *f = add_finding(r, F_STUCK_BEHIND, 3);
            if (!f) break;
            chain_add(f, s->t[i].pid, s->t[i].tid);
            snprintf(f->detail, sizeof f->detail, "%s blocked on a deadlocked set", s->t[i].name);
        }
    }

    /* 3. per-waiter checks for live (non-deadlocked) waits */
    for (int i = 0; i < g_n; i++) {
        const us_thread_t *t = &s->t[i];
        if (!is_waiting(t->state) || g_inD[i]) continue;
        if (t->state == ST_MUTEX && t->on_tid <= 0) {
            us_finding_t *f = add_finding(r, F_OWNER_UNKNOWN, 1);
            if (f) { chain_add(f, t->pid, t->tid);
                snprintf(f->detail, sizeof f->detail, "%s waits on a mutex whose owner could not be read", t->name); }
            continue;
        }
        int path[US_MAX_CHAIN];
        int np = blame_path(s, i, path, US_MAX_CHAIN);
        if (np >= 2) {
            const us_thread_t *root = &s->t[path[np - 1]];
            /* Priority 0 is the per-CPU idle thread (e.g. in procnto): never to blame.
             * And if the root's process already runs a thread at the waiter's
             * priority, the request was inherited and is being served. */
            int served = 0;
            for (int j = 0; j < g_n; j++)
                if (s->t[j].pid == root->pid && (s->t[j].state == ST_READY || s->t[j].state == ST_RUNNING) &&
                    s->t[j].prio >= t->prio) { served = 1; break; }
            if (root->prio > 0 && !served && root->prio < t->prio &&
                (root->state == ST_READY || root->state == ST_RUNNING)) {
                us_finding_t *f = add_finding(r, F_INVERSION, 3);
                if (f) {
                    for (int k = 0; k < np; k++) chain_add(f, s->t[path[k]].pid, s->t[path[k]].tid);
                    f->waiter_prio = t->prio; f->root_prio = root->prio;
                    snprintf(f->detail, sizeof f->detail,
                             "%s (prio %d) waits on %s running at prio %d: priority was not inherited",
                             t->name, t->prio, root->name, root->prio);
                }
            }
        }
        uint64_t dur = blocked_for(h, s, t);
        /* A REPLY wait on a channel created with _NTO_CHF_UNBLOCK is a server that
         * is designed to hold requests (blocking I/O in resource managers: a
         * console read waits for a keystroke). Long holds there are expected. */
        long cf = t->state == ST_REPLY ? chan_flags(s, t->on_pid, t->on_chid) : -1;
        int held_by_design = cf >= 0 && (cf & US_CHF_UNBLOCK);
        if (h->long_block_ns && dur >= h->long_block_ns && !held_by_design) {
            int lost = 0;
            if (t->state == ST_REPLY) {
                int nsrv = 0, nrecv = 0;
                for (int j = 0; j < g_n; j++)
                    if (s->t[j].pid == t->on_pid) { nsrv++; if (s->t[j].state == ST_RECEIVE) nrecv++; }
                lost = nsrv > 0 && nsrv == nrecv;
            }
            us_finding_t *f = add_finding(r, lost ? F_LOST_REPLY : F_LONG_BLOCK, 2);
            if (f) {
                chain_add(f, t->pid, t->tid);
                if (t->on_pid) chain_add(f, t->on_pid, t->state == ST_MUTEX || t->state == ST_JOIN ? t->on_tid : 0);
                f->duration_ns = dur;
                if (lost)
                    snprintf(f->detail, sizeof f->detail,
                             "%s REPLY-blocked %llu ms on pid %d whose threads are all back in RECEIVE: reply never sent",
                             t->name, (unsigned long long)(dur / 1000000), (int)t->on_pid);
                else
                    snprintf(f->detail, sizeof f->detail, "%s %s-blocked for %llu ms",
                             t->name, us_state_name(t->state), (unsigned long long)(dur / 1000000));
            }
        }
    }

    /* 3b. optional: CONDVAR/SEM waits held too long (no owner to blame) */
    if (h->sync_block_ns) {
        for (int i = 0; i < g_n; i++) {
            const us_thread_t *t = &s->t[i];
            if (!is_sync_wait(t->state)) continue;
            uint64_t dur = blocked_for(h, s, t);
            if (dur < h->sync_block_ns) continue;
            us_finding_t *f = add_finding(r, F_LONG_BLOCK, 2);
            if (!f) break;
            chain_add(f, t->pid, t->tid);
            f->duration_ns = dur;
            snprintf(f->detail, sizeof f->detail, "%s %s-blocked for %llu ms (no single owner to blame)",
                     t->name, us_state_name(t->state), (unsigned long long)(dur / 1000000));
        }
    }

    /* 4. latent cycles in the accumulated send graph (QNX send-hierarchy rule) */
    p_n = 0; p_sp = 0; p_idx = 0; p_ncomp = 0;
    for (int e = 0; e < h->npedges; e++) { pnode(h->pedges[e].from_pid); pnode(h->pedges[e].to_pid); }
    for (int i = 0; i < p_n; i++) { p_index[i] = -1; p_on[i] = 0; }
    for (int i = 0; i < p_n; i++) if (p_index[i] < 0) pstrong(h, i);
    for (int c = 0; c < p_ncomp; c++) {
        int32_t pids[US_MAX_CHAIN]; int np = 0;
        for (int i = 0; i < p_n; i++) if (p_comp[i] == c && np < US_MAX_CHAIN) pids[np++] = p_pid[i];
        if (np < 2) continue;
        for (int a = 0; a < np; a++) for (int b = a + 1; b < np; b++)
            if (pids[b] < pids[a]) { int32_t x = pids[a]; pids[a] = pids[b]; pids[b] = x; }
        us_finding_t *f = add_finding(r, F_LATENT_CYCLE, 2);
        if (!f) break;
        char buf[160] = ""; size_t off = 0;
        for (int i = 0; i < np; i++) {
            chain_add(f, pids[i], 0);
            off += snprintf(buf + off, off < sizeof buf ? sizeof buf - off : 0, "%s%s", i ? " <-> " : "", pname(h, pids[i]));
        }
        snprintf(f->detail, sizeof f->detail, "send cycle observed: %s (violates the send hierarchy)", buf);
    }
    for (int e = 0; e < h->npedges; e++) {
        const us_pedge_t *p = &h->pedges[e];
        int rf = rank_of(h, p->from_name), rt = rank_of(h, p->to_name);
        if (rf == -9999 || rt == -9999 || rt > rf) continue;
        us_finding_t *f = add_finding(r, F_RANK_VIOLATION, 2);
        if (!f) break;
        chain_add(f, p->from_pid, 0); chain_add(f, p->to_pid, 0);
        snprintf(f->detail, sizeof f->detail, "%s (rank %d) sends to %s (rank %d): sends must go up",
                 p->from_name, rf, p->to_name, rt);
    }

    for (int k = 0; k < h->nhz; k++) {
        const us_hazard_t *z = &h->hz[k];
        us_finding_t *f = add_finding(r, F_NO_INHERIT, 2);
        if (!f) break;
        chain_add(f, z->cli_pid, 0); chain_add(f, z->srv_pid, 0);
        f->waiter_prio = z->cli_prio; f->root_prio = z->srv_prio;
        snprintf(f->detail, sizeof f->detail,
                 "%.32s (prio %d) calls %.32s on a fixed-priority channel: no inheritance, served at prio %d",
                 z->cli_name, z->cli_prio, z->srv_name, z->srv_prio);
    }

    int has[16] = {0};
    for (int i = 0; i < r->nfind; i++) has[r->f[i].kind] = 1;
    if (has[F_DEADLOCK])        strcpy(r->verdict, "DEADLOCK");
    else if (has[F_INVERSION])  strcpy(r->verdict, "INVERSION");
    else if (has[F_LOST_REPLY] || has[F_LATENT_CYCLE] || has[F_RANK_VIOLATION] || has[F_LONG_BLOCK] || has[F_NO_INHERIT])
                                strcpy(r->verdict, "RISK");
    else if (has[F_OWNER_UNKNOWN]) strcpy(r->verdict, "INCOMPLETE");  /* never "OK" on missing data */
    else                        strcpy(r->verdict, "OK");
}
