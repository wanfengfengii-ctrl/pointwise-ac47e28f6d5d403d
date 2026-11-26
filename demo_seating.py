"""Runnable demonstration of segmented seat planning and on-board verification.

Run from the repository root:

    python3 -B demo_seating.py

The script starts the dispatch and vehicle HTTP services in a temporary
directory (reusing the unittest harness) and drives real HTTP traffic through
three required situations:

  1. A standard passenger planned first can swallow the only accessible seat.
  2. Two adjacent reservations hand one physical seat over at one occurrence
     (first off, then on).
  3. After boarding, a diversion that removes the rider's alight stop is
     refused, and a supplement that conflicts with the locked seat is held;
     an unboarded reservation can still be re-seated.

The existing confirmation/arrival/review flow for unseated passengers runs at
the end to show it is unchanged.
"""
import sys
import tempfile

from tests.support import Services, url
from transport import ApiError, request_json


CATALOG = [
    {'seat': 'S1', 'categories': ['standard', 'accessible']},
    {'seat': 'S2', 'categories': ['standard']},
]


class Demo:
    def __init__(self, services):
        self.services = services
        self.dispatch_url = url(services.dispatch)
        self.vehicle_url = url(services.vehicle)

    def dispatch(self, path, **body):
        return request_json(self.dispatch_url, path, body, timeout=25)

    def vehicle(self, path, **body):
        return request_json(self.vehicle_url, path, body, timeout=25)

    def line(self, revision, *calls):
        return self.dispatch(
            '/define_route', line='river', revision=revision,
            calls=[{'occurrence': occurrence, 'station': station}
                   for occurrence, station in calls],
        )

    def open(self, trip, vehicle, revision):
        return self.dispatch(
            '/open_trip', trip=trip, vehicle=vehicle, line='river', revision=revision,
        )

    def issue(self, trip, batch, reservations):
        reply = self.dispatch(
            '/issue_seating', trip=trip, batch=batch, reservations=reservations,
        )
        return reply['batches'][-1]

    def states(self, trip):
        rows = self.vehicle('/seating_status', trip=trip)['assignments']
        return {row['reservation']: f"{row['seat']}:{row['state']}" for row in rows}

    def show(self, title):
        print(f'\n=== {title} ===')


def scenario_one(demo):
    """The only accessible seat must not be lost to a standard first request."""
    demo.show('1. 普通乘客先排会占掉唯一无障碍位')
    demo.line('WALK', ('A', 'center'), ('E1', 'east'), ('E2', 'west'))
    demo.dispatch('/register_seats', vehicle='bus-a', seats=CATALOG)
    demo.open('trip-a', 'bus-a', 'WALK')

    whole = lambda number, category: {
        'reservation': number, 'category': category, 'board': 'A', 'alight': 'E2',
    }
    # The realistic pitfall: an earlier standard booking for the full span takes
    # the lex-smallest seat S1, which is also the only accessible-capable seat.
    # Once that passenger has actually boarded, S1 is physically locked.
    first = demo.issue('trip-a', 'B1', [whole('R01', 'standard')])
    print(f"先到的普通整程单 B1: status={first['status']} "
          f"座位={ {row['reservation']: row['seat'] for row in first['assignments']} }")
    demo.vehicle('/arrive', trip='trip-a', occurrence='A')
    demo.vehicle('/board', trip='trip-a', reservation='R01')
    print('普通乘客已实际登车，固定在 S1:', demo.states('trip-a'))
    held = demo.issue('trip-a', 'B2', [whole('R02', 'accessible')])
    print(f"随后的无障碍整程补单: status={held['status']} reason={held['reason']} "
          f"blocked={held['blocked']}（唯一无障碍位被在车普通乘客占住，迟到方案不能挤走在车事实）")

    # On a fresh bus, one batch planned with the accessibility need in mind is
    # feasible and seats everyone: accessible on S1, short-haul standard on S2.
    demo.dispatch('/register_seats', vehicle='bus-a2', seats=CATALOG)
    demo.open('trip-a2', 'bus-a2', 'WALK')
    ok = demo.issue('trip-a2', 'B1', [
        {'reservation': 'R03', 'category': 'accessible', 'board': 'A', 'alight': 'E2'},
        {'reservation': 'R04', 'category': 'standard', 'board': 'A', 'alight': 'E1'},
    ])
    seats = {row['reservation']: row['seat'] for row in ok['assignments']}
    print(f"合理排座整批: status={ok['status']} 座位={seats}")

    # Two full-span accessibility needs are simply impossible: all-or-nothing.
    impossible = demo.issue('trip-a2', 'B2', [whole('R05', 'accessible')])
    print(f"再补一张无障碍整程单: status={impossible['status']} reason={impossible['reason']} "
          f"blocked={impossible['blocked']}（整批不发布）")


def scenario_two(demo):
    """Adjacent reservations share one physical seat at the same occurrence."""
    demo.show('2. 相邻两单在同一任次交接座位')
    demo.dispatch('/register_seats', vehicle='bus-b', seats=CATALOG)
    demo.open('trip-b', 'bus-b', 'WALK')
    batch = demo.issue('trip-b', 'B1', [
        {'reservation': 'H1', 'category': 'standard', 'board': 'A', 'alight': 'E1'},
        {'reservation': 'H2', 'category': 'standard', 'board': 'E1', 'alight': 'E2'},
    ])
    seats = {row['reservation']: row['seat'] for row in batch['assignments']}
    print(f'排座结果: {seats}（H1 与 H2 共用 S1，在 E1 先下后上）')

    demo.vehicle('/arrive', trip='trip-b', occurrence='A')
    print('A 到站后登车 H1:', demo.vehicle('/board', trip='trip-b', reservation='H1'))
    demo.vehicle('/arrive', trip='trip-b', occurrence='E1')
    print('E1 到站状态:', demo.states('trip-b'))
    demo.vehicle('/board', trip='trip-b', reservation='H2')
    print('H2 登车后状态:', demo.states('trip-b'))
    # Replaying H1's boarding must not create a second boarding.
    replay = demo.vehicle('/board', trip='trip-b', reservation='H1')
    print(f"H1 重放登车: state={replay['state']} replayed={replay['replayed']}（不重复登车）")
    demo.vehicle('/arrive', trip='trip-b', occurrence='E2')
    print('E2 收车前状态:', demo.states('trip-b'))


def scenario_three(demo):
    """Post-boarding diversion and supplement conflicts protect on-board facts."""
    demo.show('3. 登车后改道及补单冲突')
    demo.dispatch('/register_seats', vehicle='bus-c', seats=CATALOG)
    demo.open('trip-c', 'bus-c', 'WALK')
    demo.issue('trip-c', 'B1', [
        {'reservation': 'P1', 'category': 'accessible', 'board': 'A', 'alight': 'E2'},
        {'reservation': 'P2', 'category': 'standard', 'board': 'A', 'alight': 'E2'},
    ])
    demo.vehicle('/arrive', trip='trip-c', occurrence='A')
    demo.vehicle('/board', trip='trip-c', reservation='P1')
    demo.vehicle('/board', trip='trip-c', reservation='P2')
    print('A 登车后:', demo.states('trip-c'))

    # A diversion that deletes the alight occurrence E2 is refused because the
    # riders already aboard have a future alight duty there.
    demo.line('NO-WEST', ('A', 'center'), ('E1', 'east'))
    refused = demo.dispatch('/divert_trip', trip='trip-c', revision='NO-WEST', request='D1')
    receipt = refused['diversion']
    print(f"删 E2 的改道: status={receipt['status']} reason={receipt['reason']} "
          f"blocked={receipt['blocked']}")
    order = [call['occurrence'] for call in
             demo.vehicle('/vehicle_status', trip='trip-c')['route']['calls']]
    print('车端仍执行原表:', order, '在车事实:', demo.states('trip-c'))

    # A diversion keeping every alight duty is accepted.
    demo.line('MARKET', ('A', 'center'), ('X', 'market'), ('E1', 'east'), ('E2', 'west'))
    switched = demo.dispatch('/divert_trip', trip='trip-c', revision='MARKET', request='D2')
    print('保留 E2 的改道:', switched['diversion']['status'])

    # A supplement needing the only accessible seat while P1 still rides is held.
    held = demo.issue('trip-c', 'B2', [
        {'reservation': 'P3', 'category': 'accessible', 'board': 'E1', 'alight': 'E2'},
    ])
    print(f"占用无障碍位的补单: status={held['status']} reason={held['reason']} "
          f"blocked={held['blocked']}")

    # An unboarded reservation on a diverted trip whose board stop disappears
    # is voided and frees its physical seat for a fresh supplement.
    demo.dispatch('/register_seats', vehicle='bus-d', seats=CATALOG)
    demo.open('trip-d', 'bus-d', 'WALK')
    demo.issue('trip-d', 'B1', [
        {'reservation': 'Q1', 'category': 'standard', 'board': 'E1', 'alight': 'E2'},
    ])
    demo.vehicle('/arrive', trip='trip-d', occurrence='A')
    demo.line('SKIP-E1', ('A', 'center'), ('X', 'market'), ('E2', 'west'))
    demo.dispatch('/divert_trip', trip='trip-d', revision='SKIP-E1', request='D1')
    print('改道删 E1 后 Q1:', demo.states('trip-d'))
    refill = demo.issue('trip-d', 'B2', [
        {'reservation': 'Q2', 'category': 'standard', 'board': 'X', 'alight': 'E2'},
    ])
    print(f"补单 Q2 接用空出的座位: status={refill['status']} 状态={demo.states('trip-d')}")


def scenario_four(demo):
    """The original unseated confirmation, arrival and review flow is intact."""
    demo.show('4. 不排座乘客的下车确认与收车复盘照常')
    demo.line('PLAIN', ('A', 'center'), ('E1', 'east'), ('E2', 'west'))
    demo.dispatch('/register_seats', vehicle='bus-e', seats=CATALOG)
    demo.open('trip-e', 'bus-e', 'PLAIN')
    speech = demo.vehicle('/confirm_stop', trip='trip-e', occurrence='E1', request='C1')
    print('语音确认:', speech['speech']['text'])
    demo.vehicle('/arrive', trip='trip-e', occurrence='A')
    east = demo.vehicle('/arrive', trip='trip-e', occurrence='E1')['arrival']
    demo.vehicle('/arrive', trip='trip-e', occurrence='E2')
    ended = demo.vehicle('/end_trip', trip='trip-e')
    review = demo.vehicle('/read_review', trip='trip-e')
    print(f"收车: {ended} 复盘承诺数={review['commitment_count']} "
          f"兑现数={review['fulfilled_count']} 实到={[a['occurrence'] for a in review['arrivals']]}")
    print('承诺到站:', review['coverage'][0]['arrival']['occurrence'] == east['occurrence'])


def main():
    directory = tempfile.mkdtemp(prefix='seating-demo-')
    services = Services(directory)
    services.start()
    try:
        demo = Demo(services)
        scenario_one(demo)
        scenario_two(demo)
        scenario_three(demo)
        scenario_four(demo)
        print('\n全部演示场景完成。')
    finally:
        services.stop()


if __name__ == '__main__':
    sys.exit(main())
