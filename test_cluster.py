"""
test_cluster.py -- end-to-end test against a real five-node ring.

Starts five node processes, waits for the ring to converge, checks every
successor and predecessor against the ring the live IDs imply, runs lookups
from several threads at once, then kills a node and checks again.

    python test_cluster.py

Logs for each node land in logs\\<port>.log so a failure can be investigated
afterwards.
"""

import os
import subprocess
import sys
import threading
import time
import xmlrpc.client

from node import RING, hash_id

HOST = "127.0.0.1"
PORTS = [5001, 5004, 5005, 5006, 5007]      # ids 24, 23, 6, 5, 14
LOG_DIR = "logs"

CONVERGE_TIMEOUT = 30.0     # seconds to wait for a correct ring
STABLE_PASSES = 3           # consecutive clean checks before we believe it
LOOKUP_THREADS = 5


def address(port):
    return "%s:%d" % (HOST, port)


def proxy(addr):
    return xmlrpc.client.ServerProxy("http://%s/" % addr, allow_none=True)


def start_node(port, join=None):
    args = [sys.executable, "-u", "node.py", "--port", str(port)]
    if join:
        args += ["--join", join]
    log = open(os.path.join(LOG_DIR, "%d.log" % port), "w", encoding="utf-8")
    return subprocess.Popen(args, stdout=log, stderr=subprocess.STDOUT), log


def get_states(addrs):
    """get_state from every address that answers.  Silent on failure, because
    a node being down is an expected condition in this test."""
    states = {}
    for a in addrs:
        try:
            states[a] = proxy(a).get_state()
        except Exception:
            pass
    return states


def expected_owner(key, ids):
    """The right answer, computed the slow obvious way."""
    for node_id in sorted(ids):
        if node_id >= key:
            return node_id
    return min(ids)             # wrapped past the end of the ring


def ring_errors(states):
    """Complaints about the ring these states describe.  Empty means correct."""
    ids = sorted(s["id"] for s in states.values())
    errors = []
    for s in sorted(states.values(), key=lambda s: s["id"]):
        i = ids.index(s["id"])
        want_succ = ids[(i + 1) % len(ids)]
        want_pred = ids[(i - 1) % len(ids)]
        succ = s["successor"][0]
        pred = s["predecessor"][0] if s["predecessor"] else None
        if succ != want_succ:
            errors.append("node %d successor is %s, expected %d"
                          % (s["id"], succ, want_succ))
        if pred != want_pred:
            errors.append("node %d predecessor is %s, expected %d"
                          % (s["id"], pred, want_pred))
    return errors


def wait_for_ring(addrs, expect_nodes, timeout):
    """Wait until the ring is correct on STABLE_PASSES checks in a row.

    The repeated check matters.  Reading five nodes one at a time is not a
    snapshot: the ring can change between the first read and the last, so a
    single pass can report a state the system never actually held.  (We hit
    exactly that while building this -- a check that claimed to have visited
    4 of 3 nodes.)  Requiring several consecutive clean passes is the cheap
    way to tell "converged" from "caught mid-change".
    """
    deadline = time.time() + timeout
    streak = 0
    last = ["no node answered"]
    while time.time() < deadline:
        states = get_states(addrs)
        if len(states) == expect_nodes:
            last = ring_errors(states)
            if not last:
                streak += 1
                if streak >= STABLE_PASSES:
                    return True, []
            else:
                streak = 0
        else:
            streak = 0
            last = ["%d of %d nodes answered" % (len(states), expect_nodes)]
        time.sleep(0.5)
    return False, last


def concurrent_lookups(addrs, ids):
    """Every key, looked up from several threads at once."""
    errors = []
    guard = threading.Lock()

    def worker(n):
        # One proxy per thread: ServerProxy holds a connection and is not
        # thread safe, so sharing one would be a bug in the test itself.
        p = proxy(addrs[n % len(addrs)])
        for key in range(RING):
            try:
                got = p.find_successor(key)[0]
            except Exception as exc:
                with guard:
                    errors.append("thread %d: key %d raised %s"
                                  % (n, key, type(exc).__name__))
                continue
            want = expected_owner(key, ids)
            if got != want:
                with guard:
                    errors.append("thread %d: key %d -> %d, expected %d"
                                  % (n, key, got, want))

    threads = [threading.Thread(target=worker, args=(n,), name="lookup-%d" % n)
               for n in range(LOOKUP_THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return errors


def report(results, name, ok, details=()):
    print("  %s  %s" % ("PASS" if ok else "FAIL", name))
    for line in list(details)[:8]:
        print("        %s" % line)
    results.append((name, ok))


def main():
    os.makedirs(LOG_DIR, exist_ok=True)
    ids = {p: hash_id(address(p)) for p in PORTS}
    print("ports -> ids: %s" % ", ".join("%d->%d" % (p, i)
                                         for p, i in ids.items()))

    # At m = 6 there are only 64 slots, so two ports really can collide
    # (5002 and 5003 both hash to 55).  Fail loudly rather than confusingly.
    if len(set(ids.values())) != len(ids):
        print("FAIL  chosen ports have colliding ids -- pick others")
        return 1

    results = []
    procs, logs = {}, []
    try:
        print("\n-- phase 1: start five nodes --")
        procs[PORTS[0]], log = start_node(PORTS[0])
        logs.append(log)
        time.sleep(1.0)                 # let the first node bind and create
        for port in PORTS[1:]:
            procs[port], log = start_node(port, join=address(PORTS[0]))
            logs.append(log)
        addrs = [address(p) for p in PORTS]

        print("\n-- phase 2: wait for the ring to converge --")
        ok, errs = wait_for_ring(addrs, len(PORTS), CONVERGE_TIMEOUT)
        report(results, "five-node ring converges", ok, errs)
        if not ok:
            return 1                    # nothing below is meaningful

        print("\n-- phase 3: %d threads looking up all %d keys --"
              % (LOOKUP_THREADS, RING))
        errs = concurrent_lookups(addrs, list(ids.values()))
        report(results, "%d concurrent lookups agree with the sorted ring"
               % (LOOKUP_THREADS * RING), not errs, errs)

        victim = PORTS[-1]
        print("\n-- phase 4: kill node %d (port %d) and re-check --"
              % (ids[victim], victim))
        procs.pop(victim).terminate()
        survivors = [address(p) for p in PORTS if p != victim]
        ok, errs = wait_for_ring(survivors, len(survivors), CONVERGE_TIMEOUT)
        if ok:
            report(results, "ring heals after a node is killed", True)
        else:
            # Expected until Stage 6: nothing yet treats a failed call as a
            # dead node, so the survivors keep pointing at the corpse.
            print("  XFAIL ring does not heal -- failure handling is Stage 6,")
            print("        which is not built yet.  Observed:")
            for line in errs[:6]:
                print("        %s" % line)

    finally:
        for proc in procs.values():
            proc.terminate()
        for proc in procs.values():
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
        for log in logs:
            log.close()

    passed = sum(1 for _, ok in results if ok)
    print("\n%s  %d of %d checks passed   (logs in %s\\)"
          % ("PASS" if passed == len(results) else "FAIL",
             passed, len(results), LOG_DIR))
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
