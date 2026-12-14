# chord_dht

A [Chord](https://en.wikipedia.org/wiki/Chord_(peer-to-peer)) distributed hash
table in Python — each node is a separate process, nodes talk over XML-RPC, and
the ring repairs itself with no coordinator.

It was built to study **concurrency**, not storage: locks, check-then-act races,
deadlocks over the loopback, and how you find them. Every bug in
[BUG_JOURNAL.md](BUG_JOURNAL.md) was actually observed in a running ring, not
imagined.

- ID space: `m = 6`, so IDs are `0..63`
- One OS process per node, on localhost, each with its own port
- Standard library only — no dependencies

## Quick start

Python 3.9+. One terminal per node.

```powershell
# first node — creates a new ring
python node.py --port 5001

# more nodes — each joins through any node already in the ring
python node.py --port 5004 --join 127.0.0.1:5001
python node.py --port 5005 --join 127.0.0.1:5001
```

Inspect the ring from another terminal:

```powershell
python client.py state  127.0.0.1:5001          # one node's pointers + fingers
python client.py lookup 127.0.0.1:5001 42       # who owns key 42?
python client.py ring   127.0.0.1:5001 127.0.0.1:5004 127.0.0.1:5005
```

A node's ID is `SHA-1(address) mod 64`. With only 64 slots some ports collide —
5002 and 5003 both hash to 55 ([BUG-2](BUG_JOURNAL.md)) — so the demos use ports
5001, 5004, 5005, 5006, 5007 (IDs 24, 23, 6, 5, 14). To choose an ID yourself:
`python node.py --port 5001 --id 10`.

Kill a node's window to watch the ring react.

## How it works

### 1. The ring, and who owns a key

Nodes and keys share one circular ID space. A key belongs to the **first node
clockwise at or after it**, so adding or removing a node only moves the keys next
to it — not almost all of them, which is what `key mod N` would do.

```
                      0
               ┌──────┴──────┐
           ╭───┘             └───╮
       56 ●                       ● 8          ● = node
          │                       │
       48 │        clockwise      │ 16         key 30 -> node 40
          │            ↻          │            key 54 -> node 56
       40 ●                       ● 24         key 57 -> node 8  (wraps past 63)
           ╰──┐               ┌──╯
              └──────┬────────┘
                     32
```

Each node stores only three things about the ring: its **successor** (next node
clockwise), its **predecessor**, and a **finger table** of shortcuts. No node
ever has a global view.

### 2. Lookup is O(log N), because of fingers

`finger[i]` points at the node that owns `id + 2^i`. Scanning the table from the
far end first means every hop covers at least half the remaining distance.

```
node 8 is asked: who owns key 54?

  finger table of node 8          the hops it takes
  i   start   owner
  0     9      24                 node 8   54 is not in (8, 24], so it is not mine.
  1    10      24                   │      Furthest finger still before 54 is 40.
  2    12      24                   ▼
  3    16      24                 node 40  54 is in (40, 56] -> my successor owns it
  4    24      24                   │
  5    40      40                   ▼
                                 node 56  ◄── answer

                                 2 hops, not a 4-node walk around the ring
```

Fingers are only an optimisation: a stale finger costs hops, never a wrong
answer. Correctness rests on the successor pointer alone.

### 3. Joining is not atomic — `stabilize` finishes the job

A join fixes only the new node's own successor. Everyone else still points past
it. A background thread on every node runs `stabilize` once a second, asking "is
there someone between me and my successor?", and the ring converges on its own.

```mermaid
sequenceDiagram
    autonumber
    participant N40 as new node 40
    participant N8 as node 8
    participant N56 as node 56
    Note over N8,N56: ring is 8 -> 56 -> 8
    N40->>N8: find_successor(40)
    N8-->>N40: node 56
    Note left of N40: successor = 56
    N40->>N56: notify(40)
    Note right of N56: predecessor = 40
    Note over N8: node 8 still thinks<br/>its successor is 56 — stale
    loop stabilize, every 1s
        N8->>N56: get_predecessor()
        N56-->>N8: node 40
        Note over N8: 40 lies between me and 56<br/>successor = 40
        N8->>N40: notify(8)
        Note left of N40: predecessor = 8
    end
    Note over N40,N56: ring is 8 -> 40 -> 56 -> 8
```

This is the interesting part: the ring is only **eventually** correct, so a
node's state is being rewritten by background threads while requests keep
arriving on other threads.

## Inside one node

```mermaid
flowchart LR
    PEERS["other nodes"]

    subgraph proc["one node = one OS process"]
        direction LR
        ACC["rpc-accept<br/>serve_forever()"]
        REQ["rpc-1 … rpc-N<br/>one thread per request"]
        STAB["stabilize<br/>every 1s"]
        FIX["fix_fingers<br/>every 1s"]
        STATE["ring state<br/>successor · predecessor<br/>finger[] · successor_list<br/><br/>one threading.Lock"]

        ACC -->|spawns| REQ
        REQ --> STATE
        STAB --> STATE
        FIX --> STATE
    end

    PEERS -->|XML-RPC| ACC
    STAB -->|XML-RPC, lock NOT held| PEERS
    FIX -->|XML-RPC, lock NOT held| PEERS
```

**What the lock protects.** `address`, `id` and `ref` are written once in
`__init__` and never again, so any thread reads them freely. The four mutable
fields — `successor`, `predecessor`, `finger`, `successor_list` — share one
lock. `predecessor` is the one with many writers: every inbound `notify` runs on
its own thread, and during a join burst several arrive at once.

**The rule that makes it work.** A lock is local; a remote call is not. Holding a
lock across an RPC means a stranger's process decides when your lock is released.
So every write follows the same shape:

```python
with self.lock:          # 1. copy what you need
    succ = self.successor
x = call(succ, ...)      # 2. remote call, holding nothing
with self.lock:
    if self.successor != succ:
        return           # 3. the world moved; this answer is stale
    ...                  # 4. only now write
```

**One deliberate exception:** `ping` takes no lock at all. It reads only the
immutable `id`, and a liveness check that can queue behind other work is useless
as a liveness check. [BUG-5](BUG_JOURNAL.md) proved the point by accident — when
a node was deadlocked, `ping` was the only method still answering.

## Bugs this project exists to document

| # | Bug | Root cause |
| --- | --- | --- |
| 1 | XML-RPC "cannot marshal NodeRef" | `namedtuple` is not a `tuple` to xmlrpc's type-exact dispatcher |
| 2 | Two ports, one ID | 64 slots is small; SHA-1 collisions are expected |
| 3 | Lost `predecessor` updates | Check-then-act race: read, check and write were three unlocked lines. The GIL makes one bytecode atomic, not a sequence |
| 4 | A thread deadlocked against itself | A locked method called another locked method; `threading.Lock` is not reentrant |
| 5 | A single node deadlocked on its own first pass | `stabilize` held the lock across an RPC to *itself* — the first node in a ring is its own successor. Deterministic, and it fires before the textbook two-node deadlock can |
| 6 | The thread dump saw nothing | `faulthandler` was armed *after* `join()`, so it could not diagnose a hanging join |

Two diagnostics made these visible, both still in the code:

- `--dump-after 12` — repeating `faulthandler` thread dumps. Two byte-identical
  dumps seconds apart is how you tell a deadlock from something merely slow.
- `--race-window 0.3` — an artificial pause between a check and the write that
  depends on it, to widen a race until it is easy to see. `0.0` in normal runs.

Every log line is `[node <id>][<thread name>] message`, and every pointer change
is logged. That format is what found all six.

## Tests

```powershell
python test_ring.py       # single process: intervals, hashing, lookup, hop counts
python test_cluster.py    # starts 5 real processes, waits for convergence,
                          # then 5 threads look up all 64 keys at once
```

`test_cluster.py` checks every answer against a plain linear scan of the live
IDs, and its last phase kills a node — currently an expected failure (see below).

## Status

Implemented: ring logic, lookup with fingers, networked join, background
`stabilize` and `fix_fingers`, and correct locking.

Not implemented: **failure handling.** There is no `check_predecessor` loop, no
RPC timeouts, and `successor_list` is tracked but never used to skip a dead node,
so killing a node leaves a broken ring. Key/value storage and replication are
also out of scope — the project is about the ring, not the data.

## Files

| File | |
| --- | --- |
| [node.py](node.py) | a node: ring logic, RPC server, background threads |
| [client.py](client.py) | inspect a running ring from outside |
| [test_ring.py](test_ring.py) · [test_cluster.py](test_cluster.py) | single-process and five-process tests |
| [LEARNING.md](LEARNING.md) | what each stage built, and why |
| [BUG_JOURNAL.md](BUG_JOURNAL.md) | the six bugs, with the evidence |
| [demo.md](demo.md) · [NOTES.md](NOTES.md) | a walkthrough of the race and the deadlock |

The three locking stages are tagged, so the bugs can be reproduced:
`v1-no-locks`, `v2-naive-lock`, `v3-correct-locking`.
