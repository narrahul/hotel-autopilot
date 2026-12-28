# Hotel Autopilot

A program that runs a 20-room hotel for a day by itself. It gives arriving guests suitable rooms, keeps
rooms clean, answers messages, sends repairs, and reacts to emergencies written in plain English.

## The problem it solves

A small hotel's front desk juggles room allocation, housekeeping, maintenance and guest messages at once.
Mistakes are expensive: a guest with no clean room leaves, an ignored safety message can hurt someone, and
a careless reply can promise money. The autopilot does the routine work and passes money and safety
matters to a human manager.

## How it works

```
hotel API --> client.py --> main.py (state, priorities, actions) --> hotel API
                              |                 |
                         planner.py          brain.py
                      (which room for      (AI reads comments,  
                       which guest)         messages and notices)
```

- **Code decides, AI reads.** An AI model turns free text into structured facts ("floor 1 only", "send repair",
  "rooms 101-401 closed"). Ordinary, testable code makes every decision and enforces the rules.
- **Best plan for everyone at once.** Rooms are matched to all known arrivals with the Hungarian algorithm,
  re-planned about once a second. It weighs size, step-free access, guest wishes, cleaning time and upgrades.
- **Clean first where it matters.** Cleaners go to notice rooms, then rooms needed soonest.
- **Safety and money.** Dangerous problems jump the repair queue. Refund and safety messages are always
  escalated, and replies that promise money are blocked in code.
- **Built for an unreliable system.** It handles rate limits, random 503s, timeouts, duplicate and late events,
  mixed time formats and hour-old reports. Newer facts are never overwritten by older ones.
- **Fallbacks.** Keyword rules answer guests if the AI is slow or down. State is saved so a crash can resume
  mid-day. An optional `overrides.json` lets a person step in while it runs.

## Tech

- Python 3 standard library only: nothing to install.
- An AI language model, called through a command-line tool: understands indirect wording and many languages.

## Run it

1. Install and log in to a command-line AI tool that reads a prompt on stdin and prints the answer.
2. Copy `.env.example` to `.env`, then add your hotel key and the AI command.
3. `python main.py --fresh`. Leave out `--fresh` to resume after a crash.
4. Tests: `python test_autopilot.py`

Logs of every request and decision are written to `logs/`.
