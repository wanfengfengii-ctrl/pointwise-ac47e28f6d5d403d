from http.client import HTTPException

from transport import request_json


class VehicleReplyUnavailable(Exception):
    pass


class VehicleClient:
    def __init__(self, url, timeout=10):
        self.url = url
        self.timeout = timeout

    def _send(self, path, body):
        try:
            return request_json(self.url, path, body, self.timeout)
        except (OSError, HTTPException, ValueError) as error:
            raise VehicleReplyUnavailable(path) from error

    def load_trip(self, trip, vehicle, route):
        body = {'trip': trip, 'vehicle': vehicle, 'route': route.as_dict()}
        reply = self._send('/internal/load_trip', body)
        if reply.get('status') != 'loaded' or any(reply.get(key) != value for key, value in body.items()):
            raise VehicleReplyUnavailable('Unverified load reply')
        return reply

    def register_seats(self, vehicle, catalog):
        body = {'vehicle': vehicle, 'seats': catalog['seats']}
        reply = self._send('/register_seats', body)
        if reply.get('vehicle') != vehicle or reply.get('seats') != body['seats']:
            raise VehicleReplyUnavailable('Unverified seat registration reply')
        return reply

    def read_seating(self, trip):
        reply = self._send('/internal/read_seating', {'trip': trip})
        if reply.get('trip') != trip or not isinstance(reply.get('assignments'), list):
            raise VehicleReplyUnavailable('Invalid seating readback')
        return reply

    def load_seating(self, body):
        reply = self._send('/internal/load_seating', body)
        expected = {'trip': body['trip'], 'batch': body['batch'], 'vehicle': body['vehicle']}
        if any(reply.get(key) != value for key, value in expected.items()):
            raise VehicleReplyUnavailable('Seating reply does not identify the original command')
        status = reply.get('status')
        if status == 'effective':
            assignments = reply.get('assignments')
            if not isinstance(assignments, list) or not assignments:
                raise VehicleReplyUnavailable('Effective seating needs its assignments')
            seats = {seat['seat'] for seat in body['catalog']['seats']}
            for row in assignments:
                if not isinstance(row, dict) or row.get('seat') not in seats:
                    raise VehicleReplyUnavailable('Invalid seating assignment')
            return reply
        if status == 'conflict':
            blocked = reply.get('blocked')
            if not isinstance(blocked, list) or any(not isinstance(item, str) for item in blocked):
                raise VehicleReplyUnavailable('Invalid seating blockers')
            return reply
        raise VehicleReplyUnavailable('No definite seating decision')

    def submit_diversion(self, receipt, target, change):
        body = {
            'trip': receipt.trip,
            'request': receipt.request,
            'base': receipt.base,
            'target': target.as_dict(),
            'removed': [list(call.key) for call in change.removed],
        }
        reply = self._send('/internal/divert_trip', body)
        expected = {
            'trip': receipt.trip, 'request': receipt.request, 'base': receipt.base,
            'line': target.line, 'revision': target.revision,
        }
        if any(reply.get(key) != value for key, value in expected.items()):
            raise VehicleReplyUnavailable('Diversion reply does not identify the original command')
        blocked = reply.get('blocked')
        if not isinstance(blocked, list) or any(not isinstance(item, str) for item in blocked):
            raise VehicleReplyUnavailable('Invalid diversion blockers')
        status = reply.get('status')
        reason = reply.get('reason')
        if status == 'effective' and 'reason' in reply and reason is None and not blocked:
            return reply
        if status == 'conflict' and isinstance(reason, str) and reason:
            return reply
        raise VehicleReplyUnavailable('No definite vehicle decision')
