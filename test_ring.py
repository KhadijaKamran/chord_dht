"""
test_ring.py -- Stage 1 checks.

Verifies the interval helpers (including wraparound) and then lookup on a
static, hand-built ring.  Everything here is single threaded, so a failure
means the ring arithmetic is wrong -- nothing else.

    python test_ring.py
"""

import math

import node as node_mod
from node import M, RING, ChordNode, hash_id, in_open, in_half_open

# The static ring from the plan.  Chosen IDs, not hashed, so the expected
# answers are obvious by eye.
IDS = [1, 8, 14, 21, 32, 38, 42, 48, 51, 56]

# These checks run the whole ring inside one process, so there are no sockets
# to talk to.  We replace node.call with a local dispatch by address: the ring
# arithmetic is identical either way, and we get to test it without starting
# ten servers.
LOCAL_NODES = {}                        # address -> ChordNode


def local_call(ref, method, *args):
    return getattr(LOCAL_NODES[ref.address], method)(*args)


node_mod.call = local_call


def test_intervals():
    # --- in_open: no wraparound
    assert in_open(5, 1, 8)
    assert not in_open(1, 1, 8)         # open at a
    assert not in_open(8, 1, 8)         # open at b
    assert not in_open(9, 1, 8)

    # --- in_open: wraparound, (56, 3) is 57..63, 0, 1, 2
    assert in_open(60, 56, 3)
    assert in_open(0, 56, 3)
    assert in_open(2, 56, 3)
    assert not in_open(3, 56, 3)        # open at b
    assert not in_open(56, 56, 3)       # open at a
    assert not in_open(30, 56, 3)       # the long way round is not inside

    # --- in_open: a == b means the whole ring except a
    assert in_open(0, 8, 8)
    assert in_open(7, 8, 8)
    assert not in_open(8, 8, 8)

    # --- in_half_open: no wraparound
    assert not in_half_open(1, 1, 8)    # open at a
    assert in_half_open(5, 1, 8)
    assert in_half_open(8, 1, 8)        # closed at b
    assert not in_half_open(9, 1, 8)

    # --- in_half_open: wraparound
    assert in_half_open(60, 56, 3)
    assert in_half_open(0, 56, 3)
    assert in_half_open(3, 56, 3)       # closed at b
    assert not in_half_open(56, 56, 3)  # open at a
    assert not in_half_open(40, 56, 3)

    # --- in_half_open: a == b means the whole ring
    assert in_half_open(0, 8, 8)
    assert in_half_open(8, 8, 8)

    print("PASS  interval helpers, including wraparound")


def test_hash_id():
    for port in range(5001, 5011):
        h = hash_id(f"127.0.0.1:{port}")
        assert 0 <= h < RING, h
    # Same address must always give the same ID, in every process.
    assert hash_id("127.0.0.1:5001") == hash_id("127.0.0.1:5001")
    print("PASS  hash_id stays in 0..63 and is deterministic")


def expected_successor(key):
    """The right answer, computed the slow obvious way: first id >= key."""
    for nid in IDS:
        if nid >= key:
            return nid
    return IDS[0]                       # wrapped past the end of the ring


def build_ring():
    """Build the 10-node ring with every pointer already perfect."""
    nodes = []
    for i, nid in enumerate(IDS):
        n = ChordNode(f"127.0.0.1:{5001 + i}", node_id=nid)
        LOCAL_NODES[n.address] = n      # so call() can reach it
        nodes.append(n)

    count = len(nodes)
    by_id = {n.id: n for n in nodes}
    for i, n in enumerate(nodes):
        n.successor = nodes[(i + 1) % count].ref
        n.predecessor = nodes[(i - 1) % count].ref
        n.successor_list = [nodes[(i + k) % count].ref for k in (1, 2, 3)]
        for j in range(M):
            start = (n.id + 2 ** j) % RING
            n.finger[j] = by_id[expected_successor(start)].ref
    return nodes


def test_lookup(nodes):
    """Every key, asked from every node, must give the same right answer."""
    for n in nodes:
        for key in range(RING):
            got = n.find_successor(key)
            want = expected_successor(key)
            assert got.id == want, (
                f"node {n.id}: find_successor({key}) -> {got.id}, expected {want}")
    print(f"PASS  {len(nodes) * RING} lookups (every key from every node) "
          f"match the sorted ring")


def test_hop_count(nodes):
    """Count forwarding hops, to see the log(N) behaviour for real."""
    original = node_mod.call
    hops = [0]

    def counting_call(ref, method, *args):
        if method == "find_successor":
            hops[0] += 1
        return original(ref, method, *args)

    node_mod.call = counting_call
    try:
        worst = 0
        for n in nodes:
            for key in range(RING):
                hops[0] = 0
                n.find_successor(key)
                worst = max(worst, hops[0])
    finally:
        node_mod.call = original

    print(f"PASS  worst case {worst} forwarding hops for {len(nodes)} nodes "
          f"(log2({len(nodes)}) = {math.log2(len(nodes)):.1f})")


if __name__ == "__main__":
    test_intervals()
    test_hash_id()
    ring = build_ring()
    print("      ring:", " ".join(str(n.id) for n in ring))
    test_lookup(ring)
    test_hop_count(ring)
    print("ALL STAGE 1 CHECKS PASSED")
