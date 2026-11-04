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

### Spoken version: how the RPC layer works

> Each node is its own OS process, so one node can't touch another's memory.
> The only way they talk is over the network, and I used XML-RPC from the
> standard library.
>
> On the calling side I make a `ServerProxy` pointed at the other node's
> address. It has no methods of its own — when I write
> `proxy.find_successor(42)`, it intercepts that attribute access, turns the
> method name and arguments into a small XML document, POSTs it over HTTP,
> blocks until the reply arrives, and parses the reply back into Python
> values. On the receiving side each node runs a `SimpleXMLRPCServer` doing
> the mirror image: it parses the XML into a name and arguments, looks the
> name up in a table I filled with `register_function`, calls my function on
> a fresh thread, and encodes the return value back into XML.
>
> I wrote none of that encoding. The only thing I added is a `pack`/`as_ref`
> pair, because my `NodeRef` namedtuple isn't a type XML-RPC recognises — it
> dispatches on the exact type, so a tuple subclass isn't matched. That was
> my first real bug.
>
> The point I'd actually make is this: RPC's whole purpose is to make a
> remote call *look* local, and that's exactly what makes it dangerous. One
> line — `call(ref, "find_successor", key)` — reads like a function call, but
> it's a TCP connection, two XML documents, and another process's thread
> scheduler. It can take hundreds of milliseconds, it can hang forever, or it
> can fail outright. Every concurrency bug in this project came from that
> line being treated as cheap and reliable. Which is why the rule I ended up
> with is: never hold a lock across it.

### The round trip, in full

```
OUR PROCESS (caller)                     NODE 5001 (callee)
────────────────────                     ──────────────────
call(ref, "find_successor", 42)
  proxy.find_successor(42)
    (1) Python args -> XML
    (2) HTTP POST   ───────────────────>  (3) receives the POST
                                          (4) XML -> Python
                                              name = "find_successor"
                                              args = (42,)
                                          (5) look name up in the dict
                                              filled by register_function
                                          (6) call it on a NEW thread,
                                              named rpc-7:
                                                wrapper(42)
                                                  pack(node.find_successor(42))
                                          (7) Python -> XML
    (9) XML -> Python <─────────────────  (8) HTTP response
        [55, "127.0.0.1:5002"]
  as_ref(...) -> NodeRef(55, "...")
```

Steps 1, 2, 8, 9 are `ServerProxy`. Steps 3, 4, 5, 7 are
`SimpleXMLRPCServer`. We wrote only step 6, plus `pack`/`as_ref`. There is no
XML document stored anywhere — each one is built in memory for a single call
and discarded.

### The three ways a remote call fails

Worth memorising, because the exception type tells you which problem you have:

| What you see | What it means | Where it is handled |
| --- | --- | --- |
| `xmlrpc.client.Fault` | the other node ran our code and it raised *there*; the server packaged the exception into a `<fault>` reply and `ServerProxy` re-raised it locally | fix the bug — this is how BUG-1 appeared |
| `ConnectionRefusedError` | nothing is listening on that port — the node is dead or never started | Stage 6: treat as a dead node |
| nothing — it just hangs | the node is listening but slow, or its handler is stuck | Stage 6: socket timeout |

A remote exception arriving as a local exception is RPC disguising distance
again: the traceback points at our `call()` line, which is where the error
*surfaced*, not where it *happened*.

### What a node's state is, and what actually needs a lock

Seven attributes, and the split between them is the answer to "what does your
lock protect?":

| Attribute | Changes after startup? | Needs protecting? |
| --- | --- | --- |
| `address`, `id`, `ref` | never — set in `__init__` | **no**, any thread may read freely |
| `successor` | constantly | **yes** |
| `predecessor` | constantly | **yes** |
| `finger` | constantly | **yes** |
| `successor_list` | constantly (Stage 6) | **yes** |

Two defaults carry weight: `successor = self.ref` (a lone node is its own
successor, so `in_half_open(key, n, n)` hits the whole-ring case and it claims
every key) and `predecessor = None` (a node cannot guess its predecessor —
someone must `notify` it), which is why `allow_none=True` is needed on the
wire.

### Two bugs immutability prevents (not one)

`self.finger = [self.ref] * M` puts the **same object** in all six slots.

| Bug | Threads needed | What goes wrong |
| --- | --- | --- |
| Aliasing | 1 | if `NodeRef` were mutable, `self.finger[3].id = 55` would change *all six* fingers, because all six slots are one object. Routing collapses — every key forwards to the same node. |
| Torn read | 2 | a reader catches the object between two field writes and sees a new id with an old address: a node that never existed. |

Because `NodeRef` is immutable the only way to change a finger is
`self.finger[3] = NodeRef(...)` — replace the slot, never touch the object —
and both bugs become impossible to write.

### Check-then-act: the race already sitting in `notify`

`notify` reads, checks, then writes:

```python
pred = self.predecessor                                   # READ
if pred is None or in_open(ref.id, pred.id, self.id):     # CHECK
    self.set_predecessor(ref)                             # WRITE
```

In the ring `23 -> 24 -> 55 -> 23`, node 24's predecessor should be 23, and
that guard is *correct*: `in_open(55, 23, 24)` is `False`, so a `notify(55)`
would be rejected. But with two request threads and no lock:

```
X: reads self.predecessor            -> 24
Y: reads self.predecessor            -> 24
Y: logs  "predecessor 24 -> 55"
X: logs  "predecessor 24 -> 23"
X: writes self.predecessor = 23
Y: writes self.predecessor = 55
```

Both threads evaluated the guard against the stale value 24, so both passed,
and node 24 ends up with the wrong predecessor — **a wrong pointer produced by
a correct check**. That is a *check-then-act race*: the condition was true when
checked and false by the time it was acted on. The check is not wrong, it is
stale. The GIL does not help: it guarantees one bytecode at a time, not that
three lines run together.

Note the log in that trace ends with `predecessor 24 -> 23` while the real
value is 55 — **the log lies about the current state**. Since logs are this
project's only diagnostic instrument, that is the worst available failure.
(`logging` itself is thread-safe and never interleaves mid-line; the unsafe
part is our read-log-write sequence around it.)

This fixes the shape of the Stage 5 fix: a lock around the *write* alone is
useless. The read, the check and the write must happen inside one lock hold.
And when a remote call sits in the middle of that sequence — exactly
`stabilize`'s shape — we cannot hold the lock across it, so we must re-read and
**re-check** after re-acquiring.

### Recursive vs iterative lookup, and why it decides our failure behaviour

`find_successor` forwards **recursively**: node A asks node B, B asks C, C
answers, and the answer travels back down the same chain. The alternative is
**iterative**: a node that doesn't know the answer replies immediately with
"I don't know, ask node C", and the *client* makes the next hop itself.

| | Recursive (what we built) | Iterative |
| --- | --- | --- |
| Who makes each hop | the previous node | the client |
| Client complexity | trivial — one call, one answer | must loop until it gets a final answer |
| Threads blocked during a 4-hop lookup | **4**, one per process in the chain, all idle | 0 — each node answers and is free again |
| One slow or hung node on the path | **hangs everyone behind it**, including the client | affects only that one hop |
| Can a node block on another node? | yes — this is what allows deadlock | no |

The key fact about the recursive version: while node A waits for node B, A's
request thread is parked inside a `recv()` syscall. It uses **no CPU** — the
OS takes it off the runnable list entirely — but it is still a live thread,
and it still holds whatever that thread was holding. A 4-hop lookup means four
blocked threads across four processes, each waiting on the next.

So a lookup is only as responsive as the slowest node on its path, and the
blocking chain reaches all the way back to the client's terminal: if the last
node never replies, the client just sits there with no output.

We chose recursive because the client stays simple — and that choice is
precisely what makes the Stage 4 deadlock possible.

### Why a deadlock becomes possible once we add a lock

Nothing deadlocks yet, because there is no lock. The ingredients are already
in place though, and it is worth seeing the shape before we build it:

1. **`ThreadingMixIn` means a node has several threads touching one pile of
   state** — request threads, plus the background loops coming in Stage 3.
2. **Shared mutable state needs a lock**, or a read-then-write sequence can be
   interleaved by another thread.
3. **A node both answers calls and makes calls.** Two nodes calling each other
   at the same instant is the normal case, not an edge case.
4. **A remote call can block indefinitely** (no timeout) and does not release
   anything the calling thread holds.

Put a single lock per node around "all node state", and then write
`stabilize` the obvious way — take the lock, do the work including the remote
call, release — and you get:

```
node A: stabilize holds A's lock, calls B.get_predecessor()  -> waits on B
node B: stabilize holds B's lock, calls A.get_predecessor()  -> waits on A
```

A's request thread for B's call cannot run, because A's lock is held by A's own
stabilize. Same on B. Neither lock is ever released, neither call ever returns,
both nodes freeze. A cycle of two threads each holding what the other needs —
the textbook definition of deadlock, except the waiting happens across a
network, which is why it is easy to write by accident.

The fix is not a cleverer lock. It is **never hold a lock across a remote
call**: copy what you need under the lock, release it, make the call, then
re-acquire and re-check. That is Stage 5.

### Python syntax worth being able to explain

- **`*args` in a `def` collects**; **`*args` in a call spreads.** Same symbol,
  opposite directions. `call(ref, method, *args)` collects whatever arguments
  arrive; `getattr(proxy, method)(*args)` spreads them back out. That is how
  one function forwards any method with any number of arguments.
- **`getattr(obj, "name")` is `obj.name` with the name as a string**, so the
  name can come from a variable. It returns the method *without* calling it —
  hence the two sets of brackets in `getattr(proxy, method)(*args)`.
- **`ServerProxy` has no methods.** Python calls `__getattr__` as a last
  resort when an attribute is missing, and `ServerProxy` uses that hook to
  record whatever name you asked for. `proxy.banana` succeeds locally; it only
  fails when called, from the far end.
- **A closure** is an inner function that keeps access to the outer
  function's variables after the outer one has returned. `rpc_method(fn)`
  returns `wrapper`, and `wrapper` still knows what `fn` is.
- **Why a wrapper rather than calling the method directly:** we are not
  calling it, we are handing it to the server to call later. Registering the
  bare method crashes (BUG-1), and putting `pack` inside the method would
  break local callers — `find_successor` is called both remotely *and* by our
  own code, which wants a real `NodeRef`. The wrapper is the only code that
  knows the call came from the wire.

## Stage 3 — Background threads, no locks, and the GIL  `[v1-no-locks]`

**Built:** `stabilize_once`, `fix_fingers_once`, a generic `_loop` driven by a
`threading.Event`, `start_background`, `stop`, and a `--race-window`
diagnostic flag.

**Result:** the ring now converges on its own — five nodes joining at once go
from `RING: BROKEN` to `RING: OK` in about 10 seconds. And one real race
observed and recorded as BUG-3.

### How stabilize converges a ring with no global view

Every node, once a second, asks one question: *"successor, who is your
predecessor?"*

```python
succ = self.successor
x = as_ref(call(succ, "get_predecessor"))
if x is not None and in_open(x.id, self.id, succ.id):
    self.set_successor(x)       # x joined between us; we were skipping it
    succ = x
call(succ, "notify", list(self.ref))
```

If the answer is a node sitting *between* us and our successor, that node
joined after we set our pointer and we have been stepping over it — so it
becomes our successor. Then we `notify` our successor unconditionally, which
is the only way any node ever learns it has a predecessor.

Observed on node 24, walking its pointer inward one hop per second until it
found its true successor:

```
19:07:56.906 [node 24][stabilize] successor 24 -> 23
19:07:57.926 [node 24][stabilize] successor 23 -> 14
19:07:59.985 [node 24][stabilize] successor 14 -> 6
19:08:01.044 [node 24][stabilize] successor 6  -> 5
```

Nobody told node 24 the ring membership. It discovered it one question at a
time. That is the whole idea.

`fix_fingers_once` repairs **one** finger per pass, round robin, by calling
`find_successor` on that finger's start. Slow on purpose: a stale finger costs
hops, never correctness (see "Successors are correctness, fingers are
performance"), so it does not deserve urgency.

### Stopping threads properly: `Event.wait` instead of `sleep`

```python
while not self.stop_event.wait(interval):
    once()
```

`Event.wait(interval)` sleeps *and* watches for the stop signal in one call,
returning `True` only if the event was set. So `stop()` takes effect
immediately rather than after the current sleep finishes. With
`while not stopped: do(); time.sleep(1)` a shutdown would be stuck waiting out
up to a full second per thread — and that pattern is how shutdown hangs get
written.

The loop also catches and logs exceptions. Without that, one transient network
error kills the thread silently and the node keeps serving requests while
never repairing itself again: healthy from the outside, quietly rotting.

### Which state two kinds of thread touch

```
python node.py --port 5001            one OS process
├── MainThread     args, server, join, then idles
├── rpc-accept     serve_forever(): accepts and spawns
├── rpc-N          one per request, unbounded, daemon
├── stabilize      every 1s                                 <- NEW
└── fix_fingers    every 1s                                 <- NEW
```

| State | Written by | Read by |
| --- | --- | --- |
| `successor` | `stabilize`, and `MainThread` once at join | `rpc-N` (`find_successor`, `get_successor`, `get_state`), `stabilize`, `fix_fingers` |
| `predecessor` | **many `rpc-N` threads** (`notify`) | `rpc-N` (`get_predecessor`, `get_state`) |
| `finger[i]` | `fix_fingers` | `rpc-N` (`closest_preceding_finger`, `get_state`) |
| `successor_list` | nothing yet (Stage 6) | `rpc-N` (`get_state`) |

Reading that table tells you where to hunt. `successor` and `finger` each have
a *single* writer; `predecessor` has **many** writers, because every joining
node notifies the same bootstrap node at once. That is exactly where the race
turned up (BUG-3) — so the table is not documentation written afterwards, it
is the thing that predicted the bug.

### The GIL, plainly

**What it is.** CPython has one global lock, the Global Interpreter Lock. A
thread must hold it to execute Python bytecode, so **only one thread runs
Python code at a time**, no matter how many cores the machine has.

**Why it does not make `read -> check -> write` safe.** The GIL is released
and re-acquired between bytecodes — every few instructions, and immediately
whenever a thread blocks on I/O. So the interpreter can switch threads
*between* any two of your statements. The GIL guarantees that each individual
bytecode completes; it guarantees nothing about a sequence of them staying
together.

```python
pred = self.predecessor      # one bytecode-ish: safe on its own
if ... in_open(...)          # the interpreter can switch threads here
    self.predecessor = ref   # ...and here
```

Concretely: `next(itertools.count())` **is** atomic, because it is one C-level
call that never releases the GIL mid-way. Hand-writing the same thing as
`self._count += 1` is **not** atomic — that line is seven bytecodes
(`LOAD_ATTR`, `INPLACE_ADD`, `STORE_ATTR`, ...), so two threads can both load
5 and both store 6, losing an increment. Identical intent, opposite safety,
and **you cannot tell which you have by reading the source.** That is why the
answer is "hold a lock", not "reason carefully about atomicity".

> The GIL makes individual bytecodes atomic. It does not make your *sequences*
> atomic. It prevents memory corruption, not logic corruption.

**Why threads are still the right choice here.** A thread blocked on a socket
is not holding the GIL — it releases it before the syscall and the OS takes
the thread off the CPU entirely. Our threads spend nearly all of their life
waiting on network I/O, not computing, so the GIL is almost never contended.
The GIL only hurts **CPU-bound** multithreading, where you would need
`multiprocessing` or a native extension instead. For a network-bound service
like this, threads work fine — the GIL costs us nothing and the one thing it
*cannot* do for us is make our read-check-write sequences safe.

### A benign thing worth not mis-diagnosing

```
[node 24][rpc-7] predecessor - -> 24
```

Node 24 set its predecessor to itself. Not a bug: while it was alone, its
successor was itself, so `stabilize` sent `notify` to *itself* over a real
XML-RPC call to its own port — and for a one-node ring, predecessor == self is
correct. Worth recognising so it does not get written up as a defect.

(That same self-call turns out to be the thing that deadlocks the node in
Stage 4. Worth noticing twice.)

## Stage 4 — Naive locking, and two deadlocks  `[v2-naive-lock]`

**Built:** one lock per node, applied the obvious way — every method that
touches state wraps its body in `with self.lock:` — plus `--dump-after`,
which calls `faulthandler.dump_traceback_later(..., repeat=True)`.

**Result:** two separate deadlocks, BUG-4 and BUG-5. With this code a ring
can never form at all.

### Reading a `faulthandler` dump

```
--dump-after 5     # print a traceback for every thread, every 5 seconds
```

`faulthandler` is in the standard library. The usual trick —
`faulthandler.register(signal.SIGUSR1)` — does not work on Windows, so
`dump_traceback_later(timeout, repeat=True)` is the portable way to get a
thread dump out of a wedged process.

How to read one:

- **Each `Thread 0x...` block is one thread**, innermost frame first. Our own
  frames are the `node.py` lines; everything below is the library.
- **The top frame tells you what it is waiting for.** `with self.lock:` means
  waiting on the mutex. `socket.py ... readinto` means waiting on the
  network. `selectors.py ... _select` means an idle accept loop, which is
  healthy.
- **Exactly one thread should be holding the lock.** Find the thread whose
  top frame is *not* a lock acquire — that is the holder, and whatever it is
  blocked on is the root cause.
- **Compare consecutive dumps.** Identical dumps minutes apart prove a
  deadlock; shifting line numbers mean it is merely slow. This is the single
  most useful property of `repeat=True`.

### BUG-4: `Lock` vs `RLock`

`fix_fingers_once` took the lock and then called `find_successor`, which takes
the same lock on the same thread. `threading.Lock` tracks no owner, so the
second `acquire()` blocks — a thread waiting for a lock it already holds. The
dump showed it in two frames:

```
node.py:241 in find_successor     <- with self.lock:
node.py:337 in fix_fingers_once   <- self.find_successor(start)
```

`threading.RLock` records the owning thread and a recursion count, so the same
thread may re-enter. Switching fixed it.

### BUG-5: why `RLock` fixes nothing that matters

The first node in a ring is **its own successor**. So its first `stabilize`
pass holds its own lock and sends `get_predecessor` to its own port. That
request arrives on an `rpc-N` thread — **a different thread** — which needs
the same lock.

> `RLock` permits re-entry by the **owning thread**. An RPC to yourself is not
> the owning thread. So `RLock` is irrelevant here.

The dump shows the whole cycle in one screen:

```
Thread A:  node.py:214 in get_state         <- blocked on the lock (our client)
Thread B:  node.py:196 in get_predecessor   <- blocked on the lock
Thread C:  node.py:196 in get_predecessor   <- blocked on the lock
Thread D:  node.py:338 in fix_fingers_once  <- blocked on the lock
Thread E:  socket.py:704 in readinto
           node.py:88  in call
           node.py:317 in stabilize_once    <- HOLDS the lock
```

One holder, blocked on a socket. Four waiters. And this is **deterministic** —
not a race — so it reproduces every time, with any `--race-window`.

### The rule this produces

> **Never hold a lock across a remote call.**

Not "be careful with locks", not "use the right lock type". The lock is local
and the wait is remote, so the thing you are waiting for is outside the
authority of the thing you are holding. From inside either process nothing
looks wrong — each just has a thread waiting on the network.

Note which uses of the lock in Stage 4 are *correct*: `notify`, `get_state`,
`get_successor`, `get_predecessor`. They hold the lock over local work only,
and they are what actually fixed Stage 3's BUG-3. The problem is never the
lock — it is its **scope**.

And one deliberate exception: `ping` takes **no** lock. It only reads the
immutable `id`, and a liveness check that can queue behind other work is
useless as a liveness check. In Stage 6 that becomes load-bearing: `ping` has
to answer even when a node is busy, or we would declare healthy nodes dead.

Stage 4 gave that choice an unplanned proof. When a node deadlocked and
another tried to join it, the joiner's log read:

```
[node 23][MainThread] listening on 127.0.0.1:5004
[node 23][MainThread] joining via node 24 at 127.0.0.1:5001     <- then nothing
```

`join` does `ping` first and `find_successor` second. The `joining via node
24` line *exists*, so `ping` answered — from a process whose every other
method was blocked. Then `find_successor` hung forever on the lock. **The one
lock-free method was the only one still working.**

### Why the ring could form at all: an accidental grace period

Those two facts looked contradictory at first — node 24 deadlocks ~1.5s after
start, yet node 23 joined fine. The timestamps resolve it:

```
56.354  node 24's loops created; _loop does wait(1.0) BEFORE its first pass,
        so the first stabilize is not due until 57.35
57.19   node 23's join: ping + find_successor -- lock still free, both OK
57.20   node 23's join: notify -> rpc-3 takes the lock, sleeps 0.5s
57.35   node 24's stabilize wakes, blocks behind rpc-3
57.705  rpc-3 releases; stabilize takes the lock, sleeps 0.5s
58.2    stabilize calls its OWN port -> deadlock
```

The join squeezed into the ~1 second before the first `stabilize` tick. Verified
by starting node 24, waiting 4 seconds, then starting node 23: the join hangs
permanently, with `MainThread` stuck at `node.py:288 in join`.

> Two lessons worth stating separately. **One:** when a system "works", check
> whether it works by design or by timing. This one worked because of where
> `wait()` sits in a loop — nobody designed that. **Two:** a bug whose
> appearance depends on arrival order will look intermittent in production and
> be dismissed as a fluke.

### A tooling mistake worth remembering (BUG-6)

The late-join experiment produced **no thread dump**, because
`faulthandler.dump_traceback_later(...)` was registered *after* `node.join()`
in `main`. The join hung, so control never reached the registration. The
diagnostic could not diagnose the one failure it was added for.

Fixed by arming it immediately after `logging.basicConfig`, before anything
can block.

> Arm your diagnostics before any code that can block. A debug hook placed
> after the risky operation only works when nothing goes wrong.

## Stage 5 — Correct locking  `[v3-correct-locking]`

**Built:** the copy / release / call / re-acquire / re-check / write pattern,
applied to `stabilize_once`, `fix_fingers_once` and `find_successor`; `notify`
left as one locked read-check-write; `RLock` reverted to `Lock`.

**Result:** both Stage 3's race and all of Stage 4's deadlocks gone, verified
by re-running the original scenarios.

### The pattern

```python
def stabilize_once(self):
    with self.lock:                                  # 1. copy
        succ = self.successor

    x = as_ref(call(succ, "get_predecessor"))        # 2. call, nothing held

    with self.lock:                                  # 3. re-acquire
        if self.successor != succ:                   #    re-check
            self.log("stabilize: successor moved %s -> %s mid-call, "
                     "discarding answer", succ.id, self.successor.id)
            return
        if x is not None and in_open(x.id, self.id, succ.id):
            self.set_successor(x)                    # 4. write
            succ = x

    call(succ, "notify", list(self.ref))             # remote, so outside
```

### Why the re-check is not optional

Without it the method is still a check-then-act bug, just a slower one. `x` is
our successor's answer *as of when we asked*. If our own successor changed
while we were on the network — a new node joined between us, say — then `x`
describes a ring that no longer exists, and `in_open(x.id, self.id, succ.id)`
is being evaluated against a `succ` we no longer point at. Writing that would
move our successor based on a stale premise.

So: **releasing the lock creates the staleness; the re-check is what makes
releasing it safe.** They are one technique, not two.

### Which state needs a re-check, and which does not

| Operation | Pattern used | Why |
| --- | --- | --- |
| `stabilize_once` | copy, call, re-acquire, **re-check**, write | writes `successor`, which is correctness-critical |
| `fix_fingers_once` | copy, call, re-acquire, write — **no re-check** | a finger overwritten by a concurrent pass costs hops, never correctness |
| `find_successor` | copy, release, call — **no re-check** | read-only; there is nothing to write, and a slightly old answer is ordinary staleness |
| `notify` | one locked read-check-write, **no release** | contains no remote call, so the whole sequence can be atomic |

Being able to say *why each one differs* is the point. "Lock everything the
same way" is what produced Stage 4.

### Back to a plain `Lock`

With the scope corrected, no locked method calls another locked method, so
reentrancy is unnecessary. Reverting from `RLock` to `Lock` is not cosmetic: a
plain `Lock` **deadlocks loudly** if someone later reintroduces nesting, where
an `RLock` would quietly allow it and leave a much subtler bug. Needing an
`RLock` was a symptom of bad lock scope, not a requirement.

### Verification: same scenarios, same tools

**The Stage 4 deadlock scenario** — start node 24, wait 4 seconds (so its
first `stabilize` pass has run), then join:

```
23:50:06.928 [node 23][MainThread] joining via node 24 at 127.0.0.1:5001
23:50:06.941 [node 23][MainThread] successor 23 -> 24
23:50:07.463 [node 24][rpc-9]      predecessor 24 -> 23
23:50:08.012 [node 24][stabilize]  successor 24 -> 23
RING: OK    walk: 23 -> 24 -> 23    visited 2 of 2
```

Previously this hung forever at `node.py:288 in join`. And the thread dump is
now all idle threads:

```
node.py:379 in _loop        <- stop_event.wait(), idle    (stabilize)
node.py:379 in _loop        <- idle                       (fix_fingers)
selectors.py:315 in _select <- idle                       (rpc-accept)
node.py:485 in main         <- time.sleep, idle           (MainThread)
```

Nothing in `readinto`, nothing parked on a lock. Compare BUG-5's dump: one
thread holding the lock inside `recv()`, four queued behind it.

**The Stage 3 race scenario** — five nodes, `--race-window 0.3`, checked by
the same script against the `v1-no-locks` tag and against the fix:

```
BEFORE  14 transitions | 1 forbidden | 5 extra writes from a stale None  -> RACE PRESENT
AFTER   3 trials, 0 forbidden | 0 extra writes from a stale None         -> CLEAN
```

The "before" run used `git worktree add <tmp> v1-no-locks`, so the old code
ran from a throwaway checkout and the working tree was never touched. Same
scenario, same race window, same checker — only the locking differs.

### Note on the race window

`--race-window 0.3` still sleeps, and it is now *inside* the lock in
`stabilize`'s write step. That is deliberate: it is **local** work, so holding
the lock across it is merely slow, never deadlock-prone. Under the same timing
pressure that previously produced four interleaved threads, they now **queue**,
each seeing the previous one's write. Identical pressure, opposite outcome —
which is a much better demonstration than "I added a lock, trust me".

### The sentence this stage is for

> The lock protects four fields: `successor`, `predecessor`, `finger` and
> `successor_list`. It is only ever held over local work. Anything that needs
> the network copies what it needs, releases the lock, makes the call, then
> re-acquires and re-checks that what it decided on is still true before
> writing. That is the whole discipline, and it is what removed both the race
> and the deadlock.
