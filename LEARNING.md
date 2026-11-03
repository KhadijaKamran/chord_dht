# LEARNING.md

Running notes: what each stage built and the concepts behind it.

## Stage 0 — Setup

**Built:** git repo, `README.md`, `LEARNING.md`, `BUG_JOURNAL.md`, `.gitignore`.

**Concepts**

- **Process vs thread.** Each node is its own OS process with its own memory
  and its own GIL. Threads live *inside* one node and share its memory. All
  the races we will study are between threads inside a single node; between
  nodes the only channel is RPC.
- **RPC (remote procedure call).** `find_successor(42)` looks like a function
  call but is a network round trip: it can be slow, it can hang, it can fail.
  Code that holds a lock across one of these is code that can deadlock.
- **Request threads vs background threads.** A `ThreadingMixIn` XML-RPC server
  spawns a thread per incoming call, so a node answers many peers at once.
  Separately, we run our own loops (`stabilize`, `fix_fingers`) that repair the
  ring on a timer. Both kinds of thread read and write the same node state.
- **Why Chord needs background repair at all.** Join and leave are not atomic
  across the ring. A new node's successor pointer is set at join time, but
  everyone else's pointers are fixed later, incrementally, by `stabilize`.
  The ring is "eventually correct", which is exactly why intermediate
  inconsistent states are observable — and worth logging.
- **Immutable references.** `NodeRef(id, address)` is a namedtuple. Swapping
  `self.successor` to a new `NodeRef` is a single attribute assignment; no
  other thread can see a half-updated node reference.

## Stage 1 — Ring logic and lookup

**Built:** `node.py` with `hash_id`, `in_open`, `in_half_open`, `NodeRef`,
the `call()` seam, and `ChordNode` with `closest_preceding_finger` and
`find_successor`. `test_ring.py` checks the helpers and runs every key from
every node on a static 10-node ring.

**Result:** 640/640 lookups correct; worst case 3 forwarding hops for 10
nodes (log2(10) = 3.3).

**Concepts**

- **The ring is modular arithmetic.** Key `k` belongs to the first node at or
  after `k`, wrapping past 63 to 0. Every pointer question is "is x in this
  clockwise arc?", which is why two interval helpers carry the whole design.
- **Open vs half-open, and why.** `find_successor` uses `(n, successor]` —
  closed at the top, because the successor *does* own the key equal to its own
  ID. `closest_preceding_finger` uses `(n, key)` — open at both ends, because
  we must not forward to ourselves (infinite loop) nor past the key.
- **Wraparound.** When `a > b` the arc crosses 0, so the test flips from
  "between" to "outside": `x > a or x < b`. The `a == b` case is a deliberate
  convention: for `in_open` it means the whole ring except `a`, for
  `in_half_open` the whole ring. That convention is what makes a lone node
  answer `find_successor` correctly — its successor is itself.
- **Why lookup is O(log N).** `finger[i]` points at the node responsible for
  `id + 2**i`, so the table is a set of power-of-two shortcuts. Scanning it
  from the far end down takes the biggest hop that does not overshoot the key,
  which at least halves the remaining distance every time. Hence ~log2(N)
  hops, measured as 3 for 10 nodes.
- **Recursive forwarding.** `find_successor` forwards by *calling* the next
  node and returning its answer. That keeps the client simple, but it means a
  request thread on node B sits blocked while node C works. That blocking is
  the raw material for the Stage 4 deadlock.
- **One seam for all remote calls.** `call(ref, method, *args)` is the only
  place a node talks to another node. In Stage 1 it is a dict lookup; Stage 2
  makes it XML-RPC; Stage 6 adds timeouts and dead-node handling. One function
  body changes each time instead of a dozen call sites.
- **Testing the maths before adding threads.** The static ring has perfect
  pointers and one thread, so a lookup failure can only be arithmetic. From
  Stage 3 on, this test is the alibi that lets us blame concurrency.
