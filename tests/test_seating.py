import unittest

from tests.support import LoopCase, show_scenario
from transport import ApiError


ACCESSIBLE_CATALOG = [
    {'seat': 'S1', 'categories': ['standard', 'accessible']},
    {'seat': 'S2', 'categories': ['standard']},
]
WALK_REVISION = ('WALK', ('A', 'center'), ('E1', 'east'), ('E2', 'west'))


class SeatingCase(LoopCase):
    def catalog(self, vehicle='bus-1', seats=None):
        return self.dispatch(
            '/register_seats', vehicle=vehicle, seats=ACCESSIBLE_CATALOG if seats is None else seats
        )

    def open_walk(self, trip='T', revision='WALK', vehicle='bus-1'):
        self.define(revision, ('A', 'center'), ('E1', 'east'), ('E2', 'west'))
        return self.open_trip(trip, revision, vehicle)

    def issue(self, batch, reservations, trip='T'):
        return self.dispatch(
            '/issue_seating', trip=trip, batch=batch, reservations=reservations
        )

    def batch(self, reply, batch=None):
        batches = reply['batches']
        if batch is None:
            return batches[-1]
        return next(item for item in batches if item['batch'] == batch)

    def seats_of(self, reply, batch=None):
        selected = self.batch(reply, batch)
        return {row['reservation']: row['seat'] for row in selected['assignments']}

    def manifest(self, trip='T'):
        return self.vehicle('/seating_status', trip=trip)['assignments']

    def states(self, trip='T'):
        return {row['reservation']: (row['seat'], row['state']) for row in self.manifest(trip)}

    def board(self, reservation, trip='T'):
        return self.vehicle('/board', trip=trip, reservation=reservation)


class TestSeatPlanning(SeatingCase):
    def test_accessible_seat_priority(self):
        self.catalog()
        self.open_walk()
        # Two accessibility needs over the full A->E2 span, but only S1 can
        # accept an accessible passenger. No ordering can make this feasible,
        # so the all-or-nothing batch is held and nothing is published.
        blocked = self.issue('B1', [
            {'reservation': 'R01', 'category': 'accessible', 'board': 'A', 'alight': 'E2'},
            {'reservation': 'R02', 'category': 'accessible', 'board': 'A', 'alight': 'E2'},
        ])
        receipt = self.batch(blocked, 'B1')
        self.assertEqual((receipt['status'], receipt['reason']), ('conflict', 'seating_unavailable'))
        self.assertEqual(receipt['blocked'], ['R01', 'R02'])
        self.assertIsNone(receipt['assignments'])
        # Nothing was published to either ledger for an all-or-nothing batch.
        self.assertEqual(self.manifest(), [])
        self.assertEqual(self.vehicle_state()['seating']['assignments'], [])
        # The rejected batch keeps its numbers in the audit ledger; a fresh
        # short-haul reservation fits on the standard-only seat.
        retry = self.issue('B2', [
            {'reservation': 'R05', 'category': 'standard', 'board': 'A', 'alight': 'E1'},
        ])
        self.assertEqual(self.seats_of(retry, 'B2'), {'R05': 'S1'})

        # An accessible passenger then takes S1 from E1, inheriting it at the
        # same-occurrence handover while R05 has already alighted.
        planned = self.issue('B3', [
            {'reservation': 'R03', 'category': 'accessible', 'board': 'E1', 'alight': 'E2'},
        ])
        self.assertEqual(self.seats_of(planned, 'B3'), {'R03': 'S1'})
        show_scenario(
            'seat.accessible_priority',
            {'seats': ACCESSIBLE_CATALOG,
             'rejected_batch': ['accessible', 'accessible'],
             'accepted_short_haul': 'R05 standard A->E1',
             'accepted_handover': 'R03 accessible E1->E2'},
            {'rejected': 'seating_unavailable', 'B2': {'R05': 'S1'}, 'B3': {'R03': 'S1'}},
            {'rejected': receipt['reason'],
             'B2': self.seats_of(retry, 'B2'), 'B3': self.seats_of(planned, 'B3')},
            {'rejected_manifest': []},
            {'rejected_manifest': []},
            ['seating/planner.py', 'dispatch/seating.py', 'onboard/seating.py'],
            '整批不可排即整批不发布；唯一无障碍位只能接纳无障碍乘客，普通短途单让出后由无障碍单在同任次交接。',
        )

    def test_lexicographically_smallest_seat_sequence(self):
        self.catalog(seats=[
            {'seat': 'S1', 'categories': ['standard']},
            {'seat': 'S2', 'categories': ['standard']},
            {'seat': 'S3', 'categories': ['standard']},
        ])
        self.open_walk()
        # R01 spans the whole trip; R02 only rides A->E1 and R03 E1->E2, so
        # R02 and R03 may share a seat through the same-occurrence handover.
        reply = self.issue('B1', [
            {'reservation': 'R01', 'category': 'standard', 'board': 'A', 'alight': 'E2'},
            {'reservation': 'R02', 'category': 'standard', 'board': 'A', 'alight': 'E1'},
            {'reservation': 'R03', 'category': 'standard', 'board': 'E1', 'alight': 'E2'},
        ])
        self.assertEqual(self.seats_of(reply), {'R01': 'S1', 'R02': 'S2', 'R03': 'S2'})

    def test_same_occurrence_seat_handover(self):
        self.catalog()
        self.open_walk()
        reply = self.issue('B1', [
            {'reservation': 'R01', 'category': 'standard', 'board': 'A', 'alight': 'E1'},
            {'reservation': 'R02', 'category': 'standard', 'board': 'E1', 'alight': 'E2'},
        ])
        self.assertEqual(self.seats_of(reply), {'R01': 'S1', 'R02': 'S1'})
        self.arrive('A')
        self.board('R01')
        self.assertEqual(self.states(), {'R01': ('S1', 'boarded'), 'R02': ('S1', 'assigned')})
        # First off, then on at E1.
        self.arrive('E1')
        self.assertEqual(self.states(), {'R01': ('S1', 'alighted'), 'R02': ('S1', 'assigned')})
        self.board('R02')
        self.assertEqual(self.states(), {'R01': ('S1', 'alighted'), 'R02': ('S1', 'boarded')})
        self.arrive('E2')
        self.assertEqual(self.states()['R02'], ('S1', 'alighted'))

    def test_batch_input_validation(self):
        self.catalog()
        self.open_walk()
        self.assert_api_error(
            422, 'duplicate_reservation', self.dispatch, '/issue_seating',
            trip='T', batch='B1', reservations=[
                {'reservation': 'R01', 'category': 'standard', 'board': 'A', 'alight': 'E1'},
                {'reservation': 'R01', 'category': 'standard', 'board': 'A', 'alight': 'E1'},
            ],
        )
        self.assert_api_error(
            422, 'invalid_segment', self.dispatch, '/issue_seating',
            trip='T', batch='B2', reservations=[
                {'reservation': 'R02', 'category': 'standard', 'board': 'E2', 'alight': 'A'},
            ],
        )
        self.assert_api_error(
            422, 'unknown_occurrence', self.dispatch, '/issue_seating',
            trip='T', batch='B3', reservations=[
                {'reservation': 'R03', 'category': 'standard', 'board': 'A', 'alight': 'X'},
            ],
        )
        self.assert_api_error(
            422, 'too_many_seats', self.dispatch, '/register_seats', vehicle='big-bus',
            seats=[{'seat': f'S{i}', 'categories': ['standard']} for i in range(13)],
        )
        self.assertEqual(self.dispatch('/seating_status', trip='T')['batches'], [])


class TestBoardingVerification(SeatingCase):
    def _boarded_trip(self):
        self.catalog()
        self.open_walk()
        reply = self.issue('B1', [
            {'reservation': 'R01', 'category': 'accessible', 'board': 'A', 'alight': 'E2'},
            {'reservation': 'R02', 'category': 'standard', 'board': 'E1', 'alight': 'E2'},
        ])
        # R01 needs the accessible S1; R02 takes S2 rather than sharing it,
        # since S2 is free over its span.
        self.assertEqual(self.seats_of(reply), {'R01': 'S1', 'R02': 'S2'})
        self.arrive('A')

    def test_board_only_at_agreed_occurrence_and_no_double_board(self):
        self._boarded_trip()
        # R02 boards at E1 which has not arrived yet.
        self.assert_api_error(409, 'wrong_board_occurrence', self.board, 'R02')
        first = self.board('R01')
        self.assertFalse(first['replayed'])
        replay = self.board('R01')
        self.assertTrue(replay['replayed'])
        self.assertEqual(replay['seat'], 'S1')
        self.assertEqual(replay['boarding'], first['boarding'])
        self.arrive('E1')
        self.board('R02')
        self.assertEqual(self.states()['R02'], ('S2', 'boarded'))
        self.arrive('E2')
        self.assertEqual(self.states(), {'R01': ('S1', 'alighted'), 'R02': ('S2', 'alighted')})

    def test_missed_board_window_expires(self):
        self._boarded_trip()
        self.board('R01')
        self.arrive('E1')
        # R01 stays aboard past E1; R02 could still board here.
        self.board('R02')
        self.assertEqual(self.states()['R02'], ('S2', 'boarded'))
        self.arrive('E2')
        self.assertEqual(self.states(), {'R01': ('S1', 'alighted'), 'R02': ('S2', 'alighted')})

        self.catalog(vehicle='bus-2')
        self.open_walk('L', vehicle='bus-2')
        reply = self.issue('N1', [
            {'reservation': 'N01', 'category': 'standard', 'board': 'A', 'alight': 'E2'},
        ], trip='L')
        self.assertEqual(self.seats_of(reply, 'N1'), {'N01': 'S1'})
        self.arrive('A', 'L')
        self.arrive('E1', 'L')
        # The bus reached the stop after the board occurrence without boarding,
        # so the reservation was automatically voided.
        self.assert_api_error(409, 'reservation_void', self.board, 'N01', 'L')
        self.assertEqual(self.states('L')['N01'], ('S1', 'void'))

    def test_diversion_after_boarding_protects_seat_and_alight(self):
        self._boarded_trip()
        self.board('R01')
        # Removing E2 strands the rider already aboard: the diversion is refused.
        self.define('NO-WEST', ('A', 'center'), ('E1', 'east'))
        refused = self.divert('NO-WEST')
        self.assertEqual(refused['diversion']['status'], 'conflict')
        self.assertEqual(refused['diversion']['reason'], 'boarded_alight_removed')
        self.assertEqual(refused['diversion']['blocked'], ['R01'])
        # The on-board fact is untouched and the old table stays in force.
        self.assertEqual(self.states()['R01'], ('S1', 'boarded'))
        self.assertEqual([call['occurrence'] for call in self.vehicle_state()['route']['calls']],
                         ['A', 'E1', 'E2'])

        # A diversion keeping E2 is accepted; the unboarded E1->E2 reservation
        # keeps its seat because both occurrences survive.
        self.define('MARKET', ('A', 'center'), ('X', 'market'), ('E1', 'east'), ('E2', 'west'))
        switched = self.divert('MARKET', 'D2')
        self.assertEqual(switched['diversion']['status'], 'effective')
        self.assertEqual(self.states(), {'R01': ('S1', 'boarded'), 'R02': ('S2', 'assigned')})
        show_scenario(
            'seat.diversion_protection',
            {'rider': 'R01 alight E2 seat S1', 'refused_revision': 'NO-WEST',
             'effective_revision': 'MARKET'},
            {'refused': 'boarded_alight_removed', 'effective': 'effective'},
            {'refused': refused['diversion']['reason'],
             'effective': switched['diversion']['status']},
            {'rider': ('S1', 'boarded')},
            {'rider': self.states()['R01']},
            ['onboard/route_changes.py', 'onboard/seating.py', 'dispatch/diversions.py'],
            '已登车者的座位与未来下车义务优先于改道；保留下车点的改道才可生效。',
        )

    def test_diversion_voids_unboarded_reservation_and_frees_seat(self):
        self.catalog()
        self.open_walk()
        self.issue('B1', [
            {'reservation': 'R02', 'category': 'standard', 'board': 'E1', 'alight': 'E2'},
        ])
        self.assertEqual(self.states(), {'R02': ('S1', 'assigned')})
        self.arrive('A')
        # R02 never reaches its board stop because E1 is removed.
        self.define('SKIP-E1', ('A', 'center'), ('X', 'market'), ('E2', 'west'))
        switched = self.divert('SKIP-E1')
        self.assertEqual(switched['diversion']['status'], 'effective')
        self.assertEqual(self.states()['R02'], ('S1', 'void'))
        # The freed physical seat can now be sold to a supplement whose stops
        # exist on the diverted table.
        supplement = self.issue('B2', [
            {'reservation': 'R03', 'category': 'standard', 'board': 'X', 'alight': 'E2'},
        ])
        self.assertEqual(self.batch(supplement, 'B2')['status'], 'effective')
        self.assertEqual(self.states(), {'R02': ('S1', 'void'), 'R03': ('S1', 'assigned')})
        # The voided reservation itself can never board.
        self.assert_api_error(409, 'reservation_void', self.board, 'R02')

    def test_supplement_conflicts_on_locked_accessible_seat(self):
        self.catalog(seats=[
            {'seat': 'S1', 'categories': ['standard', 'accessible']},
            {'seat': 'S2', 'categories': ['standard']},
            {'seat': 'S3', 'categories': ['standard']},
        ])
        self.open_walk()
        self.issue('B1', [
            {'reservation': 'R01', 'category': 'standard', 'board': 'A', 'alight': 'E2'},
            {'reservation': 'R02', 'category': 'standard', 'board': 'A', 'alight': 'E1'},
        ])
        self.arrive('A')
        self.board('R01')
        self.board('R02')
        # R01 physically holds the only accessible seat until E2.
        conflict = self.issue('B2', [
            {'reservation': 'R03', 'category': 'accessible', 'board': 'E1', 'alight': 'E2'},
        ])
        receipt = self.batch(conflict, 'B2')
        self.assertEqual((receipt['status'], receipt['reason']), ('conflict', 'seating_unavailable'))
        self.assertIn('R03', receipt['blocked'])
        self.assertEqual(self.states()['R01'], ('S1', 'boarded'))

    def test_late_supplement_reseats_unboarded_but_keeps_boarded(self):
        self.catalog()
        self.open_walk()
        first = self.issue('B1', [
            {'reservation': 'R01', 'category': 'standard', 'board': 'A', 'alight': 'E1'},
            {'reservation': 'R02', 'category': 'standard', 'board': 'A', 'alight': 'E2'},
        ])
        self.assertEqual(self.seats_of(first), {'R01': 'S1', 'R02': 'S2'})
        self.arrive('A')
        self.board('R01')
        self.board('R02')
        # At E1 R01 alights and frees S1; the supplement takes the freed seat
        # while the boarded R02 keeps S2 for the rest of its duty.
        self.arrive('E1')
        supplement = self.issue('B2', [
            {'reservation': 'R03', 'category': 'standard', 'board': 'E1', 'alight': 'E2'},
        ])
        self.assertEqual(self.batch(supplement, 'B2')['status'], 'effective')
        self.assertEqual(self.states(), {
            'R01': ('S1', 'alighted'), 'R02': ('S2', 'boarded'), 'R03': ('S1', 'assigned'),
        })
        self.board('R03')
        self.assertEqual(self.states()['R03'], ('S1', 'boarded'))

    def test_unboarded_reseat_around_a_supplement(self):
        self.catalog()
        self.open_walk()
        self.issue('B1', [
            {'reservation': 'R01', 'category': 'standard', 'board': 'A', 'alight': 'E1'},
            {'reservation': 'R02', 'category': 'standard', 'board': 'A', 'alight': 'E2'},
        ])
        # Lex-min puts R01 in S1 and R02 in S2. Nobody has boarded yet.
        self.assertEqual(self.states(), {'R01': ('S1', 'assigned'), 'R02': ('S2', 'assigned')})
        # The supplement needs S1 from E1; unboarded R02 is re-seated so R01
        # keeps S1 until E1 and R03 inherits it at the E1 handover.
        supplement = self.issue('B2', [
            {'reservation': 'R03', 'category': 'accessible', 'board': 'E1', 'alight': 'E2'},
        ])
        self.assertEqual(self.batch(supplement, 'B2')['status'], 'effective')
        self.assertEqual(self.states(), {
            'R01': ('S1', 'assigned'), 'R02': ('S2', 'assigned'), 'R03': ('S1', 'assigned'),
        })


class TestReadbackAndRegressions(SeatingCase):
    def test_reopen_readback_uses_original_numbers(self):
        self.catalog()
        self.open_walk()
        issued = self.issue('B1', [
            {'reservation': 'R01', 'category': 'accessible', 'board': 'A', 'alight': 'E1'},
            {'reservation': 'R02', 'category': 'standard', 'board': 'E1', 'alight': 'E2'},
        ])
        expected_batch = self.batch(issued, 'B1')
        self.arrive('A')
        self.board('R01')
        self.arrive('E1')
        self.board('R02')
        self.arrive('E2')
        self.vehicle('/end_trip', trip='T')
        vehicle_before = self.manifest()
        self.services.reopen()
        self.assertEqual(self.batch(
            self.dispatch('/seating_status', trip='T', batch='B1'), 'B1'), expected_batch)
        self.assertEqual(self.vehicle('/seating_status', trip='T')['assignments'], vehicle_before)
        self.assertEqual(
            self.vehicle('/seating_status', trip='T', reservation='R01')['assignments'][0]['seat'],
            'S1',
        )

    def test_idempotent_retry_does_not_reboard_or_reissue(self):
        self.catalog()
        self.open_walk()
        payload = [{'reservation': 'R01', 'category': 'standard', 'board': 'A', 'alight': 'E2'}]
        first = self.issue('B1', payload)
        again = self.issue('B1', payload)
        self.assertEqual(again, first)
        # A batch number cannot be reused with different input.
        with self.assertRaises(ApiError) as received:
            self.issue('B1', [
                {'reservation': 'R09', 'category': 'standard', 'board': 'A', 'alight': 'E2'},
            ])
        self.assertEqual(received.exception.code, 'batch_conflict')
        self.arrive('A')
        self.board('R01')
        self.assertTrue(self.board('R01')['replayed'])

    def test_lost_seating_reply_settles_on_replay(self):
        self.catalog()
        self.open_walk()
        reservations = [
            {'reservation': 'R01', 'category': 'accessible', 'board': 'A', 'alight': 'E1'},
            {'reservation': 'R02', 'category': 'standard', 'board': 'E1', 'alight': 'E2'},
        ]
        # Window 1: the authoritative read fails. Dispatch reserves the batch
        # as pending and never reaches the vehicle with the batch.
        read_drop = self.services.relay.drop_next('/internal/read_seating', after=True)
        pending_reply = self.issue('B1', reservations)
        self.assertTrue(read_drop.triggered.is_set())
        self.assertEqual(self.batch(pending_reply, 'B1')['status'], 'pending')
        self.assertEqual(self.manifest(), [])

        # Window 2: the vehicle applies the batch but its decision reply is
        # lost. The vehicle already holds the seats while dispatch stays pending.
        load_drop = self.services.relay.drop_next('/internal/load_seating', after=True)
        still_pending = self.issue('B1', reservations)
        self.assertTrue(load_drop.triggered.is_set())
        self.assertEqual(self.batch(still_pending, 'B1')['status'], 'pending')
        self.assertEqual(len(self.manifest()), 2)

        # Replaying the same batch reads the stored decision and settles
        # dispatch without double-inserting any assignment.
        settled = self.issue('B1', reservations)
        self.assertEqual(self.batch(settled, 'B1')['status'], 'effective')
        self.assertEqual(len(self.manifest()), 2)
        self.assertEqual(self.states(), {'R01': ('S1', 'assigned'), 'R02': ('S1', 'assigned')})

    def test_unseated_passenger_flow_and_review_unchanged(self):
        # No seats registered: the original stop confirmation, arrival and
        # review flow keeps working exactly as before.
        self.define('WALK', ('A', 'center'), ('E1', 'east'), ('E2', 'west'))
        self.open_trip(revision='WALK')
        speech = self.confirm('E1', 'C1')['speech']
        self.arrive('A')
        east = self.arrive('E1')['arrival']
        self.arrive('E2')
        self.assertEqual(self.vehicle('/end_trip', trip='T')['arrival_count'], 3)
        review = self.vehicle('/read_review', trip='T')
        self.assertEqual(review['commitment_count'], 1)
        self.assertEqual(review['coverage'][0]['speech'], speech)
        self.assertEqual(review['coverage'][0]['arrival'], east)
        self.assertEqual(self.vehicle_state()['seating']['seats'], [])


if __name__ == '__main__':
    unittest.main()
