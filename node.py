"""
node.py -- a single Chord DHT node.

Stage 5: one lock per node, held only over local work.  Every operation that
needs a remote call does: copy state under the lock, release, call, re-acquire,
re-check that nothing moved, then write.  No lock is ever held across a remote
call, which is what removes both the Stage 3 races and the Stage 4 deadlocks.

    python node.py --port 5001                          # start a new ring
    python node.py --port 5004 --join 127.0.0.1:5001    # join that ring
    python node.py --port 5001 --race-window 0.5 --dump-after 10
"""

import argparse
import faulthandler
import hashlib
import http.client
import itertools
import logging
import socketserver
import sys
import threading
import time
import xmlrpc.client
from collections import namedtuple
from xmlrpc.server import SimpleXMLRPCServer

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
# Every call to another node goes through call().  Stage 1 dispatched these
# locally; now it is real XML-RPC over a socket.  Stage 6 adds timeouts and
# dead-node handling here -- one function body instead of a dozen call sites.


def call(ref, method, *args):
    """Invoke `method` on the node identified by `ref`, over XML-RPC."""
    with xmlrpc.client.ServerProxy("http://%s/" % ref.address,
                                   allow_none=True) as proxy:
        return getattr(proxy, method)(*args) # real tcp handshake, can block or give error


def as_ref(value):
    """Rebuild a NodeRef from what XML-RPC gives us (a 2-element list).

    Everything arriving from the wire goes through here, so the rest of the
    code only ever sees a NodeRef or None.
    """
    if value is None:
        return None
    return NodeRef(int(value[0]), str(value[1]))


def pack(value):
    """Convert a NodeRef into something XML-RPC can actually marshal.

    xmlrpc's Marshaller dispatches on the *exact* type of a value, so a
    namedtuple is not recognised as a tuple -- it raises "cannot marshal
    NodeRef objects".  Everything leaving this process goes through here.
    """
    if isinstance(value, NodeRef):
        return list(value)
    return value


def rpc_method(fn):
    """Adapt one of ChordNode's methods for the wire.

    This is the whole serialisation boundary: `pack` on the way out, `as_ref`
    on the way in.  Keeping it here means every method inside ChordNode can
    take and return real NodeRefs and never think about XML-RPC.
    """
    def wrapper(*args):
        return pack(fn(*args))
    wrapper.__name__ = fn.__name__
    return wrapper


# ---------------------------------------------------------------- the node


class ChordNode:
    def __init__(self, address, node_id=None, race_window=0.0):
        self.address = address
        # node_id is an override for tests and demos, so we can build a ring
        # with chosen IDs.  Real nodes hash their own address.
        self.id = hash_id(address) if node_id is None else node_id
        self.ref = NodeRef(self.id, self.address)

        # ---- all of the node's ring state ----------------------------
        self.successor = self.ref           # alone in the ring: own successor
        self.predecessor = None             # unknown until someone notifies us
        self.finger = [self.ref] * M        # finger[i] covers id + 2**i
        self.successor_list = [self.ref]    # up to SUCCESSOR_LIST_LEN entries

        # One lock for all four mutable fields above.  It is only ever held
        # over local work: copy under the lock, release, make the remote call,
        # re-acquire, re-check, write.
        #
        # A plain Lock, not RLock, and that is deliberate.  Stage 4 needed
        # RLock because locked methods called other locked methods (BUG-4).
        # With the scope fixed, no method holds this while calling another
        # that wants it, so reentrancy is not needed -- and a plain Lock will
        # deadlock loudly if anyone reintroduces nesting, where an RLock
        # would quietly hide it.
        self.lock = threading.Lock()

        # ---- background thread bookkeeping ---------------------------
        self.stop_event = threading.Event()  # set once, to stop every loop
        self._next_finger = -1               # fix_fingers works round robin

        # A diagnostic, not part of the algorithm: an artificial pause between
        # a check and the write that depends on it.  0.0 in normal runs; set
        # from --race-window to widen a race until it is easy to observe.
        self.race_window = race_window

    # ---- logging ------------------------------------------------------
    #
    # Format: [node <id>][<thread name>] message.  The thread name is the
    # whole point: it tells us which thread touched the state.

    def log(self, message, *args):
        logging.info("[node %d][%s] " + message, self.id,
                     threading.current_thread().name, *args)

    # ---- state changes, always logged ---------------------------------
    #
    # Every successor/predecessor change goes through these two methods, so
    # no pointer can move without leaving a line in the log.

    def set_successor(self, ref):
        if ref != self.successor:
            self.log("successor %s -> %s", self.successor.id, ref.id)
            self.successor = ref

    def set_predecessor(self, ref):
        if ref != self.predecessor:
            old = self.predecessor.id if self.predecessor else "-"
            new = ref.id if ref else "-"
            self.log("predecessor %s -> %s", old, new)
            self.predecessor = ref

    # ---- RPC methods: plain reads -------------------------------------

    def get_successor(self):
        with self.lock:
            return self.successor

    def get_predecessor(self):
        with self.lock:
            return self.predecessor

    def ping(self):
        """Liveness check.  Returns our id, so the caller learns who we are.

        Deliberately takes no lock: `id` is immutable, and a liveness check
        that can block behind other work is useless as a liveness check.
        """
        return self.id

    def get_state(self):
        """Everything a human or a test wants to see, as plain data.

        Under the lock, so an observer gets all four fields from the same
        instant instead of a torn mixture (which is what produced the
        "visited 4 of 3" nonsense from client.py's ring check).
        """
        with self.lock:
            return {
                "id": self.id,
                "address": self.address,
                "successor": list(self.successor),
                "predecessor": (list(self.predecessor)
                                if self.predecessor else None),
                "successor_list": [list(r) for r in self.successor_list],
                "fingers": [[i, (self.id + 2 ** i) % RING, self.finger[i].id]
                            for i in range(M)],
            }

    # ---- RPC methods: lookup ------------------------------------------

    def closest_preceding_finger(self, key):
        """The closest node we know about that still precedes key.

        Scanning the finger table from the far end first means each hop
        covers as much of the remaining distance as possible.
        """
        for i in range(M - 1, -1, -1):
            f = self.finger[i]
            if f is not None and in_open(f.id, self.id, key): # is f between self.id and key?
                return f
        return self.ref                     # we know nobody better than us

    def find_successor(self, key):
        """The node responsible for key: the first node at or after key.

        Read-only, so it needs the copy/release half of the pattern but no
        re-check: there is nothing to write, and an answer computed from a
        slightly old snapshot is ordinary staleness, which stabilize fixes.
        """
        if key == self.id:
            return self.ref                 # we own our own id

        # Copy the two things we need, consistently, under the lock.
        with self.lock:
            succ = self.successor
            # Is key in the arc we are directly responsible for handing off?
            if in_half_open(key, self.id, succ.id):
                return succ                 # answered locally, no remote call
            nxt = self.closest_preceding_finger(key)

        if nxt.id == self.id:
            return succ                     # no better hop; stop here
        # Lock released.  Recursive forwarding happens with nothing held, so a
        # slow or stuck peer costs us one thread, not the whole node.
        return as_ref(call(nxt, "find_successor", key))

    # ---- RPC methods: ring membership ---------------------------------

    def notify(self, value): # value says it wants to be our predecessor
        """Someone claims to be our predecessor.  Believe them if they are
        closer to us than whoever we currently think it is."""
        ref = as_ref(value)
        # The lock now covers read, check and write as one unit, which is
        # what fixes Stage 3's BUG-3.  There is no remote call in here, so
        # this particular use of the lock is correct.
        with self.lock:
            pred = self.predecessor                                 # READ
            if pred is None or in_open(ref.id, pred.id, self.id):   # CHECK
                time.sleep(self.race_window)
                self.set_predecessor(ref)                           # WRITE

    # ---- joining ------------------------------------------------------

    def create(self):
        """Start a new ring: we are alone, so we are our own successor."""
        self.log("created a new ring, alone")

    def join(self, bootstrap_address):
        """Join an existing ring through any node already in it."""
        # We know the bootstrap node's address but not its id, so ask.
        boot = NodeRef(call(NodeRef(-1, bootstrap_address), "ping"),
                       bootstrap_address)
        self.log("joining via node %d at %s", boot.id, bootstrap_address)

        succ = as_ref(call(boot, "find_successor", self.id))
        if succ.id == self.id:
            self.log("WARNING id %d is already taken; use --id to pick another",
                     self.id)
        self.set_successor(succ)

        # Tell our successor we exist, so it can point back at us.  Without
        # this nobody in the ring would know about us at all.
        call(succ, "notify", list(self.ref))
        # NOTE: our successor's *old* predecessor still points past us.  The
        # stabilize loop below is what eventually fixes that.

    # ---- background repair --------------------------------------------
    #
    # Join only produces a partial ring.  These two loops converge it, with
    # no node ever having a global view.  They run on their own threads, so
    # from here on the node's state is being rewritten while requests arrive.

    def stabilize_once(self):
        """Verify our successor, and make sure it points back at us.

        The pattern, in four steps:
          1. copy what we need, under the lock
          2. release, then make the remote call holding nothing
          3. re-acquire and re-check that the world has not moved
          4. only then write
        """
        # 1. copy
        with self.lock:
            succ = self.successor

        # 2. remote call with NO lock held
        x = as_ref(call(succ, "get_predecessor"))

        # 3. re-acquire and re-check
        with self.lock:
            if self.successor != succ:
                # Our successor changed while we were on the network, so `x`
                # describes a ring that no longer exists.  Acting on it would
                # be a check-then-act bug: the decision was made against state
                # that is now stale.  Drop it; the next pass will redo it.
                self.log("stabilize: successor moved %s -> %s mid-call, "
                         "discarding answer", succ.id, self.successor.id)
                return

            # 4. write.  The race_window sleep stays here deliberately: it is
            # local work, so holding the lock across it is merely slow, never
            # deadlock-prone -- and it proves the fix, because concurrent
            # threads now queue instead of interleaving.
            if x is not None and in_open(x.id, self.id, succ.id):
                time.sleep(self.race_window)
                self.set_successor(x)
                succ = x

        # Remote again, so again outside the lock.
        call(succ, "notify", list(self.ref))

    def fix_fingers_once(self):
        """Refresh one finger entry per pass, round robin.

        Fingers are only an optimisation, so repairing them slowly is fine:
        a stale finger costs hops, never correctness.

        Same shape as stabilize, minus the re-check: overwriting a finger that
        another pass just wrote costs hops at worst, so there is nothing to
        guard against.  Deciding *which* state needs a re-check is the point
        -- successors do, fingers do not.
        """
        with self.lock:
            self._next_finger = (self._next_finger + 1) % M
            i = self._next_finger

        start = (self.id + 2 ** i) % RING
        owner = self.find_successor(start)      # may call out; no lock held

        with self.lock:
            self.finger[i] = owner

    def _loop(self, name, once, interval):
        """Call `once` every `interval` seconds until stop_event is set.

        Event.wait(interval) both sleeps and watches for the stop signal, and
        returns True only if the event was set -- so shutdown is immediate
        instead of waiting out the current sleep.
        """
        while not self.stop_event.wait(interval):
            try:
                once()
            except Exception as exc:
                # Without this, one transient network error would kill the
                # thread silently and the node would stop repairing itself
                # while still looking healthy.  Stage 6 handles failures
                # properly; for now we log and keep looping.
                self.log("%s failed: %s: %s", name, type(exc).__name__, exc)

    def start_background(self, interval=1.0):
        """Start the repair loops.  stop() ends them."""
        for name, once in (("stabilize", self.stabilize_once),
                           ("fix_fingers", self.fix_fingers_once)):
            threading.Thread(target=self._loop, args=(name, once, interval),
                             name=name, daemon=True).start()
        self.log("background threads started, every %.1fs", interval)

    def stop(self):
        self.stop_event.set()


# ---------------------------------------------------------- the RPC server


class RPCServer(socketserver.ThreadingMixIn, SimpleXMLRPCServer):
    """An XML-RPC server that handles each request on its own thread."""

    daemon_threads = True       # request threads must not block process exit
    allow_reuse_address = True  # restart on the same port without waiting
    _counter = itertools.count(1)

    # Runs on a NEW thread for each INCOMING request.
    def process_request_thread(self, request, client_address): 
        # Name request threads rpc-1, rpc-2, ... so the logs stay readable.
        threading.current_thread().name = "rpc-%d" % next(self._counter)
        super().process_request_thread(request, client_address)


# ----------------------------------------------------------------- startup


def main():
    parser = argparse.ArgumentParser(description="A Chord DHT node.")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--join", metavar="ADDRESS",
                        help="address of a node already in the ring")
    parser.add_argument("--id", type=int, dest="node_id",
                        help="override the hashed id (demos and tests)")
    parser.add_argument("--race-window", type=float, default=0.0,
                        metavar="SECONDS", dest="race_window",
                        help="diagnostic: pause between a check and its write "
                             "to widen a race (e.g. 0.3)")
    parser.add_argument("--dump-after", type=float, default=0.0,
                        metavar="SECONDS", dest="dump_after",
                        help="diagnostic: print a traceback for every thread "
                             "every SECONDS, to see where they are stuck")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="%(asctime)s.%(msecs)03d %(message)s",
                        datefmt="%H:%M:%S")

    # Python's built-in thread dump.  dump_traceback_later is the portable way
    # to trigger one: signal-based dumps do not work on Windows.  repeat=True
    # fires it over and over, so a thread can be seen stuck at the *same* line
    # minutes later -- which is how you tell a deadlock from something slow.
    #
    # Registered here, before anything can block: it was originally after
    # join(), which meant it could not diagnose a join that hung -- exactly
    # the case we needed it for.
    if args.dump_after:
        faulthandler.dump_traceback_later(args.dump_after, repeat=True,
                                          file=sys.stderr)

    address = "127.0.0.1:%d" % args.port
    node = ChordNode(address, node_id=args.node_id,
                     race_window=args.race_window)

    server = RPCServer(("127.0.0.1", args.port), allow_none=True,
                       logRequests=False)
    # Register only the methods that are part of the protocol, rather than
    # exposing every public method on the object.
    for name in ("get_successor", "get_predecessor", "find_successor",
                 "notify", "ping", "get_state"):
        server.register_function(rpc_method(getattr(node, name)), name)

    # The server runs in its own thread so the main thread can do the join
    # and then stay alive.  Peers can reach us from this moment on.
    threading.Thread(target=server.serve_forever, name="rpc-accept",
                     daemon=True).start()
    node.log("listening on %s", address)

    if args.join:
        node.join(args.join)
    else:
        node.create()

    node.start_background()

    # The main thread has nothing left to do but must stay alive: when it
    # returns the process exits and every daemon thread is killed.
    # time.sleep is used rather than a blocking wait because it is reliably
    # interruptible by Ctrl+C on Windows.
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        node.stop()
        node.log("shutting down")


if __name__ == "__main__":
    main()
