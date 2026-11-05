# demo.md — the exact commands, in order

Target: **15 minutes**, of which the last 3 are their questions. Everything
below is one command or one file. Nothing has to be generated live.

Before you start: `cd C:\Users\USER\chord_dht`, and have these open in tabs —
`node.py`, `BUG_JOURNAL.md`.

---

## Scene 1 — What it is (1.5 min, no commands)

> "A Chord distributed hash table. Five Python processes on localhost, each one
> a node in a ring, talking over XML-RPC. Every node runs a threaded RPC server
> — a thread per incoming request — plus two background threads that repair the
> ring once a second. I built it to produce real concurrency bugs and then fix
> them, and I kept a bug journal with only things I actually reproduced."

Then the one fact that makes the rest make sense:

> "Joining a ring isn't atomic. A new node learns its own successor
> immediately, but everyone else's pointers get corrected later, incrementally,
> by a background loop. So the ring is only *eventually* correct — which means
> a node's state is being rewritten in the background while requests arrive.
> That's where all the bugs live."

---

## Scene 2 — It works (2.5 min)

```powershell
python test_cluster.py
```

Expect:

```
ports -> ids: 5001->24, 5004->23, 5005->6, 5006->5, 5007->14

-- phase 2: wait for the ring to converge --
  PASS  five-node ring converges

-- phase 3: 5 threads looking up all 64 keys --
  PASS  320 concurrent lookups agree with the sorted ring

-- phase 4: kill node 14 (port 5007) and re-check --
  XFAIL ring does not heal -- failure handling is Stage 6, ...
```

Say:

> "It starts five processes, waits for the ring to converge, then has five
> threads look up all 64 keys at once and compares every answer against a dumb
> linear scan. The last phase kills a node — I'll come back to that."

Then show how it converged, with no coordinator:

```powershell
type logs\5001.log
```

Point at these four lines:

```
[node 24][stabilize] successor 24 -> 23
[node 24][stabilize] successor 23 -> 14
[node 24][stabilize] successor 14 -> 6
[node 24][stabilize] successor 6  -> 5
```

> "Nobody told node 24 who was in the ring. It asks its successor one question
> a second — 'who's your predecessor?' — and walks its pointer inward until
> it's right. That log line format, node id and thread name, is how I found
> every bug in this project."

---

## Scene 3 — The race (2.5 min)

Open `node.py` at `notify`:

```python
with self.lock:
    pred = self.predecessor                                 # READ
    if pred is None or in_open(ref.id, pred.id, self.id):   # CHECK
        self.set_predecessor(ref)                           # WRITE
```

> "Before the lock, this was three unprotected lines. A thread per request, and
> at startup every joining node notifies the same bootstrap node, so four
> threads were inside those three lines at once. They all read the same value,
> all passed the check, all wrote. Last writer won."

Open `BUG_JOURNAL.md` at **BUG-3** and read the proof:

```
predecessor 23 -> 24     in_open(24, 23, 24) is False
predecessor 23 -> 6      in_open(6, 23, 24)  is False
predecessor 6  -> 5      in_open(5, 6, 24)   is False
```

> "Those are log lines showing state changes my own guard forbids. The check
> wasn't wrong — it was evaluated against a value that changed before the write
> landed. That's a check-then-act race. And the GIL doesn't help: it makes one
> bytecode atomic, not a sequence of three lines."

---

## Scene 4 — The deadlock (4 min, the centrepiece)

Open `BUG_JOURNAL.md` at **BUG-5**. Read the dump out loud:

```
node.py:214 in get_state          <- blocked on the lock   (a client)
node.py:196 in get_predecessor    <- blocked on the lock
node.py:196 in get_predecessor    <- blocked on the lock
node.py:338 in fix_fingers_once   <- blocked on the lock
socket.py:704 in readinto
node.py:317 in stabilize_once     <- HOLDS the lock
```

> "`faulthandler.dump_traceback_later` with repeat=True — signal-based dumps
> don't work on Windows. Seven identical dumps over 25 seconds, which is how
> you tell a deadlock from something slow.
>
> One thread holds the lock and is blocked in recv(). Four are queued behind
> it. The cause: I'd wrapped the whole of `stabilize` in the lock, including
> two remote calls. The lock is local, the wait is remote.
>
> And it's worse than the textbook two-node case. The first node in a ring is
> its own successor, so its first pass held its own lock and sent a request to
> its own port. That arrived on a *different* thread, which needed the same
> lock. Deterministic — a ring could never even form.
>
> I tried `RLock` first, which was the wrong instinct: RLock permits re-entry
> by the **owning** thread, and an RPC to yourself is a different thread."

Then the fix:

```powershell
git diff v2-naive-lock v3-correct-locking -- node.py
```

> "The fix isn't a better lock, it's a smaller one. Copy what I need under the
> lock, release it, make the call holding nothing, then re-acquire and
> re-check that what I decided on is still true before writing. Releasing the
> lock is what creates the staleness, so the re-check is what makes releasing
> it safe."

**The sentence to land:**

> "My critical section was first too small, then too big. Too small gave me a
> race; too big gave me a deadlock. The fix was getting its boundaries right."

---

## Scene 5 — What I'd do next (1.5 min)

Back to the `XFAIL` from Scene 2:

> "That last phase is honest about what isn't built. Right now a dead node
> gives `ConnectionRefusedError` forever and the survivors keep pointing at the
> corpse, so the ring never heals. The test asserts the behaviour I want and
> reports it as a known gap rather than passing vacuously.
>
> The fix is four things: a socket timeout on every RPC, one `DeadNode`
> exception so all call sites handle failure the same way, the successor list
> as a fallback when a successor dies, and a thread that clears a dead
> predecessor — which is needed because `notify`'s guard only ever moves the
> predecessor *closer*, and after a death the correct replacement is always
> further away, so it'd be rejected forever."

---

## Scene 6 — Their questions (3 min)

Leave the time. Answers are in `INTERVIEW_NOTES.md`.

---

## If something breaks

- **`test_cluster.py` fails to converge** — a stale process is holding a port.
  `Get-Process python | Stop-Process -Force`, then rerun.
- **Ports in use** — the demo uses 5001, 5004, 5005, 5006, 5007. Note 5002 and
  5003 both hash to ID 55, which is BUG-2 and a fine thing to mention.
- **Anything live goes wrong** — the logs in `logs\` and the dumps quoted in
  `BUG_JOURNAL.md` are the real evidence. Say "here's the run I captured" and
  keep moving. Never debug live.

## Optional: run the deadlock live

Higher risk, more dramatic. Only if the tree is clean and you've rehearsed it.

```powershell
git status                      # must be clean
git checkout v2-naive-lock
python node.py --port 5001 --race-window 0.5
```

In a second terminal:

```powershell
python client.py state 127.0.0.1:5001     # hangs with no output, forever
```

Ctrl+C both, then **don't forget**:

```powershell
git checkout main
```

## Do not demo

The ring arithmetic, `hash_id`, the finger table, `client.py` internals,
`test_ring.py`. Say "there's also the ring maths and a unit test for the
interval helpers, happy to go there" — they rarely are.
