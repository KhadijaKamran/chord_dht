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


def main():
    parser = argparse.ArgumentParser(description="Inspect a Chord ring.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_state = sub.add_parser("state", help="print one node's ring state")
    p_state.add_argument("address")

    p_lookup = sub.add_parser("lookup", help="ask a node who owns a key")
    p_lookup.add_argument("address")
    p_lookup.add_argument("key", type=int)

    args = parser.parse_args()
    if args.command == "state":
        show_state(args.address)
    else:
        show_lookup(args.address, args.key)


if __name__ == "__main__":
    main()
