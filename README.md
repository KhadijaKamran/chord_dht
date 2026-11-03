# chord_dht

A small Chord distributed hash table in Python, built to study concurrency:
locks, races, deadlocks, and node failure. Standard library only.

- ID space: `m = 6`, so IDs are `0..63`.
- Each node is its own OS process on localhost with its own port.
- Nodes talk over XML-RPC.

## Requirements

Python 3.9+ (written to stay 3.9-compatible; no third-party packages).

## How to run

Open one PowerShell window per node.

Start the first node (creates a new ring):

```powershell
python node.py --port 5001
```

Start more nodes, each joining through any node already in the ring:

```powershell
python node.py --port 5004 --join 127.0.0.1:5001
python node.py --port 5005 --join 127.0.0.1:5001
```

A node's ID is `SHA-1(address) mod 64`. With only 64 slots, some ports
collide — **5002 and 5003 both hash to ID 55** (see BUG-2), so the demos use
5001, 5004, 5005, 5006, 5007 (IDs 24, 23, 6, 5, 14). To pick IDs yourself:

```powershell
python node.py --port 5001 --id 10
```

Inspect the ring from another window:

```powershell
python client.py state 127.0.0.1:5002
python client.py lookup 127.0.0.1:5002 42
```

Kill a node to watch the ring heal: close its window, or

```powershell
Get-Process python | Where-Object { $_.Id -eq <pid> } | Stop-Process
```

## Architecture

### Processes

Every node is a separate `python node.py` process. Nothing is shared in
memory between nodes; the only way one node learns anything about another is
by making an RPC call. This is deliberate: it means a slow or dead node is a
real network problem, not a Python exception we can catch locally.

### RPC

Each node runs an XML-RPC server (`ThreadingMixIn`), so **every incoming
request is handled on its own thread**. A node is therefore both a server
(answering other nodes) and a client (calling them). Two nodes calling each
other at the same moment is normal, not exceptional — that is how we will
produce a deadlock in Stage 4.

### Threads inside one node

| Thread | Created by | Job |
| --- | --- | --- |
| main | startup | parse args, start the server, join the ring, then wait |
| request threads | the XML-RPC server, one per call | run `find_successor`, `notify`, `ping`, ... |
| `stabilize` | us | every ~1s: verify our successor, tell it about us |
| `fix_fingers` | us | every ~1s: refresh one finger table entry |
| `check_predecessor` | us (Stage 6) | every ~1s: drop the predecessor if it is dead |

Request threads and background threads touch the *same* node state. That
shared state is what the lock in Stage 5 protects.

### State each node holds

- `id` — `SHA-1(address) mod 2**m`, fixed for the life of the process.
- `address` — `"127.0.0.1:<port>"`, fixed.
- `successor` — the next node clockwise. The one piece of state the ring
  cannot be correct without.
- `predecessor` — the previous node clockwise, or `None` if unknown.
- `finger[0..m-1]` — shortcuts to nodes at distance `2**i`, for fast lookup.
- `successor_list` — the next 3 successors, used in Stage 6 to skip a dead one.

Nodes are referenced by immutable `NodeRef(id, address)` namedtuples, so a
reference can be read, copied, and passed between threads without being
mutated underneath us.

### Logging

Every log line is `[node <id>][<thread name>] message`, and every change of
successor or predecessor is logged. Most of what we learn in Stages 3–6 comes
from reading these lines across several windows.

## Documents

- [LEARNING.md](LEARNING.md) — what each stage built, and the concepts.
- [BUG_JOURNAL.md](BUG_JOURNAL.md) — issues we actually observed, and fixes.
