import json

from driving.load import read_loaded_route, replace_remaining_route
from driving.progress import read_progress
from onboard.commitments import list_commitments
from onboard.seating import apply_diversion_seating, protect_boarded_seats
from transport import ApiError, encode


def read_stop_change_facts(db, trip, removed):
    affected = set(removed)
    return [
        commitment for commitment in list_commitments(db, trip)
        if commitment.arrival_id is None and (commitment.occurrence, commitment.station) in affected
    ]


def recheck_pending_requests(db, request):
    progress = read_progress(db, request.trip)
    call = progress.future_call(request.occurrence)
    if call is None or call.station != request.station:
        return False
    removed = db.execute(
        'SELECT generation FROM removed_calls WHERE trip = ? AND occurrence = ? AND station = ?',
        (request.trip, request.occurrence, request.station),
    ).fetchone()
    return removed is None or removed['generation'] <= request.generation


def apply_diversion(db, trip, request, base, target, removed):
    command = encode({'base': base, 'target': target.as_dict(), 'removed': removed})
    existing = db.execute(
        'SELECT command, decision FROM vehicle_diversions WHERE trip = ? AND request = ?',
        (trip, request),
    ).fetchone()
    if existing is not None:
        if existing['command'] != command:
            raise ApiError(409, 'request_conflict', 'The vehicle diversion has different input')
        return json.loads(existing['decision'])

    loaded = read_loaded_route(db, trip)
    reason, blocked = _evaluate_and_apply(db, loaded, base, target, removed)
    decision = {
        'trip': trip, 'request': request, 'base': base, 'line': target.line,
        'revision': target.revision, 'status': 'effective' if reason is None else 'conflict',
        'reason': reason, 'blocked': blocked,
    }
    db.execute(
        'INSERT INTO vehicle_diversions (trip, request, command, decision) VALUES (?, ?, ?, ?)',
        (trip, request, command, encode(decision)),
    )
    return decision


def _evaluate_and_apply(db, loaded, base, target, removed):
    if loaded.closed:
        return 'trip_closed', []
    if loaded.route.line != target.line:
        return 'wrong_line', []
    if loaded.route.revision != base:
        return 'stale_revision', []

    # Dispatch supplies the affected keys of its frozen route comparison.
    facts = read_stop_change_facts(db, loaded.trip, removed)
    if facts:
        return 'promised_stop', list(dict.fromkeys(fact.occurrence for fact in facts))
    # A rider already on board keeps the physical seat and the future alight duty.
    seated_reason, seated_blocked = protect_boarded_seats(db, loaded.trip, target.calls)
    if seated_reason is not None:
        return seated_reason, seated_blocked
    try:
        replace_remaining_route(db, loaded, target)
    except ApiError as error:
        if error.code != 'arrived_prefix_conflict':
            raise
        return error.code, []

    db.executemany(
        'INSERT INTO removed_calls (trip, occurrence, station, generation) VALUES (?, ?, ?, ?) '
        'ON CONFLICT(trip, occurrence, station) DO UPDATE SET generation = excluded.generation',
        [(loaded.trip, occurrence, station, loaded.generation + 1) for occurrence, station in removed],
    )
    # Unboarded reservations whose stops disappear can no longer be honoured.
    apply_diversion_seating(db, loaded.trip, target.calls)
    return None, []
