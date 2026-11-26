from dataclasses import dataclass

from seating.catalog import SeatCatalog
from seating.requests import SeatingRequest
from transport import ApiError


@dataclass(frozen=True)
class PlannedReservation:
    """A reservation interpreted against one concrete execution table."""
    reservation: str
    category: str
    board: str
    alight: str
    board_position: int
    alight_position: int

    @property
    def segment(self):
        return self.board_position, self.alight_position

    def overlaps(self, other):
        # Half-open segments: an alight and a board at the same occurrence hand
        # the seat over (first off, then on), so they do not overlap.
        return self.board_position < other.alight_position and other.board_position < self.alight_position


def occurrence_positions(calls):
    return {call.occurrence: call.position for call in calls}


def interpret(requests, calls):
    """Freeze every request to the positions of the trip's current table."""
    positions = occurrence_positions(calls)
    planned = []
    for request in requests:
        if request.board not in positions:
            raise ApiError(422, 'unknown_occurrence', f'Unknown board occurrence {request.board}')
        if request.alight not in positions:
            raise ApiError(422, 'unknown_occurrence', f'Unknown alight occurrence {request.alight}')
        board_position = positions[request.board]
        alight_position = positions[request.alight]
        if board_position >= alight_position:
            raise ApiError(
                422, 'invalid_segment',
                f'Reservation {request.reservation} must board before it alights',
            )
        planned.append(PlannedReservation(
            request.reservation, request.category, request.board, request.alight,
            board_position, alight_position,
        ))
    return tuple(planned)


def _blocker(planned, catalog: SeatCatalog):
    for item in planned:
        if not catalog.compatible_seats(item.category):
            return [item.reservation]
    return None


def _capacity_feasible(ordered, catalog: SeatCatalog, fixed):
    """Sweep-line capacity bound that avoids exponential backtracking.

    At every occurrence boundary the reservations simultaneously aboard must
    fit in the seats that accept their categories; boarded (fixed) passengers
    are counted against their exact physical seat.
    """
    boundaries = sorted({position for item in ordered for position in item.segment})
    fixed = dict(fixed or {})
    for point in boundaries:
        active = [item for item in ordered
                  if item.board_position <= point < item.alight_position]
        # Fixed riders occupy concrete seats and cannot move.
        occupied_seats = set()
        flexible = []
        for item in active:
            if item.reservation in fixed:
                seat = fixed[item.reservation]
                if seat in occupied_seats or not catalog.accepts(seat, item.category):
                    return False
                occupied_seats.add(seat)
            else:
                flexible.append(item)
        # Remaining flexible riders need distinct compatible free seats. This
        # is a bipartite matching check; a per-category Hall bound is sufficient
        # to reject the common over-capacity cases cheaply.
        free_seats = [seat for seat in catalog.seats if seat.seat not in occupied_seats]
        categories = {item.category for item in flexible}
        for category in categories:
            demand = sum(1 for item in flexible if item.category == category)
            supply = sum(1 for seat in free_seats if category in seat.categories)
            if demand > supply:
                return False
        if len(flexible) > len(free_seats):
            return False
    return True


def solve(planned, catalog: SeatCatalog, fixed=None):
    """Return the lexicographically smallest seat sequence, or None.

    Reservations are processed in reservation-number order. The returned
    mapping follows that order; fixed rows (already boarded passengers) keep
    their physical seats and constrain every alternative.
    """
    ordered = tuple(sorted(planned, key=lambda item: item.reservation))
    fixed = dict(fixed or {})
    fixed_items = {item.reservation: item for item in ordered if item.reservation in fixed}

    # Validate the immutable seats first; they are never moved.
    fixed_occupants = []
    for reservation, item in fixed_items.items():
        seat = fixed[reservation]
        if not catalog.accepts(seat, item.category):
            return None
        fixed_occupants.append((seat, item))
    for index, (seat, item) in enumerate(fixed_occupants):
        for other_seat, other in fixed_occupants[index + 1:]:
            if seat == other_seat and item.overlaps(other):
                return None

    blocked = _blocker(ordered, catalog)
    if blocked is not None:
        return None
    if not _capacity_feasible(ordered, catalog, fixed):
        return None

    chosen = dict(fixed)
    occupied = list(fixed_occupants)

    def assign(index):
        if index == len(ordered):
            return True
        item = ordered[index]
        if item.reservation in fixed:
            return assign(index + 1)
        for seat in catalog.compatible_seats(item.category):
            if any(seat == held and item.overlaps(holder) for held, holder in occupied):
                continue
            occupied.append((seat, item))
            chosen[item.reservation] = seat
            if assign(index + 1):
                return True
            occupied.pop()
            del chosen[item.reservation]
        return False

    if not assign(0):
        return None
    return [
        {
            'reservation': item.reservation, 'category': item.category,
            'board': item.board, 'alight': item.alight, 'seat': chosen[item.reservation],
        }
        for item in ordered
    ]


def first_blocker(planned, catalog: SeatCatalog, fixed=None):
    """Diagnostic reservation numbers for an infeasible seating problem."""
    ordered = tuple(sorted(planned, key=lambda item: item.reservation))
    fixed = dict(fixed or {})
    for item in ordered:
        if item.reservation in fixed:
            if not catalog.accepts(fixed[item.reservation], item.category):
                return [item.reservation]
            continue
        if not catalog.compatible_seats(item.category):
            return [item.reservation]
    result = solve(ordered, catalog, fixed)
    if result is not None:
        return []
    # Every reservation fits some seat alone, so the shared bottleneck is
    # reported through the first reservations that contend for capacity.
    return [item.reservation for item in ordered]


def assignments_by_reservation(assignments):
    return {row['reservation']: row for row in assignments}
