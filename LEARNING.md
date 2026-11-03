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
