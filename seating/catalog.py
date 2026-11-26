from dataclasses import dataclass

from transport import ApiError, array, field, object_value, text


MAX_SEATS = 12


@dataclass(frozen=True)
class Seat:
    seat: str
    categories: tuple[str, ...]

    def as_dict(self):
        return {'seat': self.seat, 'categories': list(self.categories)}


@dataclass(frozen=True)
class SeatCatalog:
    seats: tuple[Seat, ...]

    @property
    def labels(self):
        return tuple(seat.seat for seat in self.seats)

    def seat(self, label):
        return next((seat for seat in self.seats if seat.seat == label), None)

    def accepts(self, label, category):
        seat = self.seat(label)
        return seat is not None and category in seat.categories

    def compatible_seats(self, category):
        return tuple(seat.seat for seat in self.seats if category in seat.categories)

    def as_dict(self):
        return {'seats': [seat.as_dict() for seat in self.seats]}

    @classmethod
    def from_dict(cls, document):
        document = object_value(document, 'seat catalog')
        return cls(read_seats(document.get('seats')))


def read_seats(payload):
    entries = array(payload, 'seats')
    if not entries:
        raise ApiError(400, 'invalid_input', 'seats must not be empty')
    if len(entries) > MAX_SEATS:
        raise ApiError(422, 'too_many_seats', f'A trip carries at most {MAX_SEATS} seats')
    seats = []
    seen = set()
    for entry in entries:
        item = object_value(entry, 'seat entry')
        label = field(item, 'seat')
        if label in seen:
            raise ApiError(422, 'duplicate_seat', f'Duplicate seat label {label}')
        seen.add(label)
        categories = array(item.get('categories'), 'categories')
        if not categories:
            raise ApiError(422, 'invalid_categories', f'Seat {label} needs at least one category')
        accepted = []
        accepted_seen = set()
        for raw in categories:
            category = text(raw, 'category')
            if category in accepted_seen:
                raise ApiError(422, 'invalid_categories', f'Duplicate category {category} on seat {label}')
            accepted_seen.add(category)
            accepted.append(category)
        seats.append(Seat(label, tuple(accepted)))
    return tuple(seats)
