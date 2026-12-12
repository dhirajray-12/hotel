"""Room, message and notice policies for the hotel simulation."""

import re


ROOMS = frozenset(range(101, 106)) | frozenset(range(201, 206)) | frozenset(
    range(301, 306)
) | frozenset(range(401, 406))
CAPACITY = {"single": 1, "double": 2, "family": 3}
FLOORS = {
    "1": 1, "1st": 1, "first": 1, "one": 1, "ground": 1, "lowest": 1,
    "2": 2, "2nd": 2, "second": 2, "two": 2,
    "3": 3, "3rd": 3, "third": 3, "three": 3,
    "4": 4, "4th": 4, "fourth": 4, "four": 4, "top": 4, "highest": 4,
}
FLOOR_WORD = "(?:" + "|".join(sorted(FLOORS, key=len, reverse=True)) + ")"
FLOOR_PATTERN = re.compile(
    rf"\b(?:floor\s+(?P<after>{FLOOR_WORD})|(?P<before>{FLOOR_WORD})\s+floor)\b",
    re.I,
)
ROOM_PATTERN = re.compile(r"\b[1-4]0[1-5]\b")
ROOM_RANGE = re.compile(r"\b([1-4]0[1-5])\s*(?:[-–—]|through)\s*([1-4]0[1-5])\b")
FLOOR_LIST = re.compile(rf"\bfloors\s+({FLOOR_WORD}(?:\s*(?:,|and|&)\s*{FLOOR_WORD})+)\b", re.I)
STEP_FREE = re.compile(
    r"\b(?:step[- ]free|no stairs|(?:avoid|struggle with) (?:the )?stairs|"
    r"stairs (?:are (?:a problem|not an option|off limits)|aren['’]t an option)|"
    r"(?:can['’]t|cannot|can not|unable to) (?:use|manage|climb|take|handle|do|go up|go down) "
    r"(?:even )?(?:(?:a single|one|any|the) )?(?:steps?|stairs?)|"
    r"wheelchair|"
    r"limited mobility|accessible room|mobility scooter|walker|walking frame)\b"
)
LOW_FLOOR = re.compile(
    r"\b(?:ground level|street level|main level|downstairs|lower floors?|low floor|"
    r"close to (?:the )?(?:ground|reception|entrance|lobby))\b"
)
HIGH_FLOOR = re.compile(r"\b(?:upper floors?|higher floors?|high floors?|as high up as possible)\b")
NEARBY = re.compile(
    r"\b(?:near|next door to|next to|adjacent to|close to|same (?:floor|level)|"
    r"across from|together|adjoining|connecting)\b"
)
LARGER_ROOM_OR_BED = re.compile(
    r"\b(?:(?:bigger|larger|wider|more spacious)\s+(?:bed|room)|"
    r"(?:extra|additional|second)\s+bed|(?:two|2)\s+(?:separate\s+)?beds)\b"
)
TWO_GUESTS = re.compile(
    r"\b(?:two adults (?:will be |are )?(?:staying|sharing)|"
    r"(?:there (?:will be|are) two of us|two of us (?:will be |are )?(?:staying|sharing))|"
    r"(?:one more|another|an extra|an additional)\s+(?:guest|adult|person)\s+"
    r"(?:is joining|will (?:be staying|join|stay)))\b"
)
ADDED_TRAVEL_COMPANION = re.compile(
    r"\b(?:booked|reserved) (?:it )?for (?:one|1|just me|myself)\b[^.!?]{0,40}"
    r"\b(?:my|our) (?:partner|spouse|husband|wife|boyfriend|girlfriend|friend|sister|brother)\s+"
    r"(?:got (?:the |those )?days off too|can (?:come|join)(?: (?:me|us))? too|"
    r"is (?:coming with (?:me|us)|joining (?:me|us)))\b"
)
SEPARATE_ROOM = re.compile(r"\b(?:separate room|(?:their|his|her) own room|staying (?:elsewhere|separately))\b")


def floor_references(text):
    return [
        (match, FLOORS[(match["after"] or match["before"]).lower()])
        for match in FLOOR_PATTERN.finditer(text)
    ]


def notice_rooms(text):
    rooms = {int(value) for value in ROOM_PATTERN.findall(text)}
    for first, last in ROOM_RANGE.findall(text):
        rooms.update(room for room in ROOMS if int(first) <= room <= int(last))
    floors = {floor for _, floor in floor_references(text)}
    for references in FLOOR_LIST.findall(text):
        floors.update(FLOORS[value] for value in re.findall(FLOOR_WORD, references.lower()))
    rooms.update(room for room in ROOMS if room // 100 in floors)
    return rooms


def flag(value):
    return value is True or str(value).lower() in {"true", "yes", "1"}


def room_rank(booking, room, other_bookings):
    """Return None for an unsuitable room, or a lower rank for a better fit."""
    number = int(room["room"])
    floor = int(room.get("floor") or number // 100)
    booked = CAPACITY.get(str(booking.get("room_type")).lower())
    actual = CAPACITY.get(str(room.get("type")).lower())
    if booked is None or actual is None or actual < booked:
        return None

    comment = str(booking.get("comment") or "").lower()
    access = flag(booking.get("step_free")) or bool(STEP_FREE.search(comment))
    if access and floor != 1:
        return None
    comment = re.sub(r"[-–—](?=floors?\b)", " ", comment)

    penalty = 0
    sharing = TWO_GUESTS.search(comment) or (
        ADDED_TRAVEL_COMPANION.search(comment) and not SEPARATE_ROOM.search(comment)
    )
    if sharing and actual < CAPACITY["double"]:
        return None

    larger = LARGER_ROOM_OR_BED.search(comment)
    if larger:
        before = re.split(r"[.!?;]", comment[:larger.start()])[-1]
        after = re.split(r"[.!?;]", comment[larger.end():], maxsplit=1)[0]
        desired = min(booked + 1, CAPACITY["family"])
        declined = re.search(r"\b(?:no need for|don['’]t need|do not need)\b", before)
        optional = re.search(r"\b(?:if possible|if available|optional)\b", before + " " + after)
        required = re.search(r"\b(?:need|require|must have|have to have)\b", before)
        if actual < desired and not declined:
            if required and not optional:
                return None
            penalty += 15

    room_type_request = re.search(
        r"\b(?:need|require|must (?:have|have a|be in)|would (?:like|prefer)|prefer|"
        r"please (?:give us|give me|reserve))\s+(?:a |the )?(single|double|family)\s+room\b",
        comment,
    )
    if room_type_request:
        requested_type = CAPACITY[room_type_request[1]]
        if actual != requested_type:
            if actual < requested_type and re.match(r"need|require|must", room_type_request[0]):
                return None
            penalty += 15
    floors = floor_references(comment)
    wanted_floors = set()
    required_floors = set()
    for match, requested in floors:
        prefix = comment[max(0, match.start() - 38):match.start()]
        suffix = comment[match.end():match.end() + 24]
        if re.search(r"(?:no higher than|not above|at most|up to|at or below)\s+(?:the\s+)?$", prefix) or re.match(
            r"\s*(?:or|and) (?:anywhere )?(?:below|lower|down)\b", suffix
        ):
            wanted_floors.update(range(1, requested + 1))
        elif re.search(r"(?:no lower than|not below|at least|at or above)\s+(?:the\s+)?$", prefix) or re.match(
            r"\s*(?:or|and) (?:anywhere )?(?:above|higher|up)\b", suffix
        ):
            wanted_floors.update(range(requested, 5))
        elif re.search(r"(?:avoid|away from|anything but|other than|off|not on|no)\s+(?:the\s+)?$", prefix):
            if floor == requested:
                return None
        else:
            wanted_floors.add(requested)
            if re.search(r"\b(?:must (?:be|stay)|need(?:s)? to (?:be|stay)|only)\b[^,.;!?]{0,18}$",
                         prefix):
                required_floors.add(requested)
    if required_floors and floor not in required_floors:
        return None
    if wanted_floors and floor not in wanted_floors:
        penalty += 25
    if not floors:
        if LOW_FLOOR.search(comment):
            penalty += 7 * (floor - 1)
        if HIGH_FLOOR.search(comment):
            penalty += 7 * (4 - floor)
    if re.search(r"\b(?:quiet|light sleeper|away from (?:the )?(?:lobby|street|noise))\b", comment):
        penalty += 3 * (4 - floor)
        if re.search(r"\b(?:near|by) (?:the )?(?:stairs|lift|elevator)\b", comment) is None:
            penalty += 2 if number % 100 in {2, 3, 4} else 0

    mentioned = []
    for match in ROOM_PATTERN.finditer(comment):
        prefix = comment[max(0, match.start() - 35):match.start()]
        if not re.search(r"\b(?:flight|train|bus|reservation|booking|reference)\s*#?\s*$", prefix):
            mentioned.append(int(match[0]))
    nearby = NEARBY.search(comment)
    same_floor = bool(re.search(r"\bsame (?:floor|level)\b", comment))
    if mentioned:
        target = mentioned[0]
        if re.search(r"\b(?:avoid|away from|not)\b[^.!?]{0,18}\b(?:room\s+)?[1-4]0[1-5]\b", comment):
            penalty += 12 if number // 100 == target // 100 else 0
            if number == target:
                return None
        elif nearby:
            penalty += proximity(number, target, same_floor)
        elif number not in mentioned:
            penalty += 40
    elif nearby:
        for other in other_bookings:
            if other.get("booking_id") == booking.get("booking_id"):
                continue
            guest = str(other.get("guest") or "").strip().lower()
            surname = guest.split()[-1] if guest else ""
            booking_id = str(other.get("booking_id") or "").lower()
            if other.get("room") and (
                (guest and re.search(rf"\b{re.escape(guest)}\b", comment))
                or (surname and len(surname) > 2 and re.search(rf"\b{re.escape(surname)}\b", comment))
                or (booking_id and re.search(rf"\b{re.escape(booking_id)}\b", comment))
            ):
                penalty += proximity(number, int(other["room"]), same_floor)
                break

    return penalty * 100 + (actual - booked) * 40 + (25 if floor == 1 and not access else 0)


def proximity(room, target, same_floor):
    if room // 100 != target // 100:
        return 22 + abs(room // 100 - target // 100)
    return 0 if same_floor else 3 * abs(room % 100 - target % 100)


REFUND = re.compile(
    r"\b(?:refund\w*|reimburs\w*|compensat\w*|money back|pay (?:me|us) back|"
    r"(?:want|need|request|give us|give me|offer|asking for) (?:a |some )?(?:discount|credit)|"
    r"(?:reverse|waive|remove) (?:the |this |my )?(?:charge|fee|payment)|"
    r"(?:charged|paid|billed) (?:me |us )?(?:twice|extra|in error)|"
    r"should(?:n['’]t| not) (?:have to )?pay)\b"
)
SAFETY = re.compile(
    r"\b(?:sparks?|sparking|smoke|smoking (?:outlet|socket)|fire|burning smell|"
    r"smells? (?:of|like) (?:gas|burning)|gas (?:leak|smell)|carbon monoxide|"
    r"electric(?:al)? shock|electrocut\w*|exposed wir\w*|bare wire\w*|glass (?:on|everywhere|shard\w*)|"
    r"broken glass|shattered|bleed\w*|injur\w*|hurt|unsafe|danger\w*|hazard\w*|"
    r"threat\w*|intruder|stuck (?:inside|in (?:the )?(?:lift|elevator))|"
    r"locked (?:inside|in)|(?:slip|fall|trip) hazard|flood\w*|"
    r"(?:water|wet|slippery) (?:all over |on )?(?:the )?floor|"
    r"(?:window|balcony|door|rail(?:ing)?) [^.!?]{0,30}(?:loose|won['’]t lock|cannot lock|"
    r"doesn['’]t lock|will not lock|broken lock|wobbly)|"
    r"(?:lock|latch) (?:is )?(?:broken|jammed)|"
    r"could (?:fall|slip|trip|cut|burn)|(?:fell|fallen) (?:over|down|off)|"
    r"(?:tripped|slipped) (?:on|over)|"
    r"(?:scald\w*|chok\w*|allergic reaction))\b"
)
FIXTURE = (
    r"(?:air conditioning|air con|a/c|ac|heat(?:er|ing)?|radiator|thermostat|"
    r"shower|tap|faucet|toilet|sink|bath(?:tub)?|drain|pipe|ceiling|"
    r"lights?|lamps?|bulb|socket|outlet|plug|tv|television|remote|fridge|minibar|"
    r"door|lock|latch|handle|window|blind|curtain|rail(?:ing)?|carpet|bed|safe|fan|"
    r"power|electricity|wifi|wi-fi|kettle|hairdryer|smoke alarm|sprinkler)"
)
FAULT = (
    r"(?:brok\w*|bust\w*|damag\w*|crack\w*|malfunction\w*|fault\w*|"
    r"doesn['’]t|don['’]t|won['’]t|can['’]t|cannot|does not|will not|not working|"
    r"stopped|out of order|not (?:turning|flushing|draining|cooling|heating)|"
    r"leak\w*|drip\w*|clog\w*|block\w*|overflow\w*|jam\w*|stuck|loose|wobbly|dead|"
    r"flicker\w*|sparking|buzz\w*|rattl\w*|shak\w*|not lock\w*|missing|"
    r"noisy|making (?:a |an )?(?:noise|sound)|not (?:cold|hot)|"
    r"only (?:runs?|has|gives) cold water|cold water only|keeps beeping)"
)
REPAIR = re.compile(
    rf"\b(?:{FIXTURE}\b[^.!?]{{0,45}}\b{FAULT}|{FAULT}\b[^.!?]{{0,32}}\b{FIXTURE}|"
    r"no (?:hot water|water pressure|power|electricity|hea(?:t|ting)|air conditioning)|"
    r"water (?:is )?(?:coming (?:through|from)|dripping|leaking|pooling|under (?:the )?(?:sink|toilet))|"
    r"room (?:is )?(?:freezing|too cold|too hot)|"
    r"something (?:is )?broken in (?:my|our|the) room)\b"
)
NOISE = re.compile(r"\b(?:noise|noisy|loud|banging|shouting|screaming|bass|party|"
                   r"partying|music|snor\w*|stomping|rattl\w*|buzz\w*|"
                   r"hear (?:the |our |my )?(?:neighbou?rs?|people|traffic))\b")
LATE = re.compile(
    r"\b(?:late (?:arrival|check[ -]?in)|"
    r"(?:arriv\w*|check[ -]?in|getting there|get there|reach\w*)\b[^.!?]{0,45}"
    r"\b(?:late\w*|behind schedule|after (?:\d|midnight|hours)|delayed)|"
    r"(?:flight|train|bus|plane|traffic)\b[^.!?]{0,40}\b(?:delay\w*|cancel\w*|late|stuck)|"
    r"(?:won['’]t|will not) (?:be there|get(?: there| in)|arrive|make it) until|"
    r"(?:later|after) than (?:planned|expected|scheduled)|"
    r"running (?:a bit )?late|after midnight|late tonight|"
    r"(?:driving|flying|landing|getting in) (?:in )?late)\b"
)
EARLY = re.compile(
    r"\b(?:early check[ -]?in|"
    r"(?:arriv\w*|check[ -]?in|getting there|get there)\b[^.!?]{0,35}"
    r"\b(?:earl(?:y|ier)|before (?:\d|noon|check[ -]?in))|"
    r"early (?:arrival|room)|room (?:be )?ready (?:early|before)|"
    r"(?:get|have|access) (?:into )?(?:our|my|a|the) room (?:early|before)|"
    r"earlier than (?:planned|expected|scheduled))\b"
)
LOST = re.compile(
    r"\b(?:lost (?:property|and found|my|our|a|an|the)|misplac\w*|"
    r"left (?:behind|in (?:my|our|the) room|my|our|a|an|the|something)|"
    r"forgot (?:my|our|a|an|the|something)|"
    r"(?:passport|wallet|keys?|phone|charger|bag|jewel\w*) (?:is |are )?missing)\b"
)
ROOM_PROBLEM = re.compile(
    r"\b(?:room (?:is |was )?(?:dirty|smells?|too |wrong|unusable)|"
    r"(?:dirty|stained|soiled) (?:room|sheet\w*|bed\w*|towel\w*|bathroom)|"
    r"(?:need|missing|no) (?:clean |extra |more )?(?:towels?|blankets?|"
    r"pillows?|toilet paper|sheets?)|"
    r"bed ?bugs?|cockroach\w*|mou?ld|mildew|smells? (?:bad|musty|of smoke)|"
    r"out of shampoo|room key (?:is |has )?(?:failed|stopped|doesn['’]t work))\b"
)
GENERAL_QUESTION = re.compile(
    r"\b(?:breakfast|parking|pool|gym|luggage storage|restaurant hours|directions|"
    r"(?:wifi|wi-fi|internet) password|(?:store|drop (?:off )?|leave) (?:our|my|the) (?:luggage|bags)|"
    r"(?:what time|when) (?:is|do (?:i|we|you)) (?:check[ -]?out|breakfast|you open|you close)|"
    r"(?:check[ -]?out|breakfast) (?:time|hours)|do you (?:have|offer)|"
    r"where (?:can (?:i|we) find|(?:is|are) (?:the )?(?:exits?|lobby|reception)))\b"
)


def classify(text):
    text = text.lower().replace("\u2019", "'")
    text = re.sub(r"\bwhere (?:is|are) (?:the )?fire exits?\b", "where are the exits", text)
    text = re.sub(r"\b(?:i|we) (?:don't|do not) (?:want|need) (?:a )?refund\b", "", text)
    repair = bool(REPAIR.search(text))
    safety = bool(SAFETY.search(text))
    room_hazard = safety and bool(re.search(rf"\b{FIXTURE}\b", text))
    repair = repair or room_hazard
    topics = []
    if repair or ROOM_PROBLEM.search(text):
        topics.append("room_problem")
    for topic, pattern in (
        ("noise", NOISE), ("late_arrival", LATE), ("early_checkin", EARLY),
        ("refund", REFUND), ("lost_property", LOST), ("safety", SAFETY),
    ):
        if pattern.search(text):
            topics.append(topic)
    topic_patterns = (REPAIR, ROOM_PROBLEM, NOISE, LATE, EARLY, REFUND, LOST, SAFETY)
    clauses = re.split(r"(?<=[.!?])\s+|[\r\n]+|\band\s+(?=(?:what|where|when|how|do)\b)", text)
    if not topics or any(GENERAL_QUESTION.search(clause) and not any(
        pattern.search(clause) for pattern in topic_patterns
    ) for clause in clauses):
        topics.append("question")
    return topics, repair


def reply_text(text, topics, repair, repair_started, known_room=True):
    lines = []
    if "safety" in topics:
        lines.append("Please move away from the hazard if you can do so safely and contact the front desk immediately. I’ve flagged your report for urgent attention.")
    if repair_started:
        lines.append("I’ve dispatched maintenance to your room.")
    elif repair and known_room:
        lines.append("I’ve added your room to the maintenance queue.")
    elif repair:
        lines.append("I’ve recorded the issue. Please share the room number so maintenance can locate it.")
    elif "room_problem" in topics:
        lines.append("Thank you for telling us about the room issue. Please contact the front desk for help with the room or supplies.")
    if "noise" in topics:
        lines.append("I’m sorry about the noise. If it continues, please let the front desk know where it’s coming from so staff can address it.")
    if "late_arrival" in topics:
        if re.search(r"\b(?:after (?:22|10\s*p)|midnight|overnight)\b", text, re.I):
            lines.append("Thanks for the update. The hotel day ends at 22:00. Please contact the front desk to confirm arrangements for an arrival after that time.")
        else:
            lines.append("Thanks for letting us know. Please tell us your revised arrival time if it changes again.")
    if "early_checkin" in topics:
        lines.append("You’re welcome to check with the front desk when you arrive. Early check-in depends on a suitable clean room being available.")
    if "refund" in topics:
        lines.append("I’ve flagged your request for manager review. Only a manager can approve a refund or other compensation.")
    if "lost_property" in topics:
        lines.append("Please share an item description and where you last saw it. The front desk can help check for it.")
    if "question" in topics:
        if re.search(r"\b(?:hotel (?:day|hours)|what time (?:do you |does the hotel )?(?:open|close))\b", text, re.I):
            lines.append("The hotel day runs from 06:00 to 22:00.")
        else:
            lines.append("The front desk can confirm the details for you. Please include any specific timing or arrangements you need.")
    return " ".join(lines)


def notice_plan(text):
    """Extract explicit room orders and surface everything for operator review."""
    plan = {"block": set(), "evacuate": set(), "repair": set(), "clean": set(),
            "no_clean": set(), "no_repair": set()}
    destinations = {}
    previous_rooms = set()
    clauses = re.split(
        r"[.;\n]+|(?:,\s*|\s+and\s+|\s+then\s+)(?=(?:then\s+)?(?:please\s+)?(?:do not |don't |must not )?"
        r"(?:move|evacuate|relocate|clean|repair|dispatch|send|block|close|fix)\b)",
        text.lower(),
    )
    for clause in clauses:
        moving = bool(re.search(
            r"\b(?:evacuate|relocate|move\s+(?:all|any|every|the|guests?|occupants?|everyone|people)|"
            r"must be empty|vacate|clear (?:out|all)|empty (?:out|all)|"
            r"(?:nobody|no one|no guests?) (?:can|may|is allowed to) (?:stay|remain))\b", clause
        ))
        dest = set()
        if moving:
            parts = re.split(
                rf"\b(?:to|into|onto)\s+(?=(?:(?:the|a|any|one of the)\s+)?"
                rf"(?:rooms?\b|floors?\b|{FLOOR_WORD}\s+floor\b))",
                clause, maxsplit=1,
            )
            if len(parts) == 2:
                dest = notice_rooms(parts[1])
                if dest:
                    clause = parts[0]
        rooms = notice_rooms(clause)
        relative_floor = re.search(
            rf"\b(above|below)\s+(?:the\s+)?(?:(that|this) floor|floor\s+{FLOOR_WORD}|{FLOOR_WORD}\s+floor)\b",
            clause,
        )
        if relative_floor:
            anchors = {room // 100 for room in previous_rooms} if relative_floor[2] else {
                floor for _, floor in floor_references(relative_floor[0])
            }
            if len(anchors) == 1:
                anchor = next(iter(anchors))
                floors = range(anchor + 1, 5) if relative_floor[1] == "above" else range(1, anchor)
                rooms = {room for room in ROOMS if room // 100 in floors}
        if not rooms and moving and re.search(r"\b(?:there|these rooms|those rooms|that floor)\b", clause):
            if not relative_floor:
                rooms = previous_rooms
        if not rooms:
            continue
        previous_rooms = rooms
        if moving and not re.search(r"\b(?:do not|don['’]t|must not|never)\s+(?:move|relocate|evacuate)\b", clause):
            plan["evacuate"].update(rooms)
            if dest:
                for room in rooms:
                    destinations[room] = sorted(dest)
        direct_restriction = re.search(
            r"\b(?:do not|don['’]t|must not)\s+(?:use|assign|put)|"
            r"\b(?:no|stop|suspend|block)\s+(?:new )?(?:assignments?|bookings?|use|guests)|"
            r"\b(?:off[- ]limits|block(?:ed| off)|take offline|keep .* empty)\b", clause
        )
        closure = re.search(r"\b(?:closed|closure|close|out of (?:service|order|use)|unavailable)\b",
                            clause)
        if direct_restriction or (closure and not re.search(r"\b(?:lifts?|elevators?)\b", clause)):
            plan["block"].update(rooms)
        if re.search(r"\b(?:do not|don['’]t|must not|no|stop)\s+(?:send\s+\w+\s+to\s+)?repair", clause):
            plan["no_repair"].update(rooms)
        elif re.search(r"\b(?:repair|fix|send (?:the )?(?:repair person|maintenance|technician)|"
                       r"dispatch (?:the )?(?:repair person|maintenance|technician))\b", clause):
            plan["repair"].update(rooms)
        if re.search(r"\b(?:do not|don['’]t|must not|no|stop)\s+(?:send\s+\w+\s+to\s+)?clean", clause):
            plan["no_clean"].update(rooms)
        elif re.search(r"\b(?:clean|deep[- ]clean|send (?:a |the )?cleaner)\b", clause):
            plan["clean"].update(rooms)
    plan["block"].update(plan["evacuate"])
    result = {action: sorted(rooms) for action, rooms in plan.items() if rooms}
    if destinations:
        result["destinations"] = destinations
    return result
