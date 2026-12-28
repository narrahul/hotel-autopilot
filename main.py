"""Hotel autopilot: watches the hotel system and runs the day by itself.
   python main.py            run a day (safe to restart in the middle)
   python main.py --fresh    ignore saved state from an earlier run
overrides.json (optional) is re-read while running; same fields as read_notice() returns."""
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import brain
from client import Client
from planner import LAYOUT, SIZE, hhmm, make_plan, parse_time, room_fits

HERE = Path(__file__).parent
LOGS = HERE / "logs"
STATE = LOGS / "state.json"
OVERRIDES = HERE / "overrides.json"
CLEAN_MIN, REPAIR_MIN, WAIT_MIN, PREASSIGN_MIN = 30, 45, 30, 90
RANK = {"expected": 0, "arrived": 1, "in_house": 1}  # anything else (checked_out, cancelled, ...) is final
FIELDS = ("guest", "room_type", "children", "step_free", "nights", "comment", "arrival_time", "checkout_due")


class Autopilot:
    def __init__(self, fresh):
        LOGS.mkdir(exist_ok=True)
        self.api = Client(LOGS / f"run-{time.strftime('%Y%m%d-%H%M%S')}.jsonl")
        self.out = open(LOGS / "autopilot.log", "a", encoding="utf-8")
        self.fresh = fresh
        self.lock = threading.RLock()
        self.pool = ThreadPoolExecutor(12)
        self.now = 360
        self.cursor = 0
        self.seen = set()
        self.bookings = {}        # id -> fields, plus _ts (when each field was true)
        self.rooms = {}
        self.assigned = {}        # booking -> room we put them in (kept until they leave)
        self.assigned_at = {}
        self.arrived = {}         # booking -> minute of arrival
        self.housed = set()       # bookings that have been in a room
        self.constraints = {}     # (booking, text) -> {"allowed_rooms", "near"}
        self.reading = set()
        self.messages = {}        # id -> {...}
        self.replied = set()
        self.repairs = []         # {"room","since","safety","state","ready"}
        self.dirty_since = {}
        self.notices = {}         # event id -> parsed duties
        self.duties = []
        self.report_hour = -1
        self.report_time = -1
        self.plan = {}
        self.warned = set()
        self.override_mtime = None
        self.repair_busy_until = 0
        self.cleaner_busy_until = 0

    def log(self, *a):
        line = f"[{hhmm(self.now)}] " + " ".join(str(x) for x in a)
        with self.lock:
            print(line, flush=True)
            self.out.write(line + "\n")
            self.out.flush()

    def once(self, key, *a):
        if key not in self.warned:
            self.warned.add(key)
            self.log(*a)

    # ---------- reading the hotel ----------
    def tick_time(self, data):
        t = parse_time(data.get("hotel_time")) if data else None
        if t is not None:
            self.now = max(self.now, t)

    def merge(self, bid, data, ts, source):
        """Old news never overwrites newer news, whatever order it is delivered in."""
        b = self.bookings.setdefault(bid, {"booking_id": bid, "room_type": "single", "step_free": False, "comment": "",
                                           "status": "expected", "children": 0, "_ts": {}})
        for f in FIELDS:
            if f in data and ts >= b["_ts"].get(f, -1):
                if source == "changed" and b.get(f) != data[f]:
                    self.log(f"CHANGE {bid} {f}: {b.get(f)} -> {data[f]}")
                b[f] = data[f]
                b["_ts"][f] = ts
        new = data.get("status")
        if new and RANK.get(new, 9) > RANK.get(b["status"], 9):
            b["status"] = new
        room = data.get("room")
        if source == "report" and room and ts > self.assigned_at.get(bid, -1):
            self.assigned[bid], self.assigned_at[bid] = int(room), ts

    def read_report(self):
        hour = self.now // 60
        if hour == self.report_hour:
            return
        page, pages, stamp = 1, 1, None
        while page <= pages:
            d = self.api.get(f"/bookings?page={page}")
            if d is None:
                return  # try again next round
            pages = int(d.get("pages") or 1)
            stamp = parse_time(d.get("report_time"))
            for b in d.get("bookings", []):
                self.merge(b["booking_id"], b, stamp if stamp is not None else self.now - 60, "report")
            page += 1
        self.report_time = stamp
        self.report_hour = hour if stamp is None or stamp // 60 >= hour else -1

    def read_events(self):
        while True:
            d = self.api.get(f"/events?after={self.cursor}")
            if d is None:
                return
            self.tick_time(d)
            events = d.get("events", [])
            for e in events:
                if e["event_id"] in self.seen:
                    continue
                self.seen.add(e["event_id"])
                try:
                    self.on_event(e)
                except Exception as x:
                    self.log("!! could not handle event", e, repr(x))
            moved = d.get("next", self.cursor) != self.cursor
            self.cursor = d.get("next", self.cursor)
            if len(events) < 50 or not moved:
                return

    def on_event(self, e):
        kind, data, ts = e["type"], e.get("data") or {}, parse_time(e.get("occurred_at"))
        ts = self.now if ts is None else ts
        bid = data.get("booking_id")
        if kind != "message.received":
            self.log("EVENT", kind, hhmm(ts), json.dumps(data))
        if kind == "booking.created":
            self.merge(bid, data, ts, "created")
        elif kind == "booking.changed":
            flat = {k: v for k, v in data.items() if k != "booking_id"}
            for v in list(flat.values()):
                if isinstance(v, dict):
                    flat.update(v)
            if flat.get("field"):
                flat[flat["field"]] = flat.get("to", flat.get("new", flat.get("value")))
            flat = {k: (v.get("to", v.get("new")) if isinstance(v, dict) else v) for k, v in flat.items()}
            self.merge(bid, {k: v for k, v in flat.items() if k in FIELDS or k == "status"}, ts, "changed")
        elif kind == "booking.cancelled":
            self.merge(bid, {"status": "cancelled"}, ts, "cancelled")
        elif kind == "guest.arrived":
            self.merge(bid, {"status": "in_house"}, ts, "arrived")
            self.arrived[bid] = ts
        elif kind == "guest.checked_out":
            self.merge(bid, {"status": "checked_out"}, ts, "out")
            if data.get("room"):
                self.dirty_since.setdefault(int(data["room"]), ts)
        elif kind == "repair.finished":
            for r in self.repairs:
                if r["room"] == data.get("room") and r["state"] == "started":
                    r["state"] = "done"
        elif kind == "message.received":
            m = {"id": data["message_id"], "booking": bid, "text": data.get("text", ""), "at": ts}
            if m["id"] not in self.messages:
                self.messages[m["id"]] = m
                self.log("MESSAGE", m["id"], bid, repr(m["text"]))
                if m["id"] not in self.replied:
                    self.pool.submit(self.guard, self.handle_message, m)
        elif kind == "notice":
            if e["event_id"] not in self.notices:
                self.log("=" * 20, "NOTICE", data.get("text"), "=" * 20)
                self.pool.submit(self.guard, self.handle_notice, e["event_id"], data.get("text", ""))
        elif kind != "cleaning.finished":
            self.log("!! unknown event", kind)

    def read_rooms(self):
        d = self.api.get("/rooms")
        if d is None:
            return False
        self.tick_time(d)
        with self.lock:
            self.rooms = {int(r["room"]): r for r in d["rooms"]}
            for n, r in self.rooms.items():
                if r["occupied_by"]:
                    self.housed.add(r["occupied_by"])
                    self.assigned[r["occupied_by"]] = n
                if r["clean"] or r["occupied_by"]:
                    self.dirty_since.pop(n, None)
                else:
                    self.dirty_since.setdefault(n, self.now)
        return True

    def room_of(self, bid):
        return next((n for n, r in self.rooms.items() if r["occupied_by"] == bid), None)

    # ---------- reading text ----------
    def guard(self, fn, *a):
        try:
            fn(*a)
        except Exception as x:
            self.log("!! error in", fn.__name__, repr(x))

    def brief(self, b):
        return {k: b.get(k) for k in ("booking_id", "guest", "room_type", "children", "step_free", "status", "comment",
                                      "arrival_time", "checkout_due") if b.get(k) not in (None, "")} | \
            {"room": self.room_of(b["booking_id"]) or self.assigned.get(b["booking_id"])}

    def roster(self, active_only=True):
        with self.lock:
            return [self.brief(b) for b in self.bookings.values() if not active_only or b["status"] in RANK]

    def read_comments(self):
        for b in list(self.bookings.values()):
            text = (b.get("comment") or "").strip()
            key = (b["booking_id"], text)
            if text and b["status"] in RANK and key not in self.constraints and key not in self.reading:
                self.reading.add(key)
                self.pool.submit(self.guard, self.handle_comment, b, key)

    def handle_comment(self, b, key):
        brief = {k: v for k, v in self.brief(b).items() if k != "comment"}
        roster = self.roster()
        c = brain.read_comment(key[1], brief, roster) or brain.read_comment(key[1], brief, roster)
        src = "AI" if c else "rules"
        c = c or brain.rules_comment(key[1], b)
        self.constraints[key] = c
        self.log("COMMENT", key[0], repr(key[1]), "->", c["allowed_rooms"], c["near"] or "", f"({src})")

    def handle_message(self, m):
        b = self.bookings.get(m["booking"], {"booking_id": m["booking"], "status": "unknown"})
        room = self.room_of(m["booking"])
        danger = brain.looks_dangerous(m["text"])
        box = {}

        def think():
            earlier = [x["text"] for x in list(self.messages.values()) if x["booking"] == m["booking"] and x["id"] != m["id"]]
            for _ in range(2):
                box["d"] = brain.read_message(m["text"], self.brief(b), room, earlier, self.roster(), hhmm(self.now))
                if box["d"]:
                    return
        t = threading.Thread(target=think, daemon=True)
        t.start()
        # The latest moment the AI may answer before the keyword rules do; a late-delivered message still gets a little time.
        limit = max(m["at"] + (17 if danger else 70), self.now + 12)
        while t.is_alive() and self.now < limit:
            t.join(0.2)
        d = box.get("d")
        src = "AI" if d else "rules"
        d = d or brain.finish_message(brain.rules_message(m["text"], room), m["text"], room)
        if d["repair_room"]:
            self.want_repair(d["repair_room"], m["at"], "safety" in d["topics"])
        if b["status"] == "expected" and (d["allowed_rooms"] or d["near"]):
            self.constraints[(m["booking"], "message " + m["id"])] = {k: d[k] for k in ("allowed_rooms", "near")}
        body = {"message_id": m["id"], "text": d["reply"], "topics": d["topics"], "escalate": d["escalate"]}
        while m["id"] not in self.replied:
            status, ans, _ = self.api.post("/reply", body)
            if status in (200, 409):
                self.replied.add(m["id"])
            elif 400 <= status < 500 and status != 429:
                self.log("!! reply refused", m["id"], status, ans)
                break
        self.log("REPLY", m["id"], d["topics"], "escalate" if d["escalate"] else "", f"repair {d['repair_room']}" if d["repair_room"] else "",
                 f"({src}, {self.now - m['at']} min)", repr(d["reply"]))

    def want_repair(self, room, since, safety):
        with self.lock:
            for r in self.repairs:
                # A visit that has not begun yet (or began after this message) also covers this problem.
                if r["room"] == room and (r["state"] == "waiting" or r.get("begun", 0) >= since):
                    r["safety"] = r["safety"] or safety
                    return
            self.repairs.append({"room": room, "since": since, "safety": safety, "state": "waiting", "ready": 0})

    def handle_notice(self, eid, text):
        with self.lock:
            state = {"rooms": [{k: r[k] for k in ("room", "occupied_by", "clean")} for r in self.rooms.values()],
                     "bookings": self.roster()}
        d = brain.read_notice(text, hhmm(self.now), state) or brain.read_notice(text, hhmm(self.now), state)
        if not d:
            self.log("!! NOTICE NOT UNDERSTOOD - handle by hand with overrides.json:", text)
            return
        self.note_origins(d)
        self.notices[eid] = d
        self.log("NOTICE PLAN", json.dumps(d))
        if d.get("not_automatic"):
            self.log("!! NEEDS A HUMAN:", d["not_automatic"])
        self.apply_duties()

    def note_origins(self, d):
        """Remember where guests were when told to move, so each is moved once, not again and again."""
        d["origins"] = {x["booking_id"]: self.room_of(x["booking_id"]) for x in d.get("booking_rules") or [] if x.get("must_move")}

    def read_overrides(self):
        m = OVERRIDES.stat().st_mtime if OVERRIDES.exists() else None
        if m != self.override_mtime:
            self.override_mtime = m
            try:
                self.manual = json.loads(OVERRIDES.read_text(encoding="utf-8")) if m else None
                if self.manual:
                    self.note_origins(self.manual)
                self.log("OVERRIDES loaded", json.dumps(self.manual))
            except ValueError as x:
                self.log("!! overrides.json is not valid JSON", x)
                self.override_mtime = None
                return
            self.apply_duties()

    def apply_duties(self):
        manual = getattr(self, "manual", None)
        # A manual override with "replace": true replaces what the AI understood from notices.
        duties = [] if manual and manual.get("replace") else list(self.notices.values())
        self.duties = duties + ([manual] if manual else [])
        for d in self.duties:
            for room in d.get("repairs") or []:
                key = ("repair", int(room), str(d.get("summary")))
                if key not in self.warned:
                    self.warned.add(key)
                    self.want_repair(int(room), self.now, True)

    # ---------- deciding ----------
    def closed_until(self, room):
        """None if open, else the minute the room can be used again (9999 = not today)."""
        end = None
        for d in self.duties:
            spans = [(c, [c.get("room")]) for c in d.get("close_rooms") or []] + [(c, c.get("rooms") or []) for c in d.get("keep_free") or []]
            for c, rooms in spans:
                if room in [int(x) for x in rooms if x]:
                    u = parse_time(c.get("until"))
                    u = 9999 if u is None else u
                    if u > self.now:
                        end = max(end or 0, u)
        return end

    def must_leave(self, bid, room):
        due = parse_time(self.bookings[bid].get("checkout_due"))
        for d in self.duties:
            by = parse_time(d.get("deadline"))
            if due and by and max(due, self.now) + CLEAN_MIN + 15 <= by:
                continue  # leaving by themselves in good time: no need to disturb them
            for c in d.get("close_rooms") or []:
                u = parse_time(c.get("until"))
                if int(c.get("room") or 0) == room and c.get("vacate") and (u is None or u > self.now):
                    return True
            if (d.get("origins") or {}).get(bid) == room:
                return True
        return False

    def rules(self, bid):
        return [x for d in self.duties for x in d.get("booking_rules") or [] if x.get("booking_id") == bid]

    def need(self, b):
        bid = b["booking_id"]
        kind, step, at = b["room_type"], bool(b["step_free"]), parse_time(b.get("arrival_time")) or self.now
        allowed, near = None, None
        texts = [c for k, c in list(self.constraints.items()) if k[0] == bid and (k[1].startswith("message ") or k[1] == (b.get("comment") or "").strip())]
        extra = self.rules(bid)
        for c in texts + extra:
            if c.get("allowed_rooms"):
                s = {int(r) for r in c["allowed_rooms"]}
                allowed = s if allowed is None else (allowed & s or s)
            n = c.get("near")
            if n:
                r = self.room_of(n["booking_id"]) or self.assigned.get(n["booking_id"]) or self.plan.get(n["booking_id"])
                if r and n["booking_id"] != bid:
                    near = {x for x in LAYOUT if x != r and x // 100 == r // 100 and (n.get("how") != "next_door" or abs(x - r) == 1)}
        for x in extra:
            if x.get("room_type") in SIZE and SIZE[x["room_type"]] > SIZE.get(kind, 0):
                kind = x["room_type"]
            step = step or bool(x.get("step_free"))
            at = parse_time(x.get("arrival_time")) or at
        if bid in self.arrived:
            at = self.arrived[bid]
        return {"room_type": kind, "step_free": step, "allowed": allowed, "near": near, "at": at,
                "deadline": at + WAIT_MIN - 2, "holds": self.assigned.get(bid)}

    def think(self):
        needs, movers = {}, {}
        for bid, b in list(self.bookings.items()):
            room = self.room_of(bid)
            if b["status"] not in RANK or any(x.get("cancelled") for x in self.rules(bid)):
                continue
            if room:
                if self.must_leave(bid, room):
                    n = self.need(b)
                    needs[bid] = {**n, "at": self.now, "deadline": self.now + 120, "holds": None}
                    movers[bid] = room
            elif b["status"] == "expected" or (bid in self.arrived and bid not in self.housed):
                if bid in self.arrived and self.now - self.arrived[bid] > WAIT_MIN + 3:
                    self.once(("gone", bid), "!! guest waited too long and left:", bid)
                    continue
                needs[bid] = self.need(b)
        ready = {}
        queue = sorted((n for n, r in self.rooms.items() if not r["clean"] and not r["occupied_by"] and not r["cleaner_inside"]),
                       key=lambda n: self.dirty_since.get(n, 0))
        for n, r in self.rooms.items():
            occ = r["occupied_by"]
            if occ:
                due = parse_time(self.bookings.get(occ, {}).get("checkout_due"))
                t = None if due is None else max(due, self.now) + CLEAN_MIN + 15
            elif r["clean"] and not r["cleaner_inside"]:
                t = self.now
            elif r["cleaner_inside"]:
                t = self.now + CLEAN_MIN // 2
            else:
                t = self.now + CLEAN_MIN * (1 + queue.index(n) // 4)
            shut = self.closed_until(n)
            if shut is not None and t is not None:
                t = None if shut >= 9999 else max(t, shut)
            ready[n] = t
        # An unplaced booking is impossible to serve; a movers' own room is not a choice for them.
        plan = make_plan(needs, ready, self.now)
        for bid, r in plan.items():
            if r != self.plan.get(bid):
                self.log("PLAN", bid, needs[bid]["room_type"], "step-free" if needs[bid]["step_free"] else "",
                         "due", hhmm(needs[bid]["at"]), "-> room", r)
            if r is None:
                self.once(("noroom", bid), "!! no suitable room found for", bid, needs[bid])
        self.plan = plan
        return needs, movers

    # ---------- acting ----------
    def act(self, needs, movers):
        # 1. Rooms for guests, the most urgent first.
        for bid, room in sorted(self.plan.items(), key=lambda x: needs[x[0]]["at"]):
            r = self.rooms.get(room)
            if not r or r["occupied_by"] or not r["clean"] or r["cleaner_inside"] or self.closed_until(room):
                continue
            n, b = needs[bid], self.bookings[bid]
            here = bid in self.arrived or bid in movers
            text = (b.get("comment") or "").strip()
            if not here:
                if self.assigned.get(bid) == room or n["at"] - self.now > PREASSIGN_MIN:
                    continue
                if text and (bid, text) not in self.constraints:
                    continue  # still reading the comment
            if not room_fits(n, room):
                continue
            status, ans, _ = self.api.post("/assign", {"booking_id": bid, "room": room})
            self.tick_time(ans)
            if status == 200:
                self.assigned[bid], self.assigned_at[bid] = room, self.now
                r["occupied_by"] = bid if here else None
                if bid in movers:
                    old = self.rooms.get(movers[bid])
                    self.dirty_since[movers[bid]] = self.now
                    if old:
                        old["occupied_by"], old["clean"] = None, False
                self.log("MOVED" if bid in movers else "ROOM GIVEN" if here else "RESERVED", bid, b.get("guest"), "-> room", room,
                         f"(was {movers[bid]})" if bid in movers else "")
            else:
                self.log("!! assign failed", bid, room, status, ans)

        # 2. Cleaning: inspection/notice rooms, then rooms the plan needs soonest, then oldest.
        if self.now >= self.cleaner_busy_until:
            first = {int(x) for d in self.duties for x in d.get("clean") or []}
            soon = {r: needs[b]["at"] for b, r in self.plan.items() if r}
            dirty = [n for n, r in self.rooms.items() if not r["clean"] and not r["occupied_by"] and not r["cleaner_inside"]]
            dirty.sort(key=lambda n: (n not in first, self.dirty_since.get(n, 0) > self.now - 150, soon.get(n, 9999) > self.now + 120,
                                      soon.get(n, 9999), self.dirty_since.get(n, 0)))
            inside = sum(1 for r in self.rooms.values() if r["cleaner_inside"])
            limit = min([2] + [int(d["cleaners"]) for d in self.duties if d.get("cleaners") is not None])
            for n in dirty[:max(0, limit - inside)]:
                status, ans, unsure = self.api.post("/clean", {"room": n})
                self.tick_time(ans)
                if status == 200 or (status == 409 and "already" in str(ans)):
                    self.rooms[n]["cleaner_inside"] = True
                    self.log("CLEANING", n, "ready", ans.get("ready_at", "?"))
                elif status == 409 and "No cleaner" in str(ans):
                    self.cleaner_busy_until = parse_time(str(ans["error"]).split("until")[-1]) or self.now + 3
                    break
                else:
                    self.log("!! clean failed", n, status, ans)

        # 3. The single repair person: danger first, then the longest waiting.
        for r in self.repairs:
            if r["state"] == "started" and r.get("assumed") and self.now > r["ready"] + 20:
                r["state"] = "waiting"
        waiting = sorted((r for r in self.repairs if r["state"] == "waiting"), key=lambda r: (not r["safety"], r["since"]))
        if waiting and self.now >= self.repair_busy_until:
            r = waiting[0]
            status, ans, unsure = self.api.post("/repair", {"room": r["room"]})
            self.tick_time(ans)
            until = parse_time(ans.get("ready_at") or (str(ans.get("error")).split("until")[-1] if "until" in str(ans) else None))
            if status == 200 or (status == 409 and unsure and until and until >= self.now + REPAIR_MIN - 12):
                r.update(state="started", begun=self.now, ready=until or self.now + REPAIR_MIN, assumed=status != 200)
                self.repair_busy_until = r["ready"]
                self.log("REPAIR", r["room"], "done at", hhmm(r["ready"]))
            elif status == 409 and until:
                self.repair_busy_until = until
            else:
                self.log("!! repair failed", r["room"], status, ans)

    # ---------- surviving a restart ----------
    def save(self):
        with self.lock:
            d = {"wall": time.time(), "now": self.now, "replied": sorted(self.replied), "repairs": self.repairs,
                 "assigned": self.assigned, "assigned_at": self.assigned_at, "arrived": self.arrived, "housed": sorted(self.housed),
                 "constraints": [[*k, v] for k, v in self.constraints.items()], "notices": self.notices,
                 "warned": [list(k) for k in self.warned if k[0] == "repair"]}
            text = json.dumps(d)
        tmp = STATE.with_suffix(".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(STATE)

    def load(self):
        if self.fresh or not STATE.exists():
            return
        d = json.loads(STATE.read_text(encoding="utf-8"))
        # Same day only: hotel clock has moved on, and not longer ago than a day can last.
        if time.time() - d["wall"] > 900 or d["now"] > self.now or self.now < 365:
            return
        self.replied, self.repairs = set(d["replied"]), d["repairs"]
        self.assigned, self.assigned_at, self.arrived = d["assigned"], d["assigned_at"], d["arrived"]
        self.housed = set(d["housed"])
        self.constraints = {(a, b): c for a, b, c in d["constraints"]}
        self.notices = d["notices"]
        self.warned = {tuple(k) for k in d["warned"]}
        self.apply_duties()
        self.log("Continuing the day after a restart")

    # ---------- main loop ----------
    def run(self):
        print("Waiting for a hotel day to be running ...", flush=True)
        while True:
            status, d, _ = self.api.call("GET", "/status")
            if status == 200 and not d.get("finished"):
                break
            self.once(("wait", status), "status", status, d)
            time.sleep(2)
        self.now = parse_time(d["hotel_time"])
        self.load()
        self.log("Day is running:", d)
        self.read_rooms()
        self.read_report()
        beat = -1
        while True:
            t = time.time()
            try:
                ev, rm = self.pool.submit(self.read_events), self.pool.submit(self.read_rooms)
                ev.result()
                fresh_rooms = rm.result()
                self.read_report()
                self.read_overrides()
                self.read_comments()
                if fresh_rooms and self.bookings:
                    self.act(*self.think())
                self.save()
            except Exception as x:
                self.log("!! loop error", repr(x))
            if self.now // 60 != beat:
                beat = self.now // 60
                occ = sum(1 for r in self.rooms.values() if r["occupied_by"])
                dirty = [n for n, r in self.rooms.items() if not r["clean"] and not r["occupied_by"]]
                self.log(f"-- {occ}/20 occupied, dirty {dirty}, unanswered {len(set(self.messages) - self.replied)}, "
                         f"repairs waiting {[r['room'] for r in self.repairs if r['state'] == 'waiting']}")
                if self.now >= 21 * 60 + 30 or not fresh_rooms:
                    s, d, _ = self.api.call("GET", "/status")
                    if s == 200 and d.get("finished"):
                        break
            if self.now >= 1315:
                s, d, _ = self.api.call("GET", "/status")
                if s == 200 and d.get("finished"):
                    break
            time.sleep(max(0, 0.7 - (time.time() - t)))
        self.log("The hotel day is finished.")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    pilot = Autopilot("--fresh" in sys.argv)
    pilot.run()
    import os
    os._exit(0)
