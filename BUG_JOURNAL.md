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

- **Fix:** deferred to Stage 5 — hold one lock across the whole read-check-
  write, and pass the value the decision was based on into the setter instead
  of re-reading it.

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

- **Lesson:** a correct validity check gives no protection if the state it
  checked can change before the write. "Read, decide, write" must be one
  atomic unit, not three statements that happen to be adjacent. And log the
  value you *decided against*, not a fresh read — otherwise the log describes
  a transition that never happened. Here that flaw was a gift: a log line
  showing a state change the code forbids is unambiguous proof of a race.
