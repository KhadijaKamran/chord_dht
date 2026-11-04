"""
client.py -- inspect a running Chord ring from outside.

    python client.py state 127.0.0.1:5001
    python client.py lookup 127.0.0.1:5001 42

This is a plain XML-RPC client: it imports nothing from node.py, which is a
useful check that the protocol really is just data on a wire.
"""

import argparse
import xmlrpc.client


def proxy(address):
    return xmlrpc.client.ServerProxy("http://%s/" % address, allow_none=True)


def show_state(address):
    s = proxy(address).get_state()
    pred = s["predecessor"]
    print("node %d at %s" % (s["id"], s["address"]))
    print("  predecessor : %s" % (pred[0] if pred else "-"))
    print("  successor   : %s" % s["successor"][0])
    print("  succ list   : %s" % [r[0] for r in s["successor_list"]])
    print("  fingers     :")
    for i, start, owner in s["fingers"]:
        print("    [%d] start %2d -> node %d" % (i, start, owner))


def show_lookup(address, key):
    ref = proxy(address).find_successor(key)
    print("key %d -> node %d at %s" % (key, ref[0], ref[1]))


def show_ring(addresses):
    """Check every given node against the ring its live IDs imply."""
    states = {}
    for a in addresses:
        try:
            states[a] = proxy(a).get_state()
        except Exception as exc:
            print("  %-18s UNREACHABLE (%s)" % (a, type(exc).__name__))
    if not states:
        print("  no live nodes")
        return

    live = sorted(s["id"] for s in states.values())
    print("  live ids: %s" % live)

    ok = True
    for s in sorted(states.values(), key=lambda s: s["id"]):
        i = live.index(s["id"])
        want_succ = live[(i + 1) % len(live)]
        want_pred = live[(i - 1) % len(live)]
        succ = s["successor"][0]
        pred = s["predecessor"][0] if s["predecessor"] else None
        notes = []
        if succ != want_succ:
            notes.append("succ should be %d" % want_succ)
        if pred != want_pred:
            notes.append("pred should be %d" % want_pred)
        if notes:
            ok = False
        print("  node %2d   succ %-5s pred %-6s%s"
              % (s["id"], succ, pred, "; ".join(notes)))

    # Follow the successor pointers for real, rather than trusting the table.
    # A broken ring shows up as a walk that never comes back, or comes back
    # too soon having skipped nodes.
    start = min(states.values(), key=lambda s: s["id"])
    walk, seen = [start["id"]], {start["id"]}
    addr = start["successor"][1]
    for _ in range(len(live) + 1):
        try:
            nxt = proxy(addr).get_state()
        except Exception:
            walk.append("DEAD")
            break
        walk.append(nxt["id"])
        if nxt["id"] in seen:
            break
        seen.add(nxt["id"])
        addr = nxt["successor"][1]

    print("  walk:     %s" % " -> ".join(str(w) for w in walk))
    print("  visited %d of %d live nodes" % (len(seen), len(live)))
    print("  RING: %s" % ("OK" if ok else "BROKEN"))


def main():
    parser = argparse.ArgumentParser(description="Inspect a Chord ring.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_state = sub.add_parser("state", help="print one node's ring state")
    p_state.add_argument("address")

    p_lookup = sub.add_parser("lookup", help="ask a node who owns a key")
    p_lookup.add_argument("address")
    p_lookup.add_argument("key", type=int)

    p_ring = sub.add_parser("ring", help="check the whole ring for consistency")
    p_ring.add_argument("addresses", nargs="+")

    args = parser.parse_args()
    if args.command == "state":
        show_state(args.address)
    elif args.command == "lookup":
        show_lookup(args.address, args.key)
    else:
        show_ring(args.addresses)


if __name__ == "__main__":
    main()
