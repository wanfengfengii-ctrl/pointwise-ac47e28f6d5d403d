import json
from dataclasses import asdict, dataclass

from dispatch.publication import read_published_trip
from dispatch.vehicle_client import VehicleReplyUnavailable
from route.revisions import read_revision
from seating.catalog import SeatCatalog, read_seats
from seating.planner import assignments_by_reservation, first_blocker, interpret, solve
from seating.requests import read_reservations
from transport import ApiError, encode


@dataclass(frozen=True)
class SeatingBatchReceipt:
    trip: str
    batch: str
    vehicle: str
    reservations: tuple[dict, ...]
    status: str
    reason: str | None
    blocked: tuple[str, ...]
    decision: tuple[dict, ...] | None

    def as_dict(self):
        return {
            'trip': self.trip, 'batch': self.batch, 'vehicle': self.vehicle,
            'reservations': list(self.reservations), 'status': self.status,
            'reason': self.reason, 'blocked': list(self.blocked),
            'assignments': list(self.decision) if self.decision is not None else None,
        }


def _read_batch(db, trip, batch):
    row = db.execute(
        'SELECT * FROM seating_batches WHERE trip = ? AND batch = ?', (trip, batch)
    ).fetchone()
    if row is None:
        return None
    data = dict(row)
    data['reservations'] = tuple(json.loads(data['reservations']))
    data['blocked'] = tuple(json.loads(data['blocked']))
    data['decision'] = tuple(json.loads(data['decision'])) if data['decision'] is not None else None
    return SeatingBatchReceipt(**data)


def read_catalog(db, vehicle):
    row = db.execute('SELECT catalog FROM seat_catalogs WHERE vehicle = ?', (vehicle,)).fetchone()
    if row is None:
        raise ApiError(404, 'catalog_not_found', f'No registered seats for vehicle {vehicle}')
    return SeatCatalog.from_dict(json.loads(row['catalog']))


def register_seats(store, client, vehicle, seats):
    catalog = SeatCatalog(read_seats(seats))
    payload = encode(catalog.as_dict())
    with store.connect(write=True) as db:
        existing = db.execute(
            'SELECT catalog FROM seat_catalogs WHERE vehicle = ?', (vehicle,)
        ).fetchone()
        if existing is not None:
            if existing['catalog'] != payload:
                raise ApiError(409, 'catalog_conflict', 'The vehicle already has different seats')
            same = True
        else:
            same = False
    if not same:
        try:
            client.register_seats(vehicle, catalog.as_dict())
        except VehicleReplyUnavailable:
            # The dispatch ledger stays untouched; retrying the same command
            # forwards the catalog again.
            return {'status': 'pending', 'vehicle': vehicle}
        with store.connect(write=True) as db:
            db.execute(
                'INSERT INTO seat_catalogs (vehicle, catalog) VALUES (?, ?) '
                'ON CONFLICT(vehicle) DO NOTHING',
                (vehicle, payload),
            )
    return {'vehicle': vehicle, 'seats': catalog.as_dict()['seats']}


def _reserve_batch(db, trip, batch, vehicle, reservations):
    existing = _read_batch(db, trip, batch)
    if existing is not None:
        if (existing.vehicle != vehicle
                or existing.reservations != tuple(asdict(item) for item in reservations)):
            raise ApiError(409, 'batch_conflict', 'The seating batch number has different input')
        return existing
    pending = db.execute(
        "SELECT batch FROM seating_batches WHERE trip = ? AND status = 'pending'", (trip,)
    ).fetchone()
    if pending is not None:
        raise ApiError(409, 'seating_pending', f"Continue seating batch {pending['batch']} first")
    db.execute(
        'INSERT INTO seating_batches (trip, batch, vehicle, reservations, status) '
        'VALUES (?, ?, ?, ?, ?)',
        (trip, batch, vehicle, encode([asdict(item) for item in reservations]), 'pending'),
    )
    return _read_batch(db, trip, batch)


def _known_reservations(db, trip):
    rows = db.execute(
        'SELECT reservations FROM seating_batches WHERE trip = ?', (trip,)
    ).fetchall()
    known = set()
    for row in rows:
        for entry in json.loads(row['reservations']):
            known.add(entry['reservation'])
    return known


def _settle(db, receipt, status, reason, blocked, decision):
    changed = db.execute(
        'UPDATE seating_batches SET status = ?, reason = ?, blocked = ?, decision = ? '
        "WHERE trip = ? AND batch = ? AND status = 'pending'",
        (status, reason, encode(blocked), encode(decision) if decision is not None else None,
         receipt.trip, receipt.batch),
    ).rowcount
    if changed != 1:
        raise RuntimeError('Expected a pending seating batch')


def seating_status(store, trip, batch=None):
    with store.connect() as db:
        published = read_published_trip(db, trip)
        receipts = [
            _read_batch(db, trip, row['batch'])
            for row in db.execute(
                'SELECT batch FROM seating_batches WHERE trip = ? ORDER BY rowid', (trip,)
            )
        ]
        if batch is not None:
            selected = next((receipt for receipt in receipts if receipt.batch == batch), None)
            if selected is None:
                raise ApiError(404, 'batch_not_found', f'Unknown seating batch {batch}')
            receipts = [selected]
    return {
        'trip': trip, 'vehicle': published['vehicle'],
        'batches': [receipt.as_dict() for receipt in receipts],
    }


def issue_seating(store, client, trip, batch, reservations_payload):
    requests = read_reservations(reservations_payload)
    with store.connect(write=True) as db:
        published = read_published_trip(db, trip)
        vehicle = published['vehicle']
        catalog = read_catalog(db, vehicle)
        prior = _read_batch(db, trip, batch)
        if prior is not None:
            # Same-number retries are idempotent even after a lost reply. A
            # settled batch is read straight back; a pending one resumes below.
            if (prior.vehicle != vehicle
                    or prior.reservations != tuple(entry.as_dict() for entry in requests)):
                raise ApiError(409, 'batch_conflict', 'The seating batch number has different input')
            if prior.status != 'pending':
                return seating_status(store, trip, batch)
        else:
            incoming = {entry.reservation for entry in requests}
            duplicate = incoming & _known_reservations(db, trip)
            if duplicate:
                raise ApiError(
                    422, 'duplicate_reservation',
                    f'Reservation already belongs to a batch: {sorted(duplicate)[0]}',
                )
        route = read_revision(db, published['line'], published['current_revision'])
        # Validate segments against the current execution table before any
        # pending batch is reserved, so bad input never occupies the batch slot.
        interpret(requests, route.calls)
        if prior is None:
            _reserve_batch(db, trip, batch, vehicle, requests)
    # The reservation commits before any transport call, mirroring the
    # diversion flow: a lost vehicle reply leaves a replayable pending batch.

    # Pull the vehicle's authoritative ledger so a late dispatch plan never
    # overrides the actual boarded/voided facts.
    try:
        manifest = client.read_seating(trip)
    except VehicleReplyUnavailable:
        return seating_status(store, trip, batch)

    # A replay after the vehicle already applied this batch must reconcile with
    # its stored decision instead of seating the same reservations a second time.
    already = {
        row['reservation']: row
        for row in manifest.get('assignments', [])
        if row.get('batch') == batch
    }
    if already:
        decision_rows = [
            {key: row[key] for key in ('reservation', 'category', 'board', 'alight', 'seat')}
            for row in (manifest.get('assignments', [])) if row.get('batch') == batch
        ]
        with store.connect(write=True) as db:
            receipt = _read_batch(db, trip, batch)
            if receipt.status == 'pending':
                _settle(db, receipt, 'effective', None, [], tuple(decision_rows))
        return seating_status(store, trip, batch)

    active_rows = [
        row for row in manifest.get('assignments', [])
        if row.get('state') in ('assigned', 'boarded', 'riding')
    ]
    voided = {
        row['reservation']
        for row in manifest.get('assignments', [])
        if row.get('state') == 'void'
    }
    fixed = {
        row['reservation']: row['seat']
        for row in active_rows if row.get('state') in ('boarded', 'riding')
    }
    incoming = {entry.reservation for entry in requests}

    if voided & incoming:
        blocked = sorted(voided & incoming)
        with store.connect(write=True) as db:
            receipt = _read_batch(db, trip, batch)
            if receipt.status == 'pending':
                _settle(db, receipt, 'conflict', 'occurrence_void', blocked, None)
        return seating_status(store, trip, batch)

    active_requests = [SeatingRequestRow(row) for row in active_rows]
    # Re-solve the whole active manifest plus the new requests so unboarded
    # passengers of earlier batches may be re-seated for a late supplement.
    combined = tuple(active_requests) + tuple(requests)
    combined_planned = interpret(combined, route.calls)
    assignment = solve(combined_planned, catalog, fixed)
    if assignment is None:
        blocked = first_blocker(combined_planned, catalog, fixed)
        with store.connect(write=True) as db:
            receipt = _read_batch(db, trip, batch)
            if receipt.status == 'pending':
                _settle(db, receipt, 'conflict', 'seating_unavailable', blocked, None)
        return seating_status(store, trip, batch)

    proposal = assignments_by_reservation(assignment)
    body = {
        'trip': trip, 'batch': batch, 'vehicle': vehicle,
        'catalog': catalog.as_dict(),
        'reservations': [entry.as_dict() for entry in requests],
        'assignments': [proposal[entry.reservation] for entry in requests],
        'fixed': sorted(fixed),
    }
    try:
        decision = client.load_seating(body)
    except VehicleReplyUnavailable:
        return seating_status(store, trip, batch)

    with store.connect(write=True) as db:
        receipt = _read_batch(db, trip, batch)
        if receipt.status == 'pending':
            if decision['status'] == 'effective':
                _settle(db, receipt, 'effective', None, [], tuple(decision['assignments']))
            else:
                _settle(
                    db, receipt, 'conflict', decision.get('reason') or 'seating_unavailable',
                    tuple(decision.get('blocked', [])), None,
                )
    return seating_status(store, trip, batch)


class SeatingRequestRow:
    """Adapter so vehicle-authoritative rows join the planner like new input."""

    def __init__(self, row):
        self.reservation = row['reservation']
        self.category = row['category']
        self.board = row['board']
        self.alight = row['alight']

    def as_dict(self):
        return {
            'reservation': self.reservation, 'category': self.category,
            'board': self.board, 'alight': self.alight,
        }
