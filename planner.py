"""Pure decision logic: which room suits whom, and the best overall room plan."""
import re

SIZE = {"single": 0, "double": 1, "family": 2}
LAYOUT = {f * 100 + n: "single" if n <= 2 else "double" if n <= 4 else "family"
          for f in range(1, 5) for n in range(1, 6)}
FORBID = 10 ** 7
UNPLACED = 10 ** 6


def parse_time(v):
    """'17:10', '5:05pm', '4 PM', '2026-01-01T16:00:00' -> minutes after midnight."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return int(v)
    s = re.sub(r"^\d{4}-\d\d-\d\d[t ]", "", str(v).strip().lower())
    if s == "noon":
        return 720
    m = re.search(r"(?:^|\s)(\d{1,2})(?:[:.](\d{2}))?(?::\d{2})?\s*([ap])?\.?m?", s)
    if not m:
        return None
    h, mi = int(m[1]), int(m[2] or 0)
    if m[3]:
        h = h % 12 + (12 if m[3] == "p" else 0)
    return h * 60 + mi


def hhmm(m):
    return "--:--" if m is None else f"{int(m) // 60:02d}:{int(m) % 60:02d}"


def hungarian(cost):
    """Min-cost assignment for rows <= columns. Returns the column of each row."""
    n, m = len(cost), len(cost[0]) if cost else 0
    inf = float("inf")
    u, v, p, way = [0] * (n + 1), [0] * (m + 1), [0] * (m + 1), [0] * (m + 1)
    for i in range(1, n + 1):
        p[0], j0 = i, 0
        minv, used = [inf] * (m + 1), [False] * (m + 1)
        while True:
            used[j0] = True
            i0, delta, j1 = p[j0], inf, 0
            for j in range(1, m + 1):
                if not used[j]:
                    cur = cost[i0 - 1][j - 1] - u[i0] - v[j]
                    if cur < minv[j]:
                        minv[j], way[j] = cur, j0
                    if minv[j] < delta:
                        delta, j1 = minv[j], j
            for j in range(m + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while j0:
            p[j0] = p[way[j0]]
            j0 = way[j0]
    out = [None] * n
    for j in range(1, m + 1):
        if p[j]:
            out[p[j] - 1] = j - 1
    return out


def room_fits(need, room):
    """Hard rules from the brief: never smaller than booked; step_free means floor 1."""
    return (SIZE[LAYOUT[room]] >= SIZE.get(need["room_type"], 0)
            and not (need["step_free"] and room // 100 != 1))


def pair_cost(need, room, ready, now):
    """need: room_type, step_free, allowed(set|None), near(set|None), at, deadline, holds."""
    if ready is None or not room_fits(need, room):
        return FORBID
    c = 0
    if need["allowed"] is not None and room not in need["allowed"]:
        c += 20000
    if need["near"] is not None and room not in need["near"]:
        c += 8000
    at = max(need["at"], now)
    if ready > at:
        c += 100 * (ready - at)
        if ready > need["deadline"]:
            c += 100000
    if ready > now:
        c += 10  # a room that is ready now cannot be spoiled by a late checkout
    c += 30 * (SIZE[LAYOUT[room]] - SIZE.get(need["room_type"], 0))
    if room // 100 == 1 and not need["step_free"]:
        c += 25  # keep the step-free floor for people who need it
    if need["holds"] == room:
        c -= 300  # stay with what we already promised
    return c


def make_plan(needs, ready, now):
    """needs: {booking_id: need}; ready: {room: minute it can be used, or None}."""
    ids, rooms = sorted(needs), sorted(ready)
    if not ids:
        return {}
    cost = [[pair_cost(needs[b], r, ready[r], now) + 1000 for r in rooms] + [UNPLACED] * len(ids) for b in ids]
    cols = hungarian(cost)
    return {b: rooms[c] if c < len(rooms) else None for b, c in zip(ids, cols)}
