/* SPDX-License-Identifier: MIT */
#ifndef UNSNARL_IO_H
#define UNSNARL_IO_H
#include <stdio.h>
#include "model.h"

/* Read the next snapshot from a text file. Returns 1 if one was read. */
int    us_read_snapshot(FILE *fp, us_snapshot_t *s, int *have_pending, char *pending, size_t pendsz);
void   us_write_json(FILE *o, const us_snapshot_t *s, const us_report_t *r, const us_history_t *h);
size_t us_format_text(char *buf, size_t sz, const us_snapshot_t *s, const us_report_t *r);

/* QNX only: capture a live snapshot from procfs. prefix filters process
 * names (NULL = all). Returns 0 on success. */
int    us_capture(us_snapshot_t *s, const char *prefix);
void   us_write_snapshot_text(FILE *o, const us_snapshot_t *s);

#endif
