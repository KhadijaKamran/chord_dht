# BUG_JOURNAL.md

Issues we **actually observed** while building this, in the order we hit them.

Rules for this file:

- Nothing goes in here that we did not reproduce and see with our own eyes
  (logs, a thread dump, a hung process).
- If something we expected does not reproduce, that is recorded too, honestly,
  as a "did not reproduce" note rather than a bug.

Template for each entry:

```
## BUG-n — <short title>

- **Symptom:**
- **How we noticed:**
- **Root cause:**
- **Fix:**
- **Lesson:**
```

---

## BUG-1 — XML-RPC cannot marshal a namedtuple (Stage 2)

- **Symptom:** the first node started fine, but every *joining* node died
  immediately with
  `xmlrpc.client.Fault: <Fault 1: "<class 'TypeError'>:cannot marshal
  <class '__main__.NodeRef'> objects">`, raised inside `join()` at
  `call(boot, "find_successor", self.id)`. The client then also failed with
  `ConnectionRefusedError` on those ports, because the processes were dead.
- **How we noticed:** ran the 3-node demo for the first time. Node 5001's log
  showed `listening` + `created a new ring`; node 5002's log stopped after
  `listening`, and the traceback appeared on stderr.
- **Root cause:** I assumed `NodeRef` would serialise as an array because a
  namedtuple *is* a tuple. It isn't that simple: `xmlrpc.client.Marshaller`
  dispatches on `type(value)` looked up in an exact-match dict, so a
  `NodeRef` subclass is never matched and falls through to the error. The
  failure happened on the **server** side while encoding the reply, which is
  why the joining node saw a `Fault` rather than a local `TypeError`.
- **Fix:** made the serialisation boundary explicit. `pack()` turns a NodeRef
  into a plain list on the way out, `as_ref()` rebuilds one on the way in, and
  `rpc_method()` wraps each registered function with `pack`. Every method
  inside `ChordNode` still takes and returns real NodeRefs.
- **Lesson:** "it's a subclass of a supported type" is not the same as "the
  library supports it" — dispatch by exact type is common in serialisers.
  Keep serialisation at one boundary rather than letting wire types leak into
  the domain code; the fix was two functions in one place instead of edits at
  every call site.

## BUG-2 — ID collision at M = 6 (Stage 2)

- **Symptom:** ports 5002 and 5003 both hash to ID 55.
- **How we noticed:** printed `hash_id` for ports 5001–5007 while choosing
  ports for the demo: `5001->24, 5002->55, 5003->55, 5004->23, 5005->6,
  5006->5, 5007->14`.
- **Root cause:** not a coding error — a consequence of `M = 6`. There are
  only 64 slots, so by the birthday bound a handful of nodes collide often.
  Two nodes sharing an ID breaks Chord's core assumption that an ID uniquely
  identifies a position, and `find_successor` can then return a node that is
  not the one you meant.
- **Fix:** none in the algorithm — we chose non-colliding ports for demos
  (5001, 5004, 5005, 5006, 5007) and added `--id` to set IDs explicitly for
  tests. Real Chord uses the full 160-bit SHA-1 output, where collisions are
  negligible.
- **Lesson (BUG-2):** shrinking an ID space to make logs readable is a real trade-off,
  not a free simplification. Check the collisions your chosen `M` implies
  before blaming the algorithm for a strange ring. We detect it at join time:
  if `find_successor(my_id)` returns our own ID, the ID is taken.

## BUG-3 — check-then-act race on `predecessor` (Stage 3)

- **Symptom:** node 24's log contains predecessor changes that its own guard
  in `notify` forbids. With five nodes joining at once and
  `--race-window 0.3`:

  ```
  19:09:22.354 [node 24][rpc-3]  predecessor -  -> 23
  19:09:22.379 [node 24][rpc-8]  predecessor 23 -> 24    <- in_open(24, 23, 24) is False
  19:09:22.380 [node 24][rpc-10] predecessor 23 -> 6     <- in_open(6, 23, 24)  is False
  19:09:22.394 [node 24][rpc-12] predecessor 6  -> 5     <- in_open(5, 6, 24)   is False
  19:09:22.412 [node 24][rpc-14] predecessor 5  -> 14    <- allowed
  ```

  Three of those five writes are transitions `notify`'s own condition would
  have rejected. Node 24 even set its predecessor to **itself** while a real
  predecessor (23) was already recorded.

- **How we noticed:** it appeared **unprompted on the very first five-node
  run**, with no race window at all — two request threads 5ms apart both
  reporting the same stale old value:

  ```
  19:07:56.888 [node 24][rpc-7] predecessor - -> 6
  19:07:56.893 [node 24][rpc-8] predecessor - -> 23
  ```

  `set_predecessor` logs *before* it assigns, so `rpc-8` must have read `None`
  before `rpc-7`'s write landed. Widening the window to 0.3s turned it into
  four threads in the same millisecond, all reading `None`:

  ```
  19:09:32.310 [node 24][rpc-8]  predecessor - -> 23
  19:09:32.310 [node 24][rpc-7]  predecessor - -> 24
  19:09:32.310 [node 24][rpc-9]  predecessor - -> 6
  19:09:32.310 [node 24][rpc-12] predecessor - -> 5
  ```

- **Root cause:** two defects, and the second is what made the first visible.

  1. `notify` is a read-check-write sequence on shared state with no lock:
     ```python
     pred = self.predecessor                                  # READ
     if pred is None or in_open(ref.id, pred.id, self.id):    # CHECK
         self.set_predecessor(ref)                            # WRITE
     ```
     Every joining node notifies the bootstrap node at almost the same
     instant, so several request threads sit inside those three lines at once.
     They all read the same `pred` — usually `None`, which bypasses the guard
     entirely — all pass, and all write. Last writer wins, correct or not. The
     guard is not wrong; it is evaluated against state that is already stale
     by the time the write happens.
  2. `set_predecessor` re-reads `self.predecessor` to build its log message,
     so the "old" value printed is a *third* read, taken later than the one
     the decision was based on. That is why the log shows `23 -> 24`: the
     decision was made against `None`, but by logging time the field said 23.

- **Fix (done in Stage 5):** one lock held across the whole read-check-write
  in `notify`. No remote call happens inside it, so this is a safe use of the
  lock.
- **Verified:** the identical five-node scenario with `--race-window 0.3`, run
  against the `v1-no-locks` tag (in a throwaway `git worktree`, so the working
  tree was untouched) and against the fixed code, checked by the same script.

  ```
  BEFORE  14 transitions | 1 forbidden | 5 extra writes from a stale None
          FORBIDDEN  node 24 rpc-12  6 -> 5   in_open(5, 6, 24) is False
          STALE-NONE node 24  3 threads each wrote from '-'
          STALE-NONE node  6  2 threads each wrote from '-'
          STALE-NONE node 14  3 threads each wrote from '-'
          VERDICT: RACE PRESENT

  AFTER   3 trials, 10-11 transitions each
          0 forbidden | 0 extra writes from a stale None
          VERDICT: CLEAN
  ```

  Two signatures were checked, because the first version of the check missed
  the race entirely and reported the broken code as clean:
  1. **FORBIDDEN** — a logged change `notify`'s guard would have rejected.
  2. **STALE-NONE** — more than one change claiming it came from `-` (None).
     Nothing resets predecessor to None before Stage 6, so a second such
     write means another thread still saw None after the first had written.

- **Honest note on severity:** the ring still converged to `RING: OK` within
  about 10 seconds in every trial, race window open or not. `stabilize` keeps
  re-notifying, and `notify`'s guard only ever moves the predecessor closer,
  so the bad values get overwritten. The race produces **transient** wrong
  state here, not permanent corruption. We still fix it, because:
  - it is only self-healing by luck of this particular guard; nothing
    guarantees it,
  - with keys stored, a wrong predecessor means wrong key ownership for the
    duration, which is lost reads and writes, and
  - `get_state` tears across the same fields (four separate reads), so the
    Stage 7 test cannot trust what it sees.

- **Lesson (BUG-3):** a correct validity check gives no protection if the state it
  checked can change before the write. "Read, decide, write" must be one
  atomic unit, not three statements that happen to be adjacent. And log the
  value you *decided against*, not a fresh read — otherwise the log describes
  a transition that never happened. Here that flaw was a gift: a log line
  showing a state change the code forbids is unambiguous proof of a race.

## BUG-4 — `threading.Lock` is not reentrant: a one-thread self-deadlock (Stage 4)

- **Symptom:** with one lock per node applied to every method that touches
  state, both nodes froze about one second after starting. No log lines after
  the first, and `client.py` never returned.
- **How we noticed:** `--dump-after 12` (which calls
  `faulthandler.dump_traceback_later(..., repeat=True)`). Node 24's dump:

  ```
  Thread 0x00001398 (most recent call first):
    File "node.py", line 241 in find_successor      <- with self.lock:
    File "node.py", line 337 in fix_fingers_once    <- self.find_successor(start)
    File "node.py", line 348 in _loop

  Thread 0x00000f64 (most recent call first):
    File "node.py", line 309 in stabilize_once      <- with self.lock:
    File "node.py", line 348 in _loop
  ```

  Two dumps six seconds apart were **byte-identical**, which is what
  distinguishes a deadlock from something merely slow.
- **Root cause:** `fix_fingers_once` acquired the lock and then called
  `find_successor`, which tries to acquire *the same lock on the same
  thread*. `threading.Lock` has no notion of an owner — a second `acquire()`
  blocks regardless of who holds it. So the `fix_fingers` thread waited
  forever for a lock it was holding itself. `stabilize` then blocked on that
  never-released lock, and every request thread after it.
- **Fix:** `threading.RLock()` — a reentrant lock, which records its owning
  thread and a recursion count, so the same thread may re-acquire it.
- **Superseded in Stage 5:** reverted to a plain `Lock`. `fix_fingers_once`
  no longer holds the lock while calling `find_successor` — it releases first
  — so there is nothing to re-enter. The reentrancy was treating the symptom.
- **Lesson:** the moment a locked method calls another locked method of the
  same object, a plain `Lock` self-deadlocks. Either use `RLock`, or keep
  locking out of the public methods and put it in one place at the top.
  Note what the dump gave us: the exact two lines, and the fact that the
  waiting thread *was* the holding thread — visible immediately from the call
  stack.

## BUG-5 — a node deadlocks against itself over the loopback (Stage 4)

- **Symptom:** with `RLock`, BUG-4 was gone and the nodes still froze about a
  second after start, permanently. `python client.py state 127.0.0.1:5001`
  hung with no output and had to be killed. `faulthandler` produced **7
  identical dumps on node 24 and 6 on node 23 across ~25 seconds**.
- **How we noticed:** node 24's final dump, trimmed to our own frames:

  ```
  Thread 0x00003a94:  node.py:214 in get_state          <- with self.lock:   (our client)
  Thread 0x0000242c:  node.py:196 in get_predecessor    <- with self.lock:
  Thread 0x00005638:  node.py:196 in get_predecessor    <- with self.lock:
  Thread 0x00003524:  node.py:338 in fix_fingers_once   <- with self.lock:
  Thread 0x00004594:  socket.py:704 in readinto
                      node.py:88  in call
                      node.py:317 in stabilize_once     <- HOLDS the lock
  Thread 0x00003320:  selectors.py:315 in _select       <- rpc-accept, healthy
  ```

  One thread holds the lock and is blocked in `recv()` on a socket. Four
  threads are blocked trying to acquire that lock. Node 23's dump is the same
  shape: its `stabilize` is at `node.py:317` in `readinto`, holding node 23's
  lock, waiting on node 24.
- **Root cause:** `stabilize_once` holds the lock across two remote calls.
  The first node in a ring is **its own successor**, so its very first
  `stabilize` pass sends `get_predecessor` to *its own port* while holding its
  own lock. That request arrives on a **different thread** (`rpc-N`), which
  needs the same lock. `RLock` permits re-entry only by the *owning thread*,
  and an RPC to yourself is a different thread — so it blocks. `stabilize`
  waits for a reply that its own blocked handler will never produce.

  This is **deterministic, not a race**: a lone node deadlocks on its first
  pass every single time, regardless of `--race-window`. Node 23 is then
  collateral — its `stabilize` blocks on node 24 while holding node 23's own
  lock, so node 23 dies too, and a client request to either node hangs.
- **Honest note:** the classic mutual deadlock (A waits on B's lock while B
  waits on A's) is the *same mechanism* and we never reached it, because the
  single-node self-deadlock fires first and is deterministic. That makes the
  bug worse than the textbook version: you do not need two nodes to
  reproduce it, and with this code a ring can never even form.

- **Follow-up: why did the first join ever succeed?** In the original run the
  logs looked contradictory — node 24 deadlocked ~1.5s after start, yet node
  23 joined successfully. Reconstructing from timestamps:

  ```
  56.354  node 24 background threads created; _loop waits 1.0s FIRST,
          so the first stabilize pass is not due until 57.35
  57.19   node 23's join: ping + find_successor on node 24 -- lock free, OK
  57.20   node 23's join: notify -> rpc-3 takes the lock, sleeps 0.5s
  57.35   node 24's stabilize wakes, blocks on the lock behind rpc-3
  57.705  rpc-3 writes predecessor -> 23 and releases
  57.705  stabilize acquires the lock, sleeps 0.5s
  58.2    stabilize calls get_predecessor on its OWN port -> deadlock
  ```

  So the join only worked because it landed inside the ~1 second grace period
  before node 24's first `stabilize` tick. `_loop` calls
  `stop_event.wait(interval)` *before* the first pass, and that accidental
  delay is the only reason a ring can form here at all.

- **Confirmed by experiment:** started node 24, waited 4 seconds, then started
  node 23. Node 23's log stops mid-join and never recovers:

  ```
  23:24:37.929 [node 23][MainThread] listening on 127.0.0.1:5004
  23:24:37.982 [node 23][MainThread] joining via node 24 at 127.0.0.1:5001
  ```

  Its thread dump shows `MainThread` blocked inside the join itself:

  ```
  Thread 0x00004b88 (most recent call first):
    socket.py:704  in readinto
    xmlrpc/client.py:1122 in __call__
    node.py:88  in call
    node.py:288 in join          <- call(boot, "find_successor", self.id)
    node.py:445 in main
  ```

  Note what *did* get through: line 284's `ping` succeeded — that is why the
  `joining via node 24` line exists at all. **`ping` is the one method that
  takes no lock, and it is the only one still answering.** That is direct
  evidence for keeping liveness checks lock-free, which Stage 6 depends on.

## BUG-6 — the thread dump was registered too late to see the bug (Stage 4)

- **Symptom:** running the late-join experiment with `--dump-after 5`
  produced **no dump at all**, even though the process was clearly wedged for
  14 seconds.
- **How we noticed:** expected a dump showing where the join hung; the stderr
  file was empty.
- **Root cause:** `faulthandler.dump_traceback_later(...)` was called *after*
  `node.join(...)` in `main`. When the join hung, control never reached the
  registration, so no timer was ever armed. The diagnostic could not
  diagnose the one failure we needed it for.
- **Fix:** moved the registration to immediately after `logging.basicConfig`,
  before the server starts and before anything can block.
- **Lesson:** arm your diagnostics before any code that can block. A debug
  hook placed after the risky operation only works when nothing goes wrong.
- **Fix (done in Stage 5):** never hold the lock across a remote call. Copy
  what we need under the lock, release it, make the call, re-acquire, re-check
  that nothing changed, then write. Three lock blocks contained a `call()`
  (`stabilize_once`, `find_successor`, `fix_fingers_once`); fixing those three
  removed all five possible deadlock cycles at once.
- **Verified:** the scenario that previously hung the join forever — start
  node 24, wait 4 seconds, then join — now completes:

  ```
  23:50:06.928 [node 23][MainThread] joining via node 24 at 127.0.0.1:5001
  23:50:06.941 [node 23][MainThread] successor 23 -> 24
  23:50:07.463 [node 24][rpc-9]      predecessor 24 -> 23
  23:50:08.012 [node 24][stabilize]  successor 24 -> 23
  RING: OK   walk: 23 -> 24 -> 23   visited 2 of 2
  ```

  And the thread dump now shows every thread idle rather than blocked:

  ```
  Thread 0x000052b4:  node.py:379 in _loop     <- stop_event.wait(), idle
  Thread 0x00004d2c:  node.py:379 in _loop     <- idle
  Thread 0x00002ae8:  selectors.py:315 _select <- rpc-accept, idle
  Thread 0x000052f8:  node.py:485 in main      <- time.sleep, idle
  ```

  No thread in `readinto`, none parked on `with self.lock:`. Compare with
  BUG-5's dump, where one thread held the lock inside `recv()` and four were
  queued behind it.
- **Also in Stage 5:** `RLock` reverted to a plain `Lock`. Reentrancy was only
  needed because locked methods called other locked methods; with the scope
  fixed, nothing nests. A plain `Lock` now deadlocks loudly if anyone
  reintroduces nesting, where an `RLock` would hide it.
- **Lesson:** **`RLock` fixes same-thread re-entry; it does nothing here,
  because the thread that needs the lock is a different thread.** The real
  rule is about scope, not lock type: a lock may be held across work you
  control and bounded, never across an operation whose completion depends on
  another process. A local mutex plus a remote wait is a cycle you cannot see
  from inside either process — each one just looks like a thread waiting on
  the network.
