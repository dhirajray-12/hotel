# Autonomous hotel runner

Python 3.10 or newer. The runner uses the standard library and the supplied hotel API. It runs locally.

## Run a day

1. Start a practice day on the hotel page.
2. From this folder, run the command below and paste your API key at the hidden prompt. If you already provide it securely through the environment, the runner also reads `HOTEL_API_KEY`.
3. Keep the terminal open, especially when the mid-day notice is due. The runner stops when the API reports that the day has finished.

```powershell
python hotel.py --state practice-1.state.json
```

Use a fresh checkpoint filename for each new day. If you stop the program with Ctrl+C to edit it, restart with the **same** checkpoint filename to resume that day. The checkpoint contains the event cursor, queued work and recent hotel data. Run a single instance per day. Use a separate checkpoint for the final run.

Run `python hotel.py --check` to read the API status without sending hotel actions.

```powershell
python hotel.py --state final.state.json
```

Keep API keys, checkpoints, and live control files private. Git ignores the default control file and filenames ending in `.state.json`.

## Handle the mid-day notice

The runner prints each notice in full with its event ID, interpreted actions and any deadline it recognizes. The automatic rules cover explicit room and floor restrictions, evacuations, cleaning and repair orders. Read the original notice to check that the actions cover what it asks for. An evacuation order may specify a destination that requires an exact room choice.

Edit `hotel-control.json` in the working directory while the program runs. This example replaces notice `123` with a precise move, blocks three rooms, and temporarily limits cleaning to one worker. Replace the IDs and values with the actual instructions.

```json
{
  "ignore_notices": ["123"],
  "block": [301, 302, 303],
  "move": [{"booking_id": "B-42", "room": 202}],
  "cleaners": 1
}
```

| Setting | Effect |
| --- | --- |
| `ignore_notices` | Suppress automatic actions for the listed notice event IDs. |
| `block`, `unblock` | Add or release rooms from assignment restrictions. An evacuation keeps its source rooms blocked. |
| `evacuate` | Relocate guests from the listed rooms when suitable alternatives are available. |
| `move` | Give a specific suitable, clean and free room to a waiting or staying guest. |
| `clean`, `repair` | Prioritize the listed rooms for the respective service. The runner tracks each manual order once per room per day. |
| `no_clean`, `no_repair` | Prevent new dispatches to the listed rooms. |
| `cleaners`, `repair_people` | Set concurrent staffing to 0–2 cleaners and 0–1 repair people. |

All fields are optional. Remove temporary settings after their restriction expires. The runner validates the room for a move and keeps retrying if it is unavailable. You can stop the runner and keep the checkpoint if a notice requires an API action outside those controls.

## Explain your run

- The runner saves the event cursor after each page. It reads all pages of the hourly booking report, then gives newer booking events precedence. The live room list determines whether a room is occupied, clean or has a cleaner inside.
- Assignments first rule out undersized rooms, rooms above floor 1 for step-free guests, and unavailable rooms. When a guest says they need a bigger bed, the runner uses the next room category as the minimum. The API reports room categories without bed configurations. The runner matches waiting guests against eligible rooms and also considers nearby scheduled arrivals.
- Message rules can attach multiple topics. Safety messages are due first. Only safety and refund requests are escalated. A refund reply goes to manager review without promising payment. Room faults join the maintenance queue, which is limited to one active job.
- The runner handles dirty rooms by deadline with at most two active cleaners. It checks occupancy before dispatching a cleaner.
- The runner uses phrase matching for comments, messages and notices. It estimates preferences such as quiet or nearby rooms from floor and room numbers. Novel wording and unusual notices may need human interpretation.

## Verify locally

```powershell
python -m unittest -v
```

The tests run against a simulated API. The full-day test advances a virtual clock through a 60-minute final-length run and exercises the real command-line entry point, request pacing, rate limits, response failures, and an inspection notice.
