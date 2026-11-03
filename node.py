"""
node.py -- a single Chord DHT node.

Stage 1: ring arithmetic and lookup. No networking and no threads yet.
"""

import hashlib
from collections import namedtuple

# --------------------------------------------------------------- constants

M = 6                       # bits in an ID
RING = 2 ** M               # IDs are 0 .. 63
SUCCESSOR_LIST_LEN = 3      # how many successors we track (used in Stage 6)

# An immutable reference to a node: just enough to identify it and reach it.
# Immutable on purpose -- a thread publishes a new successor by assigning a
# whole new NodeRef, so no reader can ever observe a half-updated reference.
NodeRef = namedtuple("NodeRef", ["id", "address"])


def hash_id(address):
    """Map an address like "127.0.0.1:5001" to a point on the ring."""
    digest = hashlib.sha1(address.encode("utf-8")).digest()
    return int.from_bytes(digest, "big") % RING


# ------------------------------------------------------- interval helpers
#
# The ID space is a circle, so "between a and b" always means "walking
# clockwise from a towards b", which may cross 0.  Getting these two
# functions right is the foundation of everything else.


def in_open(x, a, b):
    """True if x is strictly inside (a, b), clockwise from a to b.

    (56, 3) is 57..63, 0, 1, 2.
    a == b is read as "the whole ring except a".
    """
    if a == b:
        return x != a
    if a < b:
        return a < x < b
    return x > a or x < b           # the interval crosses 0


def in_half_open(x, a, b):
    """True if x is inside (a, b] -- open at a, closed at b, clockwise.

    a == b is read as "the whole ring", so every x is inside.
    """
    if a == b:
        return True
    if a < b:
        return a < x <= b
    return x > a or x <= b          # the interval crosses 0


# ------------------------------------------------------------ remote calls
#
# Every call to another node goes through call().  In Stage 1 all nodes live
# in this one process, so a "remote" call is a plain method lookup by
# address.  Stage 2 replaces only the body of this function with real
# XML-RPC, and Stage 6 adds timeouts in the same one place.  That is why
# this seam exists: one function to change, instead of a dozen call sites.

LOCAL_NODES = {}                    # address -> ChordNode


def call(ref, method, *args):
    """Invoke `method` on the node identified by `ref`."""
    return getattr(LOCAL_NODES[ref.address], method)(*args)


# ---------------------------------------------------------------- the node


class ChordNode:
    def __init__(self, address, node_id=None):
        self.address = address
        # node_id is an override for tests and demos, so we can build a ring
        # with chosen IDs.  Real nodes hash their own address.
        self.id = hash_id(address) if node_id is None else node_id
        self.ref = NodeRef(self.id, self.address)

        # ---- all of the node's ring state ----------------------------
        self.successor = self.ref           # alone in the ring: our own
        self.predecessor = None             # unknown until someone notifies us
        self.finger = [self.ref] * M        # finger[i] covers id + 2**i
        self.successor_list = [self.ref]    # up to SUCCESSOR_LIST_LEN entries

    # ---- plain reads, later exposed over RPC --------------------------

    def get_successor(self):
        return self.successor

    def get_predecessor(self):
        return self.predecessor

    # ---- lookup -------------------------------------------------------

    def closest_preceding_finger(self, key):
        """The closest node we know about that still precedes key.

        Scanning the finger table from the far end first means each hop
        covers as much of the remaining distance as possible.
        """
        for i in range(M - 1, -1, -1):
            f = self.finger[i]
            if f is not None and in_open(f.id, self.id, key):
                return f
        return self.ref                     # we know nobody better than us

    def find_successor(self, key):
        """The node responsible for key: the first node at or after key."""
        if key == self.id:
            return self.ref                 # we own our own id

        succ = self.successor
        # Is key in the arc we are directly responsible for handing off?
        if in_half_open(key, self.id, succ.id):
            return succ

        nxt = self.closest_preceding_finger(key)
        if nxt.id == self.id:
            return succ                     # no better hop; stop here
        # Recursive forwarding: we ask nxt and pass its answer back.
        return call(nxt, "find_successor", key)
