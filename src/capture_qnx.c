/*
 * Unsnarl - capture_qnx.c: live snapshot of every thread's blocking state.
 *
 * QNX-specific. For each process under /proc we iterate its threads with
 * devctl(DCMD_PROC_TIDSTATUS) - the same kernel interface pidin uses - and
 * keep the state plus the "blocked on" union:
 *   SEND/REPLY  -> blocked.connect.{pid,chid}   (which server, which channel)
 *   RECEIVE     -> blocked.channel.chid
 *   JOIN        -> blocked.join.tid
 *   MUTEX       -> blocked.sync.sync            (address of the sync_t; the
 *                  owner is read from the process address space, best effort)
 *
 * SPDX-License-Identifier: MIT
 */
#include "io.h"
#include <string.h>
#include <stdio.h>
#include <stdlib.h>
#include <time.h>

#ifdef __QNX__
#include <dirent.h>
#include <fcntl.h>
#include <unistd.h>
#include <errno.h>
#include <ctype.h>
#include <devctl.h>
#include <sys/neutrino.h>
#include <sys/procfs.h>
#include <sys/states.h>
#include <sys/syspage.h>

static us_state_t map_state(int st)
{
    switch (st) {
    case STATE_RUNNING:    return ST_RUNNING;
    case STATE_READY:      return ST_READY;
    case STATE_RECEIVE:    return ST_RECEIVE;
    case STATE_SEND:       return ST_SEND;
    case STATE_REPLY:      return ST_REPLY;
    case STATE_MUTEX:      return ST_MUTEX;
    case STATE_JOIN:       return ST_JOIN;
    case STATE_CONDVAR:    return ST_CONDVAR;
    case STATE_SEM:        return ST_SEM;
    case STATE_NANOSLEEP:  return ST_NANOSLEEP;
    case STATE_SIGSUSPEND:
    case STATE_SIGWAITINFO: return ST_SIGWAIT;
    case STATE_INTR:       return ST_INTR;
    case STATE_STOPPED:    return ST_STOPPED;
    default:               return ST_OTHER;
    }
}

static void proc_name(int pid, char *out, size_t sz)
{
    char path[64], buf[256];
    snprintf(path, sizeof path, "/proc/%d/exefile", pid);
    int fd = open(path, O_RDONLY);
    ssize_t n = fd >= 0 ? read(fd, buf, sizeof buf - 1) : -1;
    if (fd >= 0) close(fd);
    if (n <= 0) { snprintf(out, sz, "pid-%d", pid); return; }
    buf[n] = 0;
    while (n > 0 && (buf[n - 1] == '\n' || buf[n - 1] == 0)) buf[--n] = 0;
    const char *b = strrchr(buf, '/');
    snprintf(out, sz, "%.47s", b ? b + 1 : buf);   /* US_NAME_MAX - 1 */
}

/* Process names do not change while a process lives, so a watch loop need not
 * re-read /proc/<pid>/exefile for every process on every tick (measured on a
 * QNX 8.0 QEMU target: 12-38 ms per pass over ~40 processes, most of a
 * capture). Names are cached across captures; the table is rebuilt from the
 * pids seen in each pass, so exited processes drop out on the next tick. */
#define US_NAME_CACHE 1024
typedef struct { int pid; char name[US_NAME_MAX]; } us_name_ent_t;
static us_name_ent_t g_names[2][US_NAME_CACHE];
static int g_nnames[2], g_cur;

static const char *cached_name(int pid)
{
    int prev = g_cur ^ 1;
    const char *found = NULL;
    for (int i = 0; i < g_nnames[prev]; i++)
        if (g_names[prev][i].pid == pid) { found = g_names[prev][i].name; break; }
    if (g_nnames[g_cur] >= US_NAME_CACHE) return found;   /* table full: still answer */
    us_name_ent_t *e = &g_names[g_cur][g_nnames[g_cur]++];
    e->pid = pid;
    if (found) memcpy(e->name, found, sizeof e->name);   /* other half of the table: never overlaps */
    else proc_name(pid, e->name, sizeof e->name);
    return e->name;
}

static int open_ctl(int pid)
{
    char path[64];
    snprintf(path, sizeof path, "/proc/%d/ctl", pid);   /* QNX 8.0 control entry */
    int fd = open(path, O_RDONLY);
    if (fd < 0) {                                         /* older layout */
        snprintf(path, sizeof path, "/proc/%d/as", pid);
        fd = open(path, O_RDONLY);
    }
    return fd;
}

/* Best-effort mutex owner: read the sync_t from the waiter's address space.
 *
 * On QNX 8.0 the owner word packs three things (observed on the x86_64 QEMU
 * target, e.g. 0xC0250003 for tid 3 of pid 0xB0C025):
 *   bits 30-31  flags (_NTO_SYNC_WAITING and friends)
 *   bits 16-29  low bits of the owning process id
 *   bits  0-15  owning thread id
 * We accept the owner only if its process bits match this process and its
 * thread id names a thread we just saw there. Anything else (a mutex owned
 * by another process, a destroyed mutex, an encoding we do not recognise)
 * is reported as "owner unknown" rather than guessed. */
#define US_OWNER_FLAGS   0xC0000000u
#define US_OWNER_PIDBITS 0x3FFFu
static int32_t mutex_owner(int pid, uintptr_t addr, const us_snapshot_t *s, int first, int last)
{
    char path[64];
    sync_t sy;
    snprintf(path, sizeof path, "/proc/%d/as", pid);
    int fd = open(path, O_RDONLY);
    if (fd < 0) return 0;
    ssize_t n = pread(fd, &sy, sizeof sy, (off_t)addr);
    close(fd);
    if (n != (ssize_t)sizeof sy) return 0;
    uint32_t raw   = (uint32_t)sy.__owner & ~US_OWNER_FLAGS;
    uint32_t tid   = raw & 0xFFFFu;
    uint32_t pbits = raw >> 16;
    if (tid == 0) return 0;
    if (pbits != 0 && pbits != ((uint32_t)pid & US_OWNER_PIDBITS)) return 0;
    for (int i = first; i < last; i++)
        if ((uint32_t)s->t[i].tid == tid) return (int32_t)tid;
    return 0;
}

int us_capture(us_snapshot_t *s, const char *prefix)
{
    struct timespec ts;
    uint64_t c0 = ClockCycles();
    memset(s, 0, sizeof *s);
    snprintf(s->source, sizeof s->source, "procfs");
    clock_gettime(CLOCK_MONOTONIC, &ts);
    s->ts_ns = (uint64_t)ts.tv_sec * 1000000000ull + (uint64_t)ts.tv_nsec;

    DIR *d = opendir("/proc");
    if (!d) return -1;
    struct dirent *de;
    int self = getpid();
    g_cur ^= 1;
    g_nnames[g_cur] = 0;
    while ((de = readdir(d)) != NULL) {
        if (!isdigit((unsigned char)de->d_name[0])) continue;
        int pid = atoi(de->d_name);
        if (pid == self) continue;
        const char *cn = cached_name(pid);
        char name[US_NAME_MAX];
        if (cn) snprintf(name, sizeof name, "%s", cn);
        else proc_name(pid, name, sizeof name);
        if (prefix && strncmp(name, prefix, strlen(prefix)) != 0) continue;
        int fd = open_ctl(pid);
        if (fd < 0) continue;                       /* process exited or no permission */
        int first = s->nthreads;
        uintptr_t sync_addr[US_MAX_THREADS > 512 ? 512 : US_MAX_THREADS];
        int nsync = 0, sync_idx[512];
        procfs_status st;
        for (int tid = 1; s->nthreads < US_MAX_THREADS; tid = st.tid + 1) {
            memset(&st, 0, sizeof st);
            st.tid = tid;
            if (devctl(fd, DCMD_PROC_TIDSTATUS, &st, sizeof st, NULL) != EOK) break;
            if ((int)st.tid < tid) break;
            us_thread_t *t = &s->t[s->nthreads++];
            t->pid = pid;
            t->tid = (int32_t)st.tid;
            snprintf(t->name, sizeof t->name, "%s", name);
            t->prio = st.priority;
            t->rprio = st.real_priority;
            t->state = map_state(st.state);
            switch (t->state) {
            case ST_SEND: case ST_REPLY:
                t->on_pid = st.blocked.connect.pid;
                t->on_chid = st.blocked.connect.chid;
                break;
            case ST_RECEIVE:
                t->on_chid = st.blocked.channel.chid;
                break;
            case ST_JOIN:
                t->on_pid = pid;
                t->on_tid = (int32_t)st.blocked.join.tid;
                break;
            case ST_MUTEX:
                t->on_pid = pid;
                if (nsync < 512) { sync_addr[nsync] = (uintptr_t)st.blocked.sync.sync; sync_idx[nsync++] = s->nthreads - 1; }
                break;
            default: break;
            }
        }
        /* the process's channels and their flags: a fixed-priority channel
         * (_NTO_CHF_FIXED_PRIORITY) means its receivers never inherit */
        if (s->nthreads > first) {
            procfs_channel chs[64];
            int nch = 0;
            if (devctl(fd, DCMD_PROC_CHANNELS, chs, sizeof chs, &nch) == EOK) {
                if (nch > 64) nch = 64;
                for (int c = 0; c < nch && s->nchannels < US_MAX_CHANNELS; c++) {
                    us_channel_t *uc = &s->ch[s->nchannels++];
                    uc->pid = pid; uc->chid = (int32_t)chs[c].chid; uc->flags = chs[c].flags;
                }
            }
        }
        close(fd);
        for (int k = 0; k < nsync; k++)
            s->t[sync_idx[k]].on_tid = mutex_owner(pid, sync_addr[k], s, first, s->nthreads);
    }
    closedir(d);
    uint64_t c1 = ClockCycles();
    uint64_t cps = SYSPAGE_ENTRY(qtime)->cycles_per_sec;
    s->capture_us = cps ? (uint32_t)((c1 - c0) * 1000000ull / cps) : 0;
    return 0;
}

#else  /* host build: live capture is QNX-only */

int us_capture(us_snapshot_t *s, const char *prefix)
{
    (void)s; (void)prefix;
    fprintf(stderr, "unsnarl: live capture needs QNX procfs; on this host use 'unsnarl replay <file>'\n");
    return -1;
}

#endif

void us_write_snapshot_text(FILE *o, const us_snapshot_t *s)
{
    fprintf(o, "@snap ts_ns=%llu source=%s capture_us=%u\n",
            (unsigned long long)s->ts_ns, s->source, s->capture_us);
    for (int i = 0; i < s->nthreads; i++) {
        const us_thread_t *t = &s->t[i];
        fprintf(o, "T pid=%d tid=%d name=%s prio=%u rprio=%u state=%s on_pid=%d on_tid=%d on_chid=%d\n",
                (int)t->pid, (int)t->tid, t->name, t->prio, t->rprio, us_state_name(t->state),
                (int)t->on_pid, (int)t->on_tid, (int)t->on_chid);
    }
    for (int i = 0; i < s->nchannels; i++)
        fprintf(o, "C pid=%d chid=%d flags=%#x\n", (int)s->ch[i].pid, (int)s->ch[i].chid, (unsigned)s->ch[i].flags);
}
