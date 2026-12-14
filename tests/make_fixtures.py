#!/usr/bin/env python3
"""Generate the synthetic snapshot fixtures in tests/fixtures/.

These are hand-modelled thread tables that mirror what `unsnarl watch -p knot-`
records while each knotlab scenario runs. They are labelled source=fixture and
are NOT captures from a QNX target; real captures live in evidence/ once
recorded. Expected verdicts live in tests/expected.json.
"""
import os

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "fixtures")
UI, PLAN, FUS, LID, LOG, HOG, CAM = 4101, 4102, 4103, 4104, 4105, 4106, 4107
NAMES = {UI: "knot-ui", PLAN: "knot-planner", FUS: "knot-fusion", LID: "knot-lidar",
         LOG: "knot-logger", HOG: "knot-hog", CAM: "knot-cam"}


def T(pid, tid, state, prio=12, rprio=None, on_pid=0, on_tid=0, chid=0):
    return dict(pid=pid, tid=tid, name=NAMES.get(pid, "pid-%d" % pid), prio=prio,
                rprio=prio if rprio is None else rprio, state=state, on_pid=on_pid, on_tid=on_tid, on_chid=chid)


def write(name, snaps, comment):
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, name + ".snap"), "w", newline="\n") as f:
        f.write("# unsnarl fixture: %s\n# synthetic (hand-modelled), not a target capture\n" % comment)
        for snap in snaps:
            ts_ms, threads = snap[0], snap[1]
            channels = snap[2] if len(snap) > 2 else []
            f.write("@snap ts_ms=%d source=fixture\n" % ts_ms)
            for t in threads:
                f.write("T pid={pid} tid={tid} name={name} prio={prio} rprio={rprio} state={state} "
                        "on_pid={on_pid} on_tid={on_tid} on_chid={on_chid}\n".format(**t))
            for pid, chid, flags in channels:
                f.write("C pid=%d chid=%d flags=%#x\n" % (pid, chid, flags))


def idle_pipeline(ui_state="NANOSLEEP"):
    return [T(UI, 1, ui_state, 10), T(PLAN, 1, "RECEIVE", chid=1), T(FUS, 1, "RECEIVE", chid=1),
            T(LID, 1, "RECEIVE", chid=1), T(LOG, 1, "RECEIVE", chid=1)]


def main():
    # healthy: transient chains, all sends go up the hierarchy
    write("healthy", [
        (0, [T(UI, 1, "REPLY", 10, on_pid=PLAN, chid=1), T(PLAN, 1, "REPLY", on_pid=FUS, chid=1),
             T(FUS, 1, "REPLY", on_pid=LID, chid=1), T(LID, 1, "NANOSLEEP"), T(LOG, 1, "RECEIVE", chid=1)]),
        (200, idle_pipeline()),
        (400, [T(UI, 1, "REPLY", 10, on_pid=PLAN, chid=1), T(PLAN, 1, "REPLY", on_pid=LOG, chid=1),
               T(FUS, 1, "RECEIVE", chid=1), T(LID, 1, "RECEIVE", chid=1), T(LOG, 1, "NANOSLEEP")]),
    ], "healthy pipeline")

    # latent: logger's second thread queries planner; never simultaneous with planner->logger
    write("latent", [
        (0, idle_pipeline() + [T(LOG, 2, "NANOSLEEP")]),
        (500, [T(UI, 1, "REPLY", 10, on_pid=PLAN, chid=1), T(PLAN, 1, "REPLY", on_pid=LOG, chid=1),
               T(FUS, 1, "RECEIVE", chid=1), T(LID, 1, "RECEIVE", chid=1), T(LOG, 1, "NANOSLEEP"),
               T(LOG, 2, "NANOSLEEP")]),
        (1200, [T(UI, 1, "NANOSLEEP", 10), T(PLAN, 1, "REPLY", on_pid=FUS, chid=1),
                T(FUS, 1, "REPLY", on_pid=LID, chid=1), T(LID, 1, "NANOSLEEP"), T(LOG, 1, "RECEIVE", chid=1),
                T(LOG, 2, "REPLY", on_pid=PLAN, chid=1)]),
        (1400, idle_pipeline() + [T(LOG, 2, "NANOSLEEP")]),
    ], "latent send cycle planner <-> logger")

    # deadlock: same history, then the rotation handler calls planner
    dead = [T(UI, 1, "SEND", 10, on_pid=PLAN, chid=1), T(PLAN, 1, "REPLY", on_pid=LOG, chid=1),
            T(FUS, 1, "RECEIVE", chid=1), T(LID, 1, "RECEIVE", chid=1),
            T(LOG, 1, "SEND", on_pid=PLAN, chid=1), T(LOG, 2, "SEND", on_pid=PLAN, chid=1)]
    write("deadlock", [
        (0, idle_pipeline() + [T(LOG, 2, "NANOSLEEP")]),
        (500, [T(UI, 1, "REPLY", 10, on_pid=PLAN, chid=1), T(PLAN, 1, "REPLY", on_pid=LOG, chid=1),
               T(FUS, 1, "RECEIVE", chid=1), T(LID, 1, "RECEIVE", chid=1), T(LOG, 1, "NANOSLEEP"),
               T(LOG, 2, "NANOSLEEP")]),
        (1200, [T(UI, 1, "NANOSLEEP", 10), T(PLAN, 1, "RECEIVE", chid=1), T(FUS, 1, "RECEIVE", chid=1),
                T(LID, 1, "RECEIVE", chid=1), T(LOG, 1, "RECEIVE", chid=1), T(LOG, 2, "REPLY", on_pid=PLAN, chid=1)]),
        (10000, dead),
        (12500, dead),
    ], "rotation bug turns the latent cycle into a deadlock")

    # inversion: fixed-priority server preempted by a mid-priority hog
    write("inversion", [
        (0, [T(UI, 1, "REPLY", 40, on_pid=FUS, chid=1), T(FUS, 1, "READY", 10),
             T(HOG, 1, "RUNNING", 25), T(HOG, 2, "RUNNING", 25), T(HOG, 3, "SIGWAIT", 25)], [(FUS, 1, 0x1)]),
    ], "priority inversion through a _NTO_CHF_FIXED_PRIORITY channel")
    write("inherit", [
        (0, [T(UI, 1, "REPLY", 40, on_pid=FUS, chid=1), T(FUS, 1, "RUNNING", 40, rprio=10),
             T(HOG, 1, "READY", 25), T(HOG, 2, "RUNNING", 25), T(HOG, 3, "SIGWAIT", 25)], [(FUS, 1, 0x0)]),
    ], "same load, server inherited the client's priority")

    # no-inherit hazard: seen once while the client waits, remembered after it is served
    busy = [T(UI, 1, "REPLY", 40, on_pid=FUS, chid=1), T(FUS, 1, "RUNNING", 10), T(HOG, 1, "NANOSLEEP", 25)]
    idle = [T(UI, 1, "NANOSLEEP", 40), T(FUS, 1, "RECEIVE", 10, chid=1), T(HOG, 1, "RUNNING", 25)]
    write("noinherit", [(0, busy, [(FUS, 1, 0x1)]), (20, idle, [(FUS, 1, 0x1)]), (40, idle, [(FUS, 1, 0x1)])],
          "high-priority client calls a fixed-priority server; hazard stays flagged once seen")

    # real-system false alarms found on the QNX 8.0 QEMU image, kept as regressions:
    # a blocking read held by a resource manager (channel has _NTO_CHF_UNBLOCK) ...
    DRV, KER = 4110, 1
    NAMES.update({DRV: "devc-ser8250", KER: "procnto-smp-instr", 4111: "login", 4112: "bash"})
    held = [T(4111, 1, "REPLY", 10, on_pid=DRV, chid=1), T(DRV, 1, "RECEIVE", 24, chid=1), T(DRV, 2, "INTR", 24)]
    write("deferred", [(0, held, [(DRV, 1, 0x4a)]), (1500, held, [(DRV, 1, 0x4a)]), (3000, held, [(DRV, 1, 0x4a)])],
          "login waits for a keystroke; the driver holds the request by design")
    # ... and a call into procnto whose only runnable threads are the per-CPU idle threads (prio 0)
    kern = [T(4112, 1, "REPLY", 10, on_pid=KER, chid=1), T(KER, 1, "READY", 0), T(KER, 2, "RUNNING", 0),
            T(KER, 3, "RECEIVE", 10, chid=1)]
    write("idle_kernel", [(0, kern, [(KER, 1, 0xa)])], "bash calls procnto; prio-0 idle threads are not to blame")

    # ... and procnto loading a program from disk while the disk driver asks procnto for memory
    DISK = 4113
    NAMES[DISK] = "devb-eide"
    load = [T(KER, 5, "REPLY", 10, on_pid=DISK, chid=1), T(DISK, 1, "RECEIVE", 21, chid=1),
            T(DISK, 2, "REPLY", 21, on_pid=KER, chid=1), T(KER, 3, "RECEIVE", 10, chid=1)]
    write("kernel_io", [(0, load), (100, load)], "procnto <-> devb-eide traffic is QNX's design, not a latent cycle")

    # condition-variable waits: timed only when asked (-c), since idle pools wait forever
    cv = [T(CAM, 1, "SIGWAIT", 10), T(CAM, 2, "CONDVAR", 10), T(CAM, 3, "SEM", 10)]
    write("condvar", [(0, cv), (1000, cv), (2500, cv)], "threads parked on a condvar and a semaphore for 2.5 s, -c 2000")
    write("condvar_idle", [(0, cv), (1000, cv), (2500, cv)], "same waits with the condvar threshold off (default)")

    # lost reply: lidar dropped a request without MsgReply
    stuck = [T(UI, 1, "REPLY", 10, on_pid=PLAN, chid=1), T(PLAN, 1, "REPLY", on_pid=FUS, chid=1),
             T(FUS, 1, "REPLY", on_pid=LID, chid=1), T(LID, 1, "RECEIVE", chid=1)]
    write("lostreply", [(0, idle_pipeline()[:4]), (1000, stuck), (2000, stuck), (3200, stuck)],
          "server received a message and never replied")

    # mutex lock-order deadlock (owner readable), and the same with owner unreadable
    write("mutex", [(0, [T(CAM, 1, "SIGWAIT", 10), T(CAM, 2, "MUTEX", 10, on_pid=CAM, on_tid=3),
                         T(CAM, 3, "MUTEX", 10, on_pid=CAM, on_tid=2)])], "A->B / B->A lock order")
    write("mutex_unknown", [(0, [T(CAM, 1, "SIGWAIT", 10), T(CAM, 2, "MUTEX", 10, on_pid=CAM),
                                 T(CAM, 3, "MUTEX", 10, on_pid=CAM)])], "mutex owner unreadable")
    write("self_mutex", [(0, [T(CAM, 1, "MUTEX", 10, on_pid=CAM, on_tid=1)])], "thread relocks its own mutex")

    # conservative cases: must NOT be reported as deadlock
    write("external", [(0, [T(UI, 1, "REPLY", 10, on_pid=1, chid=1), T(PLAN, 1, "RECEIVE", chid=1)])],
          "waiting on a process outside the snapshot (e.g. procnto)")
    write("pool", [(0, [T(UI, 1, "SEND", 10, on_pid=PLAN, chid=1), T(PLAN, 1, "REPLY", on_pid=FUS, chid=1),
                        T(PLAN, 2, "RECEIVE", chid=1), T(FUS, 1, "REPLY", on_pid=PLAN, chid=1)])],
          "server pool: one free thread breaks the would-be cycle")

    # adversarial input: malformed lines must be skipped, not crash or invent edges
    with open(os.path.join(OUT, "malformed.snap"), "w", newline="\n") as f:
        f.write("# adversarial input\nT pid=1 before any snap header\n@snap ts_ms=0 source=fixture\n"
                "T pid=4101 tid=1 name=knot-ui prio=999 state=BOGUS on_pid=4102\n"
                "T pid=4102 tid=1 name=knot-planner state=RECEIVE\n"
                "Tpid=7 garbage\n\n@snap\n"
                "T pid=4101 tid=1 name=knot-ui prio=10 state=SEND on_pid=4102 on_chid=1\n"
                "T pid=4102 tid=1 name=knot-planner prio=10 state=RECEIVE on_chid=1\n")


if __name__ == "__main__":
    main()
