/*
 * Unsnarl - io.c: snapshot text format, NDJSON output, human-readable report.
 *
 * Snapshot text format (one record per line, key=value, '#' comments):
 *   @snap ts_ms=1500 source=procfs capture_us=312
 *   T pid=4100 tid=1 name=knot-ui prio=10 rprio=10 state=REPLY on_pid=4101 on_chid=1
 *   C pid=4101 chid=1 flags=0x1      (a server channel; 0x1 = fixed priority)
 *
 * SPDX-License-Identifier: MIT
 */
#include "io.h"
#include <stdio.h>
#include <string.h>
#include <stdlib.h>
#include <ctype.h>

static const char *kv(const char *line, const char *key, char *out, size_t outsz)
{
    size_t kl = strlen(key);
    const char *p = line;
    while ((p = strstr(p, key)) != NULL) {
        if ((p == line || isspace((unsigned char)p[-1])) && p[kl] == '=') {
            p += kl + 1;
            size_t n = 0;
            while (*p && !isspace((unsigned char)*p) && n + 1 < outsz) out[n++] = *p++;
            out[n] = 0;
            return out;
        }
        p += kl;
    }
    return NULL;
}

static long kvl(const char *line, const char *key, long dflt)
{
    char b[64];
    return kv(line, key, b, sizeof b) ? strtol(b, NULL, 0) : dflt;
}

int us_read_snapshot(FILE *fp, us_snapshot_t *s, int *have_pending, char *pending, size_t pendsz)
{
    char line[512];
    memset(s, 0, sizeof *s);
    snprintf(s->source, sizeof s->source, "fixture");
    int started = 0;
    if (*have_pending) {
        snprintf(line, sizeof line, "%s", pending);
        *have_pending = 0;
        goto header;
    }
    while (fgets(line, sizeof line, fp)) {
    header:;
        char *p = line;
        while (isspace((unsigned char)*p)) p++;
        if (*p == '#' || *p == 0) continue;
        if (strncmp(p, "@snap", 5) == 0) {
            if (started) { snprintf(pending, pendsz, "%s", p); *have_pending = 1; return 1; }
            started = 1;
            char b[sizeof s->source];
            s->ts_ns = (uint64_t)kvl(p, "ts_ms", 0) * 1000000ull;
            if (kv(p, "ts_ns", b, sizeof b)) s->ts_ns = strtoull(b, NULL, 10);
            if (kv(p, "source", b, sizeof b)) snprintf(s->source, sizeof s->source, "%s", b);
            s->capture_us = (uint32_t)kvl(p, "capture_us", 0);
            continue;
        }
        if (p[0] == 'T' && isspace((unsigned char)p[1]) && started) {
            if (s->nthreads >= US_MAX_THREADS) continue;
            us_thread_t *t = &s->t[s->nthreads++];
            char b[US_NAME_MAX];
            t->pid = (int32_t)kvl(p, "pid", 0);
            t->tid = (int32_t)kvl(p, "tid", 0);
            snprintf(t->name, sizeof t->name, "%s", kv(p, "name", b, sizeof b) ? b : "?");
            t->prio = (uint8_t)kvl(p, "prio", 0);
            t->rprio = (uint8_t)kvl(p, "rprio", t->prio);
            t->state = kv(p, "state", b, sizeof b) ? us_state_parse(b) : ST_UNKNOWN;
            t->on_pid = (int32_t)kvl(p, "on_pid", 0);
            t->on_tid = (int32_t)kvl(p, "on_tid", 0);
            t->on_chid = (int32_t)kvl(p, "on_chid", 0);
            t->site = (uint32_t)kvl(p, "site", 0);
        } else if (p[0] == 'C' && isspace((unsigned char)p[1]) && started) {
            if (s->nchannels >= US_MAX_CHANNELS) continue;
            us_channel_t *c = &s->ch[s->nchannels++];
            c->pid = (int32_t)kvl(p, "pid", 0);
            c->chid = (int32_t)kvl(p, "chid", 0);
            c->flags = (uint32_t)kvl(p, "flags", 0);
        }
    }
    return started;
}

static void json_str(FILE *o, const char *s)
{
    fputc('"', o);
    for (; *s; s++) {
        unsigned char c = (unsigned char)*s;
        if (c == '"' || c == '\\') { fputc('\\', o); fputc(c, o); }
        else if (c < 0x20) fprintf(o, "\\u%04x", c);
        else fputc(c, o);
    }
    fputc('"', o);
}

void us_write_json(FILE *o, const us_snapshot_t *s, const us_report_t *r, const us_history_t *h)
{
    fprintf(o, "{\"v\":1,\"tool\":\"unsnarl\",\"ts_ns\":%llu,\"source\":", (unsigned long long)s->ts_ns);
    json_str(o, s->source);
    fprintf(o, ",\"capture_us\":%u,\"threads\":[", s->capture_us);
    for (int i = 0; i < s->nthreads; i++) {
        const us_thread_t *t = &s->t[i];
        fprintf(o, "%s{\"pid\":%d,\"tid\":%d,\"name\":", i ? "," : "", (int)t->pid, (int)t->tid);
        json_str(o, t->name);
        fprintf(o, ",\"prio\":%u,\"rprio\":%u,\"state\":\"%s\",\"on_pid\":%d,\"on_tid\":%d,\"on_chid\":%d",
                t->prio, t->rprio, us_state_name(t->state), (int)t->on_pid, (int)t->on_tid, (int)t->on_chid);
        if (t->site) fprintf(o, ",\"site\":%u", (unsigned)t->site);
        fputc('}', o);
    }
    fprintf(o, "],\"channels\":[");
    for (int i = 0; i < s->nchannels; i++)
        fprintf(o, "%s{\"pid\":%d,\"chid\":%d,\"flags\":%u}", i ? "," : "",
                (int)s->ch[i].pid, (int)s->ch[i].chid, (unsigned)s->ch[i].flags);
    fprintf(o, "],\"report\":{\"verdict\":\"%s\",\"waiting\":%d,\"deadlocked\":%d,\"findings\":[",
            r->verdict, r->nwaiting, r->ndeadlocked);
    for (int i = 0; i < r->nfind; i++) {
        const us_finding_t *f = &r->f[i];
        fprintf(o, "%s{\"kind\":\"%s\",\"sev\":%d,\"chain\":[", i ? "," : "", us_kind_name(f->kind), f->severity);
        for (int k = 0; k < f->nchain; k++)
            fprintf(o, "%s[%d,%d]", k ? "," : "", (int)f->chain_pid[k], (int)f->chain_tid[k]);
        fprintf(o, "],\"dur_ms\":%llu,\"wprio\":%d,\"rootprio\":%d,\"detail\":",
                (unsigned long long)(f->duration_ns / 1000000), f->waiter_prio, f->root_prio);
        json_str(o, f->detail);
        fputc('}', o);
    }
    fprintf(o, "],\"send_edges\":[");
    for (int e = 0; e < h->npedges; e++) {
        const us_pedge_t *p = &h->pedges[e];
        fprintf(o, "%s{\"from\":%d,\"to\":%d,\"from_name\":", e ? "," : "", (int)p->from_pid, (int)p->to_pid);
        json_str(o, p->from_name);
        fprintf(o, ",\"to_name\":");
        json_str(o, p->to_name);
        fprintf(o, ",\"seen\":%u,\"first_ns\":%llu,\"last_ns\":%llu}", p->seen,
                (unsigned long long)p->first_ns, (unsigned long long)p->last_ns);
    }
    fprintf(o, "]},\"config\":{\"long_block_ms\":%llu,\"sync_block_ms\":%llu,\"ranks\":{",
            (unsigned long long)(h->long_block_ns / 1000000), (unsigned long long)(h->sync_block_ns / 1000000));
    for (int i = 0; i < h->nranks; i++) {
        fprintf(o, "%s", i ? "," : "");
        json_str(o, h->ranks[i].name);
        fprintf(o, ":%d", h->ranks[i].rank);
    }
    fprintf(o, "}}}\n");
}

static const char *sev_label(int s) { return s >= 3 ? "CRIT" : s == 2 ? "WARN" : "info"; }

static const char *tname(const us_snapshot_t *s, int32_t pid)
{
    for (int i = 0; i < s->nthreads; i++) if (s->t[i].pid == pid) return s->t[i].name;
    return "?";
}

size_t us_format_text(char *buf, size_t sz, const us_snapshot_t *s, const us_report_t *r)
{
    size_t off = 0;
#define OUT(...) do { int _n = snprintf(buf + off, off < sz ? sz - off : 0, __VA_ARGS__); if (_n > 0) off += (size_t)_n; } while (0)
    OUT("unsnarl  verdict=%s  threads=%d  waiting=%d  deadlocked=%d  capture=%uus  source=%s\n",
        r->verdict, s->nthreads, r->nwaiting, r->ndeadlocked, s->capture_us, s->source);
    if (r->nfind == 0) OUT("  no findings: every wait resolves to a thread that can run\n");
    for (int i = 0; i < r->nfind; i++) {
        const us_finding_t *f = &r->f[i];
        OUT("  [%s] %-14s %s\n", sev_label(f->severity), us_kind_name(f->kind), f->detail);
        if (f->nchain) {
            OUT("         chain:");
            for (int k = 0; k < f->nchain; k++) {
                if (f->chain_tid[k]) OUT("%s %s(%d/%d)", k ? " ->" : "", tname(s, f->chain_pid[k]), (int)f->chain_pid[k], (int)f->chain_tid[k]);
                else OUT("%s %s(%d)", k ? " ->" : "", tname(s, f->chain_pid[k]), (int)f->chain_pid[k]);
            }
            OUT("\n");
        }
    }
#undef OUT
    if (off >= sz && sz) buf[sz - 1] = 0;
    return off;
}
