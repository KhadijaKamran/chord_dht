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

### Spoken version: why M = 6 and why O(log N)

> I used M = 6, so IDs are 6 bits, giving a ring of 64 positions. That's just
> to keep the logs readable; real Chord uses 160-bit SHA-1 IDs. Each node
> keeps M fingers, because finger *i* jumps 2 to the power *i* ahead, so the
> jumps are 1, 2, 4, up to 32, which is half the ring. Each lookup hop takes
> the largest jump that doesn't pass the key, so the distance halves every
> hop, and a lookup takes O(log N) hops, where N is the number of nodes.

### Questions I got wrong, and the right answers

**Q: why is `find_successor` half-open `(n, successor]` but
`closest_preceding_finger` fully open `(n, key)`?**

The ownership half I had right: a node owns the arc `(predecessor, self]`,
closed at the top because a node owns the key equal to its own ID. So "is this
key mine to hand off?" is exactly `key ∈ (n, successor]`.

What I got wrong was the reason both ends are open in
`closest_preceding_finger`. I said closing the far end would return the
previous node instead of the successor; it wouldn't — it would let us forward
to a finger whose ID *is* the key, and that node is the correct answer anyway,
just one hop later. The real reasons are one end at a time:

- **Open at `a` (`f.id != self.id`)** is load bearing. A node's fingers often
  point back at itself — a lone node's whole table is self, and in a small ring
  the near fingers wrap round to self. Closed at `a`, we would forward the
  query to *ourselves*: infinite recursion. The `if nxt.id == self.id` guard in
  `find_successor` is the second line of defence.
- **Open at `b` (`f.id != key`)** buys an *invariant* rather than preventing a
  wrong answer: every hop lands strictly before the key. That is what makes
  "each hop makes progress and never overshoots" true, which is the whole
  termination argument.

**Q: if a node's entire finger table is stale or wrong but its successor
pointer is correct, is `find_successor` still correct?**

I said no. The answer is **yes**. A node only *answers* when
`key ∈ (self, successor]` — a fact about its successor, never its fingers. A
node only *forwards* to a finger strictly inside `(self, key)` — strictly
closer, never past the key. So a bad finger can only send the query to some
node that still precedes the key, where the same two rules apply again. Worst
case every finger is useless, `closest_preceding_finger` returns self, the
guard fires, and lookup walks the successor chain one node at a time: O(N)
instead of O(log N), **still correct**.

> **Successors are correctness. Fingers are performance.**

This is why Stage 3 has two separate background loops, and it tells us where
the dangerous races are:

| Loop | Repairs | If it lags behind |
| --- | --- | --- |
| `stabilize` | successor / predecessor | lookups return **wrong answers** |
| `fix_fingers` | finger table | lookups get **slow**, never wrong |

## Stage 2 — Networking and join

**Built:** `RPCServer` (a `ThreadingMixIn` XML-RPC server), the six RPC
methods (`get_successor`, `get_predecessor`, `find_successor`, `notify`,
`ping`, `get_state`), the `pack` / `as_ref` / `rpc_method` serialisation
boundary, `create()` and `join()`, a `--port/--join/--id` CLI, and
`client.py`.

**Result:** three nodes (IDs 24, 55, 23) joined, and the ring was
**deliberately left broken** — see below. One real bug recorded: BUG-1.

**Concepts**

- **A thread per request.** `socketserver.ThreadingMixIn` overrides
  `process_request_thread`, so each incoming XML-RPC call runs on a new
  thread. A node can therefore answer several peers at once — and those
  threads all touch the same `self.successor` and `self.predecessor`. This is
  the exact line where the project acquires shared mutable state.
- **`daemon_threads = True`.** Request threads must not keep the process
  alive, or Ctrl+C would hang waiting for a stuck handler.
- **Naming threads.** Request threads are renamed `rpc-1`, `rpc-2`, … because
  the log line `[node <id>][<thread name>]` is the main instrument for the
  rest of the project. In the demo you can see `[node 24][rpc-3]` and
  `[node 24][rpc-6]` changing node 24's predecessor — two *different* request
  threads mutating the same field. That is Stage 3's race in embryo.
- **Serialisation is a boundary, not a sprinkle.** `pack` on the way out,
  `as_ref` on the way in, both called from exactly one place. The class itself
  never thinks about the wire.
- **`allow_none=True`** is needed on both server and proxy, because
  `get_predecessor` legitimately returns `None`.
- **The server runs in its own thread** so the main thread can perform the
  join *after* the socket is listening — otherwise the node we notify could
  call us back before we can answer.
- **Join is not enough, on purpose.** A joining node asks any member for
  `find_successor(my_id)`, points its successor there, and notifies that
  successor. Nothing tells the node that *used to* point at our successor to
  point at us instead. Observed with IDs 23, 24, 55:

  | node | successor | should be |
  | --- | --- | --- |
  | 23 | 24 | 24 ✅ |
  | 24 | **24** | 55 ❌ |
  | 55 | 24 | 23 ❌ |

  and `lookup 40` returned node 24 when the right answer is node 55. This is
  not a bug to fix by hand — it is why `stabilize` exists. Join sets up a
  *partial* ring; a background loop converges it. That split is the whole
  reason Chord tolerates nodes arriving and leaving at any time, and it is
  also why a node's state is being rewritten in the background while requests
  arrive — the setup for Stages 3–5.
- **`successor_list` is not maintained yet**, so `client.py` still shows the
  initial value (the node's own ref). Stage 6 fills it in.
