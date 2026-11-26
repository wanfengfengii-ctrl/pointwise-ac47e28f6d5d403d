from dataclasses import dataclass

from transport import ApiError, array, field, object_value


MAX_RESERVATIONS = 30


@dataclass(frozen=True)
class SeatingRequest:
    reservation: str
    category: str
    board: str
    alight: str

    def as_dict(self):
        return {
            'reservation': self.reservation, 'category': self.category,
            'board': self.board, 'alight': self.alight,
        }


def read_reservations(payload):
    entries = array(payload, 'reservations')
    if not entries:
        raise ApiError(400, 'invalid_input', 'reservations must not be empty')
    if len(entries) > MAX_RESERVATIONS:
        raise ApiError(
            422, 'too_many_reservations',
            f'A seating batch covers at most {MAX_RESERVATIONS} reservations',
        )
    requests = []
    seen = set()
    for entry in entries:
        item = object_value(entry, 'reservation entry')
        reservation = field(item, 'reservation')
        if reservation in seen:
            raise ApiError(422, 'duplicate_reservation', f'Duplicate reservation {reservation}')
        seen.add(reservation)
        requests.append(SeatingRequest(
            reservation, field(item, 'category'), field(item, 'board'), field(item, 'alight'),
        ))
    return tuple(requests)
