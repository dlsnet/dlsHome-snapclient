#!/usr/bin/env python3
"""Classify TCP loss-recovery episodes in a Snapserver-side tcpdump header trace.

Reads `tcpdump -tt -n -S [-v]` text output (plain or .gz, one- or two-line
records). For each client, an episode starts at the third consecutive
duplicate ACK and ends when the client's cumulative ACK covers everything the
server had sent when the episode started. A duplicate ACK is counted only
when a distinct ahead sequence range was sent in that ACK epoch. This is a
conservative inference of out-of-order arrivals from a server-side trace.
Unfinished episodes retain their observed duration and count toward over-1s,
but cannot establish a capped or uncapped verdict.

With CONFIG_LWIP_TCP_OOSEQ_MAX_PBUFS=4 the client keeps only four of those
segments, so no single ACK advance in an episode exceeds about 5 MSS
(7,200 B at MSS 1440) and recovery crawls one segment per delayed ACK. With
the cap removed, repairing the hole releases the whole queue in one jump.

Usage:
    python3 tools/tcp_recovery_fingerprint.py TRACE CLIENT_IP [CLIENT_IP ...]
    python3 tools/tcp_recovery_fingerprint.py --self-check
"""

import datetime as dt
import gzip
import re
import sys

MSS = 1440
BIG_EPISODE = 10          # out-of-order arrivals that make an episode informative
CAPPED_JUMP = 6 * MSS     # hole + 4 queued segments, plus one coalesced ACK

HEADER = re.compile(
    r"(\d+\.\d+\.\d+\.\d+)\.(\d+) > (\d+\.\d+\.\d+\.\d+)\.(\d+): Flags \[[^\]]*\]"
    r"(?:, cksum \S+ \([^)]*\))?(?:, seq (\d+)(?::(\d+))?)?(?:, ack (\d+))?(?:, win (\d+))?")
TIMESTAMP = re.compile(r"^(\d{9,}\.\d+) ")


def seq_diff(a, b):
    """Signed distance a - b in 32-bit sequence space."""
    return ((a - b + 2**31) % 2**32) - 2**31


def records(lines):
    stamp = None
    for line in lines:
        match = TIMESTAMP.match(line)
        if match:
            stamp = float(match[1])
        header = HEADER.search(line)
        if header and stamp is not None:
            yield stamp, header


def episodes(lines, clients):
    flows, done = {}, []
    for stamp, h in records(lines):
        src, src_port, dst, dst_port = h[1], h[2], h[3], h[4]
        if dst in clients and h[6]:
            flow = flows.setdefault((dst, dst_port), {"hi": None, "ack": None, "win": None, "dups": 0,
                                                      "open": None, "pending": set(), "seen": set(),
                                                      "last": stamp})
            flow["last"] = stamp
            if h[5] and flow["ack"] is not None:
                start = int(h[5])
                segment = (start, int(h[6]))
                if seq_diff(start, flow["ack"]) > 0 and segment not in flow["seen"]:
                    flow["seen"].add(segment)
                    flow["pending"].add(segment)
            end = int(h[6])
            if flow["hi"] is None or seq_diff(end, flow["hi"]) > 0:
                flow["hi"] = end
        elif src in clients and h[7] and (src, src_port) in flows:
            flow, ack = flows[(src, src_port)], int(h[7])
            flow["last"] = stamp
            win = int(h[8]) if h[8] else None
            if flow["ack"] is None or seq_diff(ack, flow["ack"]) < 0:
                flow["ack"] = ack
                flow["win"] = win
                continue
            advance, current = seq_diff(ack, flow["ack"]), flow["open"]
            if advance == 0:
                if win is not None and win == flow["win"] and flow["pending"]:
                    flow["pending"].pop()  # One distinct ahead-range per duplicate ACK.
                    flow["dups"] += 1
                    if current:
                        current["ooo"] += 1
                    elif flow["dups"] == 3:
                        flow["open"] = {"t": stamp, "client": src, "ooo": 3, "max_jump": 0,
                                        "target": flow["hi"], "start": ack}
            else:
                flow["dups"] = 0
                flow["pending"].clear()  # Stale sends cannot credit a later ACK epoch.
                flow["seen"].clear()
                if current:
                    current["max_jump"] = max(current["max_jump"], advance)
                    if seq_diff(ack, current["target"]) >= 0:
                        current["seconds"] = stamp - current["t"]
                        current["unfinished"] = False
                        done.append(current)
                        flow["open"] = None
            flow["ack"] = ack
            flow["win"] = win
    for flow in flows.values():
        if flow["open"]:
            flow["open"]["seconds"] = max(0, flow["last"] - flow["open"]["t"])
            flow["open"]["unfinished"] = True
            done.append(flow["open"])
    return done


def verdict(client_episodes):
    big = [e for e in client_episodes if not e["unfinished"] and e["ooo"] >= BIG_EPISODE]
    if len(big) < 3:
        return "inconclusive", big
    released = sum(e["max_jump"] > CAPPED_JUMP for e in big)
    if released == 0:
        return "capped", big
    return ("uncapped" if released * 2 >= len(big) else "mixed"), big


def report(path, clients):
    opener = gzip.open if path.endswith(".gz") else open
    with opener(path, "rt", errors="replace") as source:
        found = episodes(source, set(clients))
    for client in clients:
        mine = [e for e in found if e["client"] == client]
        result, big = verdict(mine)
        longest = sorted(mine, key=lambda e: -e["seconds"])[:5]
        print(f"{client}: {result}; episodes={len(mine)} unfinished={sum(e['unfinished'] for e in mine)} "
              f"big(>={BIG_EPISODE} paired ahead ranges)={len(big)} "
              f"max-jump-in-big={max((e['max_jump'] for e in big), default=0)} B "
              f"over-1s={sum(e['seconds'] > 1 for e in mine)}")
        for e in longest:
            when = dt.datetime.fromtimestamp(e["t"], dt.timezone.utc).strftime("%H:%M:%S")
            print(f"    {when}Z {e['seconds']:5.2f}s{'+' if e['unfinished'] else ' '} "
                  f"paired-ahead={e['ooo']:3d} max-jump={e['max_jump']:6d} B")


def self_check():
    def line(t, src, dst, rest):
        return f"{1_790_000_000 + t:.6f} IP {src} > {dst}: Flags [.], {rest}\n"

    server, client = "192.0.2.45.1704", "192.0.2.122.50000"

    def trace(queued_after_hole, base):
        # One hole at `base`, 20 segments arrive after it, the client keeps `queued_after_hole`.
        out = [line(1.0, server, client, f"seq {base - MSS}:{base}, ack 1, win 65535, length {MSS}"),
               line(1.001, client, server, f"ack {base}, win 65535, length 0"),
               line(1.002, server, client, f"seq {base}:{base + MSS}, ack 1, win 65535, length {MSS}")]
        for i in range(20):
            start = base + (i + 1) * MSS
            out.append(line(1.01 + i / 1000, server, client,
                            f"seq {start}:{start + MSS}, ack 1, win 65535, length {MSS}"))
        for i in range(20):
            out.append(line(1.031 + i / 1000, client, server,
                            f"ack {base}, win 65535, length 0"))
        repaired = base + (1 + queued_after_hole) * MSS
        out.append(line(1.06, client, server, f"ack {repaired}, win 65535, length 0"))
        t, ack = 1.3, repaired
        while ack < base + 21 * MSS:
            ack += MSS
            out.append(line(t, client, server, f"ack {ack}, win 65535, length 0"))
            t += 0.25
        return out

    for hole_at in (1_000_000, 2**32 - 5 * MSS):  # plain and wrapping sequence space
        capped = trace(4, hole_at) * 3
        uncapped = trace(20, hole_at) * 3
        found = episodes(capped, {"192.0.2.122"})
        assert len(found) == 3 and all(e["ooo"] == 20 and e["max_jump"] == 5 * MSS for e in found), found
        assert found[0]["seconds"] > 3, found[0]
        assert verdict(found)[0] == "capped"
        found = episodes(uncapped, {"192.0.2.122"})
        assert all(e["max_jump"] == 21 * MSS and e["seconds"] < 0.1 for e in found), found
        assert verdict(found)[0] == "uncapped"
    two_line = ["1790000001.000000 IP (tos 0x0, ttl 64, length 1480)\n",
                f"    {server} > {client}: Flags [P.], cksum 0x1 (correct), seq 10:1450, ack 1, win 65535, length 1440\n"]
    assert next(records(two_line))[1][6] == "1450"
    assert verdict([])[0] == "inconclusive"
    noise = [line(1, server, client, "seq 998560:1000000, ack 1, length 1440"),
             line(1.001, client, server, "ack 1000000, length 0")]
    noise += [line(1.01 + i / 1000, client, server, "ack 1000000, length 0")
              for i in range(20)]
    assert verdict(episodes(noise * 3, {"192.0.2.122"}))[0] == "inconclusive"
    repeated = [line(1, server, client, "seq 998560:1000000, ack 1, win 65535, length 1440"),
                line(1.001, client, server, "ack 1000000, win 65535, length 0")]
    for i in range(20):
        repeated += [line(1.01 + i / 1000, server, client,
                          "seq 1001440:1002880, ack 1, win 65535, length 1440"),
                     line(1.01 + i / 1000 + 0.0001, client, server,
                          "ack 1000000, win 65535, length 0")]
    repeated.append(line(1.1, client, server, "ack 1002880, win 65535, length 0"))
    assert episodes(repeated, {"192.0.2.122"}) == []
    assert verdict(episodes(repeated * 3, {"192.0.2.122"}))[0] == "inconclusive"
    updates = [line(1, server, client, "seq 998560:1000000, ack 1, win 65535, length 1440"),
               line(1.001, client, server, "ack 1000000, win 100, length 0")]
    for i in range(20):
        start = 1_000_000 + (i + 1) * MSS
        updates += [line(1.01 + i / 1000, server, client,
                         f"seq {start}:{start + MSS}, ack 1, win 65535, length {MSS}"),
                    line(1.01 + i / 1000 + 0.0001, client, server,
                         f"ack 1000000, win {101 + i}, length 0")]
    assert verdict(episodes(updates * 3, {"192.0.2.122"}))[0] == "inconclusive"
    stalled = trace(20, 1_000_000)
    stalled = stalled[:stalled.index(next(entry for entry in stalled if "ack 1030240" in entry))]
    stalled.append(line(7.0, client, server, "ack 1000000, win 65535, length 0"))
    found = episodes(stalled, {"192.0.2.122"})
    assert len(found) == 1 and found[0]["unfinished"] and found[0]["seconds"] > 5
    assert verdict(found)[0] == "inconclusive"
    print("tcp_recovery_fingerprint self-check passed")


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-check"]:
        self_check()
    elif len(sys.argv) >= 3 and not sys.argv[1].startswith("-"):
        report(sys.argv[1], sys.argv[2:])
    else:
        raise SystemExit(__doc__)
