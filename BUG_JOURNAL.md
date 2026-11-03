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
- **Lesson:** shrinking an ID space to make logs readable is a real trade-off,
  not a free simplification. Check the collisions your chosen `M` implies
  before blaming the algorithm for a strange ring. We detect it at join time:
  if `find_successor(my_id)` returns our own ID, the ID is taken.
