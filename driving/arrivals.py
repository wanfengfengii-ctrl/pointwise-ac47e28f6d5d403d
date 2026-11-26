from dataclasses import asdict, dataclass

from driving.progress import advance_progress, next_stop
from onboard.commitments import fulfill_commitments
from onboard.seating import process_arrival_seating


@dataclass(frozen=True)
class Arrival:
    id: int
    trip: str
    occurrence: str
    station: str
    revision: str

    @property
    def key(self):
        return self.trip, self.occurrence, self.station


def list_arrivals(db, trip):
    return [Arrival(**dict(row)) for row in db.execute(
        'SELECT * FROM arrivals WHERE trip = ? ORDER BY id', (trip,)
    )]


def arrive(db, trip, occurrence):
    arrival_id = advance_progress(db, trip, occurrence)
    row = db.execute('SELECT * FROM arrivals WHERE id = ?', (arrival_id,)).fetchone()
    actual = Arrival(**dict(row))
    fulfill_commitments(db, actual.trip, actual.occurrence, actual.station, actual.id)
    # First off, then on: alighting passengers release seats before the same
    # occurrence can hand a seat to a boarding reservation.
    process_arrival_seating(db, actual.trip, actual.occurrence)
    following = next_stop(db, trip)
    return {'arrival': asdict(actual), 'next_stop': asdict(following) if following else None}
