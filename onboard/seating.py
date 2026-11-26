import json

from driving.load import read_loaded_route
from seating.catalog import SeatCatalog, read_seats
from seating.planner import first_blocker, interpret, solve
from transport import ApiError, encode

ACTIVE_STATES = ('assigned', 'boarded')
OCCUPIED_STATES = ('boarded',)


def _read_catalog(db, vehicle):
    row = db.execute('SELECT catalog FROM seat_catalogs WHERE vehicle = ?', (vehicle,)).fetchone()
    if row is None:
        raise ApiError(404, 'catalog_not_found', f'No registered seats for vehicle {vehicle}')
    return SeatCatalog.from_dict(json.loads(row['catalog']))


def register_seats(db, vehicle, seats):
    catalog = SeatCatalog(read_seats(seats))
    payload = encode(catalog.as_dict())
    existing = db.execute(
        'SELECT catalog FROM seat_catalogs WHERE vehicle = ?', (vehicle,)
    ).fetchone()
    if existing is not None:
        if existing['catalog'] != payload:
            raise ApiError(409, 'catalog_conflict', 'The vehicle already has different seats')
        return {'vehicle': vehicle, 'seats': catalog.as_dict()['seats']}
    db.execute('INSERT INTO seat_catalogs (vehicle, catalog) VALUES (?, ?)', (vehicle, payload))
    return {'vehicle': vehicle, 'seats': catalog.as_dict()['seats']}


def list_assignments(db, trip):
    rows = db.execute(
        'SELECT * FROM seating_assignments WHERE trip = ? ORDER BY reservation', (trip,)
    ).fetchall()
    return [dict(row) for row in rows]


def read_manifest(db, trip):
    loaded = read_loaded_route(db, trip)
    catalog = _read_catalog(db, loaded.vehicle)
    return {
        'trip': trip, 'vehicle': loaded.vehicle,
        'seats': catalog.as_dict()['seats'],
        'assignments': list_assignments(db, trip),
    }


def _batch_decision(db, trip, batch):
    row = db.execute(
        'SELECT decision FROM seating_batches WHERE trip = ? AND batch = ?', (trip, batch)
    ).fetchone()
    return json.loads(row['decision']) if row is not None else None


def load_seating(db, trip, batch, vehicle, catalog_payload, reservations, assignments, fixed):
    loaded = read_loaded_route(db, trip)
    if loaded.vehicle != vehicle:
        raise ApiError(409, 'vehicle_conflict', 'The seating targets a different vehicle')
    if loaded.closed:
        raise ApiError(409, 'trip_closed', 'The trip is closed')
    catalog = SeatCatalog.from_dict(catalog_payload)
    stored_catalog = _read_catalog(db, vehicle)
    if stored_catalog.as_dict() != catalog.as_dict():
        raise ApiError(409, 'catalog_conflict', 'The vehicle has different registered seats')

    prior = _batch_decision(db, trip, batch)
    if prior is not None:
        return prior

    calls = loaded.route.calls
    planned = interpret(reservations, calls)
    by_reservation = {item.reservation: item for item in planned}
    labels = set(catalog.labels)
    proposed_seats = {}
    for row in assignments:
        reservation = row['reservation']
        seat = row['seat']
        if reservation not in by_reservation or seat not in labels:
            raise ApiError(400, 'invalid_input', 'An assignment does not match its batch')
        item = by_reservation[reservation]
        if not catalog.accepts(seat, item.category):
            raise ApiError(400, 'invalid_input', f'Seat {seat} rejects reservation {reservation}')
        proposed_seats[reservation] = seat
    if set(proposed_seats) != {item.reservation for item in planned}:
        raise ApiError(400, 'invalid_input', 'The batch must seat every reservation once')

    manifest = list_assignments(db, trip)
    active = [row for row in manifest if row['state'] in ACTIVE_STATES]
    locked = {row['reservation']: row['seat'] for row in active if row['state'] in OCCUPIED_STATES}
    overlap = sorted(set(locked) & set(proposed_seats))
    if overlap:
        decision = _conflict(trip, batch, vehicle, 'boarded_seat_locked', overlap)
        _store_decision(db, trip, batch, vehicle, reservations, decision)
        return decision

    class ManifestRow:
        def __init__(self, row):
            self.reservation = row['reservation']
            self.category = row['category']
            self.board = row['board']
            self.alight = row['alight']

    combined = tuple(ManifestRow(row) for row in active) + tuple(reservations)
    combined_planned = interpret(combined, calls)
    answer = solve(combined_planned, catalog, locked)
    if answer is None:
        blocked = first_blocker(combined_planned, catalog, locked)
        decision = _conflict(trip, batch, vehicle, 'seating_unavailable', blocked)
        _store_decision(db, trip, batch, vehicle, reservations, decision)
        return decision

    answer_by_reservation = {row['reservation']: row['seat'] for row in answer}

    # Re-seat every unboarded reservation of earlier effective batches together
    # with the new batch. Boarded rows keep their physical seats.
    for row in active:
        if row['state'] == 'assigned':
            db.execute(
                'UPDATE seating_assignments SET seat = ? WHERE trip = ? AND reservation = ?',
                (answer_by_reservation[row['reservation']], trip, row['reservation']),
            )
    for item in planned:
        db.execute(
            'INSERT INTO seating_assignments '
            '(trip, reservation, batch, category, board, alight, seat, state) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
            (trip, item.reservation, batch, item.category, item.board, item.alight,
             answer_by_reservation[item.reservation], 'assigned'),
        )
    decision = {
        'trip': trip, 'batch': batch, 'vehicle': vehicle, 'status': 'effective',
        'assignments': [
            {
                'reservation': item.reservation, 'category': item.category,
                'board': item.board, 'alight': item.alight,
                'seat': answer_by_reservation[item.reservation],
            }
            for item in planned
        ],
    }
    _store_decision(db, trip, batch, vehicle, reservations, decision)
    return decision


def _conflict(trip, batch, vehicle, reason, blocked):
    return {
        'trip': trip, 'batch': batch, 'vehicle': vehicle, 'status': 'conflict',
        'reason': reason, 'blocked': list(blocked), 'assignments': [],
    }


def _store_decision(db, trip, batch, vehicle, reservations, decision):
    db.execute(
        'INSERT INTO seating_batches (trip, batch, vehicle, reservations, decision) '
        'VALUES (?, ?, ?, ?, ?)',
        (trip, batch, vehicle, encode([item.as_dict() for item in reservations]), encode(decision)),
    )


def board_passenger(db, trip, reservation, arrival_id):
    loaded = read_loaded_route(db, trip)
    if loaded.closed:
        raise ApiError(409, 'trip_closed', 'The trip is closed')
    row = db.execute(
        'SELECT * FROM seating_assignments WHERE trip = ? AND reservation = ?',
        (trip, reservation),
    ).fetchone()
    if row is None:
        raise ApiError(404, 'reservation_not_found', f'Unknown reservation {reservation}')
    assignment = dict(row)
    if assignment['state'] in ('boarded', 'alighted'):
        # A replayed boarding command or a lost-reply retry must never board twice.
        return _boarding_reply(db, trip, assignment, already=True)
    if assignment['state'] == 'void':
        raise ApiError(409, 'reservation_void', f'Reservation {reservation} can no longer board')

    arrived = db.execute(
        'SELECT id, occurrence FROM arrivals WHERE trip = ? ORDER BY id', (trip,)
    ).fetchall()
    arrived_occurrences = [row['occurrence'] for row in arrived]
    if assignment['board'] not in arrived_occurrences:
        raise ApiError(
            409, 'wrong_board_occurrence',
            f"Reservation {reservation} boards at {assignment['board']}, which has not arrived",
        )
    # The boarding window closes once the bus reaches the following stop.
    board_index = arrived_occurrences.index(assignment['board'])
    if board_index < len(arrived_occurrences) - 1:
        raise ApiError(
            409, 'board_window_closed',
            f"Reservation {reservation} missed its board occurrence {assignment['board']}",
        )
    arrival = arrived[board_index]
    if arrival_id is not None and arrival['id'] != arrival_id:
        raise ApiError(409, 'wrong_board_occurrence', 'The arrival does not match the board stop')

    db.execute(
        "UPDATE seating_assignments SET state = 'boarded' WHERE trip = ? AND reservation = ?",
        (trip, reservation),
    )
    db.execute(
        'INSERT INTO boardings (trip, reservation, occurrence, seat, arrival_id) '
        'VALUES (?, ?, ?, ?, ?)',
        (trip, reservation, assignment['board'], assignment['seat'], arrival['id']),
    )
    refreshed = dict(db.execute(
        'SELECT * FROM seating_assignments WHERE trip = ? AND reservation = ?',
        (trip, reservation),
    ).fetchone())
    return _boarding_reply(db, trip, refreshed, already=False)


def _boarding_reply(db, trip, assignment, *, already):
    boarding = db.execute(
        'SELECT * FROM boardings WHERE trip = ? AND reservation = ?',
        (trip, assignment['reservation']),
    ).fetchone()
    return {
        'trip': trip, 'reservation': assignment['reservation'],
        'occurrence': assignment['board'], 'seat': assignment['seat'],
        'state': assignment['state'], 'replayed': already,
        'boarding': dict(boarding) if boarding is not None else None,
    }


def process_arrival_seating(db, trip, occurrence):
    """First off, then on; missed boardings expire once the bus moves on."""
    db.execute(
        "UPDATE seating_assignments SET state = 'alighted' "
        "WHERE trip = ? AND state = 'boarded' AND alight = ?",
        (trip, occurrence),
    )
    # An assigned reservation whose board stop is already behind the bus and
    # which never boarded cannot be honoured anymore. Reservations boarding at
    # this very occurrence remain boardable until the next arrival.
    behind = [
        row['occurrence'] for row in db.execute(
            'SELECT DISTINCT occurrence FROM arrivals WHERE trip = ? AND occurrence != ?',
            (trip, occurrence),
        )
    ]
    if behind:
        placeholders = ','.join('?' for _ in behind)
        db.execute(
            f"UPDATE seating_assignments SET state = 'void' "
            f"WHERE trip = ? AND state = 'assigned' AND board IN ({placeholders})",
            (trip, *behind),
        )


def protect_boarded_seats(db, trip, target_calls):
    """Diversion guard: boarded passengers keep their seat and future alight duty."""
    occurrences = {call.occurrence for call in target_calls}
    riders = [
        dict(row) for row in db.execute(
            "SELECT * FROM seating_assignments WHERE trip = ? AND state = 'boarded'", (trip,)
        )
    ]
    blocked = sorted(row['reservation'] for row in riders if row['alight'] not in occurrences)
    if blocked:
        return 'boarded_alight_removed', blocked
    return None, []


def apply_diversion_seating(db, trip, target_calls):
    occurrences = {call.occurrence for call in target_calls}
    rows = db.execute(
        "SELECT * FROM seating_assignments WHERE trip = ? AND state = 'assigned'", (trip,)
    ).fetchall()
    for row in rows:
        if row['board'] not in occurrences or row['alight'] not in occurrences:
            db.execute(
                "UPDATE seating_assignments SET state = 'void' WHERE trip = ? AND reservation = ?",
                (trip, row['reservation']),
            )
