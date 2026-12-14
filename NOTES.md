# INTERVIEW_NOTES.md

Speaking notes. `demo.md` has the commands; this has the words.

---

## 1. The one-minute explanation

I built a Chord distributed hash table (DHT) in Python as a distributed systems project. With simple hashing (key mod N), adding or removing a node forces almost every key to be remapped. Chord uses consistent hashing instead, so a node change only moves the keys next to it on the ring, and any key can be found in O(log N) hops. My implementation uses a 6-bit identifier space, which gives 64 possible IDs on the ring.
Each node hashes its own address to get its position on the ring, so there’s no coordinator or central authority anywhere.

Every node runs a threaded XML-RPC server that handles each incoming request on its own thread. Two background threads also run once a second to keep the ring correct. stabilize checks and repairs the successor pointer, and fix_fingers refreshes the finger table one entry at a time. Each node knows its successor, its predecessor, and six “finger” shortcuts at power-of-two distances around the ring. Those fingers are what make lookups O(log N).

I built this to explore concurrency. Joining a ring isn’t atomic: a new node learns its own successor right away, but everyone else’s pointers are only updated later by that background loop. The ring is therefore eventually correct, so a node’s state is constantly being rewritten in the background while requests are still arriving. That’s exactly where I hit a real data race and a real deadlock. Showing how I found and fixed them is what this demo is about.
---

## 2. The thread model, and what the lock protects

Per node, one OS process:

| Thread | Count | Job |
| --- | --- | --- |
| `MainThread` | 1 | parse args, start the server, join the ring, then idle |
| `rpc-accept` | 1 | `serve_forever()` — accept connections, spawn a thread each |
| `rpc-N` | unbounded | handle one request, then exit. Daemon |
| `stabilize` | 1 | every 1s: verify the successor, notify it |
| `fix_fingers` | 1 | every 1s: refresh one finger entry |

A node holds **seven** attributes, and the split is the answer to "what does
your lock protect?":

- `address`, `id`, `ref` — set once in `__init__`, never written again. **No
  lock, ever.** Any thread may read them freely.
- `successor`, `predecessor`, `finger`, `successor_list` — rewritten
  constantly. **These four are what the lock protects.**

And the question to ask of each is not "how often does it change?" but **"how
many threads can write it at the same time?"**

- `successor` — one writer, the `stabilize` thread. No write-write race.
- `predecessor` — **many** writers: every inbound `notify` runs on its own
  `rpc-N` thread, and during a join burst several arrive at once. That's where
  the race was.

Note `successor`'s safety is an accident of startup order — `join` writes it
before the `stabilize` thread exists. Swap two lines in `main` and it has two
writers with no warning. That's reason enough to lock it anyway.

One deliberate exception: **`ping` takes no lock.** It only reads the immutable
`id`, and a liveness check that can queue behind other work is useless as a
liveness check. Stage 4 proved this by accident — when a node was deadlocked,
`ping` was the only method still answering.

---

## 3. Why we never hold the lock across a remote call

Two facts collide:

1. **A lock is local.** It controls this process's threads and nothing else.
   No mutex spans two processes.
2. **Inbound requests always arrive on a new thread.** Outbound calls get no
   thread of their own — `call()` blocks whichever thread invoked it, and keeps
   holding whatever that thread holds.

So an RPC to yourself is **guaranteed** to involve two threads. Hold a lock
across it and you have a cycle: the holder waits for a reply that can only come
from a thread blocked on the lock the holder is holding.

And from inside either process nothing looks wrong — each just has a thread
waiting on the network. There's no deadlock detector that can see it.

**The rule:** a lock may be held across work you control and that is bounded.
Never across an operation whose completion depends on another process.

**The pattern that replaces it:**

```python
with self.lock:                              # 1. copy what you need
    succ = self.successor

x = as_ref(call(succ, "get_predecessor"))    # 2. call, holding nothing

with self.lock:                              # 3. re-acquire
    if self.successor != succ:               #    re-check
        return                               #    stale premise, discard
    ...                                      # 4. only now write
```

**Why step 3 isn't optional:** releasing the lock is what *creates* the
staleness. `x` describes the ring as it was when we asked. If our successor
changed meanwhile, acting on `x` is a check-then-act bug — so the re-check is
what makes releasing safe. One technique, not two.

**Not all state needs the same treatment**, and knowing why is the point:

| Operation | Treatment | Why |
| --- | --- | --- |
| `notify` | one locked read-check-write, never released | no remote call inside, so it can be atomic |
| `stabilize` | copy → call → re-check → write | writes `successor`, correctness-critical |
| `fix_fingers` | copy → call → write, **no** re-check | a clobbered finger costs hops, never correctness |
| `find_successor` | copy → release → call | read-only, nothing to write |

---

## 4. The GIL, simply

**What it is:** CPython has one global lock. A thread must hold it to execute
Python bytecode, so only one thread runs Python at a time regardless of how
many cores you have.

**Why it doesn't make my code safe:** the GIL is released and re-acquired
*between* bytecodes, and immediately whenever a thread blocks on I/O. So the
interpreter can switch threads between any two of my statements.

> The GIL makes individual bytecodes atomic. It does not make my *sequences*
> atomic. It prevents memory corruption, not logic corruption.

The sharpest illustration, from my own code:

| Code | Atomic? | Why |
| --- | --- | --- |
| `next(itertools.count())` | **yes** | one C call that never releases the GIL mid-way |
| `self._count += 1` | **no** | seven bytecodes; two threads can both load 5 and both store 6 |

Same intent, opposite safety, and **you can't tell which you have by reading
the source.** That's the real argument for holding a lock rather than reasoning
about atomicity. I do rely on `next()`'s atomicity for thread *names* — and
I'd say out loud that that's a CPython implementation detail, not a language
guarantee, and I wouldn't rely on it for anything that mattered.

**Why threads are still right here:** a thread blocked on a socket releases the
GIL before the syscall and the OS takes it off the CPU entirely. My threads
spend nearly all their life waiting on the network, not computing, so the GIL
is almost never contended. The GIL only punishes **CPU-bound** threading, where
you'd reach for `multiprocessing` or a native extension instead.

---

## 5. The bugs, as spoken stories

### BUG-3 — the race (headline #1)

> **Symptom:** node 24's log contained predecessor changes that its own
> validation forbids.
>
> **How I found it:** it showed up unprompted on my first five-node run — two
> request threads 5ms apart both reporting the same stale old value. To study
> it reliably I added a `--race-window` flag that sleeps between a check and
> the write that depends on it, which turned "sometimes" into "every time":
> four threads in the same millisecond, all reading `None`.
>
> **Cause:** `notify` was a read-check-write on shared state with no lock. Every
> joining node notifies the same bootstrap node, so several request threads sat
> inside those three lines at once. They all read the same value, all passed
> the guard, all wrote. The guard wasn't wrong — it was evaluated against state
> that changed before the write landed. A check-then-act race.
>
> **Fix:** hold one lock across the whole read-check-write. No remote call
> inside, so that's a safe use of the lock.
>
> **Verified:** same five-node scenario, same race window, same checker, run
> against the old tag in a throwaway `git worktree` and against the fix. Before:
> one forbidden transition plus five writes from a stale value. After: clean,
> three trials.
>
> **Lesson:** a correct validity check gives no protection if the state it
> checked can change before the write. Read-decide-write has to be one atomic
> unit, not three adjacent statements.

A detail worth volunteering: my *logging* was also slightly wrong — the setter
re-read the field to build the log message, so the "old" value printed was a
third read, later than the one the decision used. That flaw is what made the
race visible, because the log showed a transition the code rules out. Fixing
the locking fixed the log for free, which is usually the sign you've found the
real cause.

### BUG-5 — the deadlock (headline #2)

> **Symptom:** with one lock per node, both nodes froze about a second after
> starting. A client request hung with no output, forever.
>
> **How I found it:** `faulthandler.dump_traceback_later(timeout, repeat=True)`
> — the signal-based dump doesn't work on Windows. Seven identical dumps over
> 25 seconds, and the repetition is what proves a deadlock rather than
> slowness. One thread held the lock and was blocked in `recv()`; four were
> queued behind it on `with self.lock:`.
>
> **Cause:** I'd wrapped the whole of `stabilize` in the lock, including two
> remote calls. The lock is local, the wait is remote. And the first node in a
> ring is its own successor, so its first pass held its own lock and sent a
> request to its own port — which arrived on a *different* thread that needed
> the same lock. Deterministic, not a race: a ring could never even form. A
> later join hung too, permanently.
>
> **Fix:** never hold the lock across a remote call. Copy, release, call,
> re-acquire, re-check, write. Three lock blocks contained a remote call;
> fixing those three removed all five possible deadlock cycles at once.
>
> **Verified:** the late join that used to hang now completes and the ring
> converges, and the thread dump shows every thread idle.
>
> **Lesson:** the problem is never the lock, it's its scope.

### BUG-4 — `Lock` vs `RLock`

> Before that, a simpler one. `fix_fingers` took the lock and then called
> `find_successor`, which takes the same lock on the same thread.
> `threading.Lock` tracks no owner, so the second acquire blocks — a thread
> waiting for a lock it already holds. The dump showed both frames in one
> stack.
>
> I switched to `RLock`, which records the owning thread and a recursion count,
> and that fixed it. But `RLock` did nothing for the real deadlock, because
> there the waiting thread is a *different* thread — an RPC to yourself is not
> the owning thread.
>
> And once I fixed the lock *scope* in the next stage, nothing nested any more,
> so I reverted to a plain `Lock`. Needing `RLock` had been a symptom of bad
> lock scope. A plain `Lock` also fails loudly if someone reintroduces nesting,
> where an `RLock` would quietly hide it.

### BUG-6 — my diagnostic was armed too late

> My thread dump produced nothing for the one failure I most needed it for. I'd
> registered `faulthandler` *after* `node.join()` in `main`, and the join was
> what hung — so control never reached the registration.
>
> **Lesson:** arm your diagnostics before any code that can block. A debug hook
> placed after the risky operation only works when nothing goes wrong.

### BUG-1 — XML-RPC can't marshal a namedtuple

> Every joining node died with `cannot marshal NodeRef objects`. I'd assumed a
> namedtuple would serialise as an array because it *is* a tuple.
> `xmlrpc.client.Marshaller` dispatches on the exact type in a lookup table, so
> a tuple subclass never matches. The error surfaced on the client as a `Fault`,
> because it actually happened on the server while encoding the reply.
>
> **Fix:** one serialisation boundary — `pack` on the way out, `as_ref` on the
> way in, applied by wrapping each method at registration. Everything inside
> the class still deals in real `NodeRef`s.
>
> **Lesson:** "it's a subclass of a supported type" isn't the same as "the
> library supports it". And keeping serialisation at one boundary meant the fix
> was two functions in one place, not edits at a dozen call sites.

### BUG-2 — ID collision at M = 6

> I used a 6-bit ID space to keep logs readable, which is only 64 slots. Ports
> 5002 and 5003 both hash to 55. Not a coding error — the birthday bound. Two
> nodes sharing an ID breaks Chord's core assumption.
>
> I detect it at join time: if `find_successor(my_id)` returns my own ID, the
> ID is taken. And I avoid those ports in demos.
>
> **Lesson:** shrinking an ID space for readability is a real trade-off, not a
> free simplification. Real Chord uses the full 160-bit SHA-1, where collisions
> are negligible.

---

## 6. Limitations and next steps

**Be upfront about these.** Volunteering them reads better than being caught.

**Not built — failure handling.** A dead node gives
`ConnectionRefusedError` forever and the survivors keep pointing at the corpse,
so the ring never heals. `test_cluster.py` asserts the behaviour I want and
reports it as a known gap rather than passing vacuously. The fix is four
things:

- a socket timeout on every RPC (xmlrpc has no timeout option, so it needs a
  custom `Transport` that sets `conn.timeout`)
- one `DeadNode` exception so every call site handles failure identically
- the successor list as a fallback when the successor dies
- a `check_predecessor` thread to clear a dead predecessor — necessary because
  `notify`'s guard only ever moves the predecessor *closer*, and after a death
  the correct replacement is always further away, so it would be rejected
  forever. A monotonic guard needs an explicit invalidation path.

**Also not built, by choice:**

- **No key storage or transfer.** It's a routing layer. Keys would need
  handover on join and leave, which is where the wrong-predecessor bug stops
  being cosmetic and starts losing data.
- **No replication.** One node owning a key means its death loses the key.
  Real systems replicate to the next R successors.
- **Unbounded thread creation.** `ThreadingMixIn` spawns a thread per request
  with no limit, so enough slow requests exhaust memory. A bounded pool, or
  async I/O.
- **One lock per node.** Fine at this scale, and it's the right default: one
  lock means no lock-ordering rules and so no classic ABBA deadlock. A
  read-write lock would help if reads dominated and the critical sections were
  long — mine are a few microseconds, so it would be pure complexity. I'd only
  split the lock if profiling showed contention.
- **No authentication.** Anyone reachable can claim to be your predecessor.
  Poisoning a routing table this way is a known hard problem — an eclipse
  attack.
- **Recursive lookup, not iterative.** A node forwards and waits, so a 4-hop
  lookup blocks four threads across four processes and one hung node stalls the
  whole chain. Iterative lookup — reply "ask node C" and let the client hop —
  means no node ever blocks on another during a lookup. I chose recursive for a
  simpler client, and that choice is exactly what made the deadlock possible.
- **Python.** Fine here because the work is network-bound. For CPU-bound work
  the GIL would force `multiprocessing`; in Rust or Go you'd get real
  parallelism, and both have race detectors — Go's `-race`, ThreadSanitizer —
  which Python has no equivalent of. In Python you widen interleaving windows
  deliberately and read your own logs, which is what I did.

---

## 7. Eight likely questions, with short answers

**1. What does your lock protect, exactly?**
> Four fields: `successor`, `predecessor`, `finger`, `successor_list`. Three
> others — `address`, `id`, `ref` — are set in the constructor and never
> written, so they need no lock at all. The lock is only ever held over local
> work.

**2. Why not hold the lock across the remote call? It'd be simpler.**
> I did, and it deadlocked deterministically. The lock is local and the wait is
> remote, so I'd be holding something while waiting for a process the lock has
> no authority over. Specifically, the first node in a ring is its own
> successor, so it sent a request to its own port while holding its own lock;
> the handler ran on a different thread and blocked. I have the thread dump.

**3. Would an `RLock` have fixed that?**
> No. `RLock` permits re-entry by the *owning* thread, and the thread that
> needed the lock was a different one — inbound requests always arrive on a new
> thread. `RLock` did fix a separate bug where one thread re-entered its own
> lock, but once I fixed the lock scope nothing nested any more and I went back
> to a plain `Lock`, which fails loudly if that changes.

**4. Doesn't the GIL mean you don't need locks?**
> No. The GIL makes one bytecode atomic; it's released between bytecodes and
> whenever a thread blocks on I/O. My bug was a three-line read-check-write,
> and the interpreter can switch threads between any two of those lines. The
> GIL prevents memory corruption, not logic corruption.

**5. Why threads at all, given the GIL?**
> Because the work is network-bound. A thread blocked on a socket releases the
> GIL and the OS takes it off the CPU, so the GIL is almost never contended.
> It only hurts CPU-bound multithreading.

**6. How did you find the race?**
> From the logs. Every pointer change logs the node id, the thread name, and
> the old and new values. I found changes that my own validation forbids —
> `in_open(24, 23, 24)` is false, yet the log shows `23 -> 24`. To reproduce it
> on demand I added a flag that sleeps between the check and the write, which
> widened the window from microseconds to 300ms. I'd seen it naturally first;
> the flag only made it reliable.

**7. How do you know it's fixed and not just rarer?**
> Two ways. The deadlock is argued structurally: three lock blocks contained a
> remote call, and I removed the remote calls from all three, so the cycle
> can't form. The race I verified empirically: identical five-node scenario and
> identical race window, run against the old tag in a throwaway `git worktree`
> and against the fix, checked by the same script. One forbidden transition and
> five stale writes before, zero across three trials after. I'd also say the
> honest thing — "no forbidden transitions in three trials" is evidence, not
> proof, and in Go or Rust I'd reach for a race detector.

**8. What would you do differently?**
> Three things. I'd lock from the start rather than adding it after a race —
> I'd just have gotten the scope right, which is the part people get wrong.
> I'd use iterative lookup instead of recursive, so no node ever blocks on
> another during a lookup. And I'd build the failure handling before the
> happy-path tests, because "a node is gone" is a normal state in a
> distributed system, not an exception.

---

## 8. If you get stuck

- **Asked something you don't know:** "I don't know — my guess would be X, and
  I'd check it by Y." Interviewers trust that far more than a confident guess.
- **Asked about something unbuilt:** point at the limitations section. You
  already know what's missing and why; that's the strong position.
- **Losing the thread mid-answer:** fall back to the frame — *"my critical
  section was first too small, then too big."* Everything reconnects to it.
