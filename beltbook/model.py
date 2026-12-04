"""Exact quantities and event validation shared by the three ledgers."""
import re
from fractions import Fraction


class Rejected(Exception):
    def __init__(self, code, details=None, suspension=None):
        super().__init__(code)
        self.code = code
        self.details = details or {}
        # A suspension marks a verification trial as unusable. It must outlive the
        # rollback of the rejected business action, so the submit boundary replays
        # this UPDATE after rolling back to the business savepoint.
        self.suspension = suspension


def require(condition, code, details=None):
    if not condition:
        raise Rejected(code, details)


def quantity(value, minimum=None, maximum=None, positive=False):
    valid = type(value) is int or (isinstance(value, str) and
            re.fullmatch(r'[+-]?(?:[0-9]+(?:\.[0-9]+)?|[0-9]+/[0-9]+)', value))
    require(valid, 'INVALID_QUANTITY')
    try:
        result = Fraction(value)
    except (ValueError, ZeroDivisionError):
        raise Rejected('INVALID_QUANTITY') from None
    require((minimum is None or result >= minimum) and
            (maximum is None or result <= maximum) and
            (not positive or result > 0), 'QUANTITY_RANGE')
    return result


def integer(value, minimum=0):
    require(type(value) is int and minimum <= value < 2**63 - 1, 'INVALID_INTEGER')
    return value


def name(value):
    require(isinstance(value, str) and bool(value.strip()), 'INVALID_ID')
    return value


def flag(value):
    require(type(value) is bool, 'INVALID_BOOLEAN')
    return value


def records(value):
    require(isinstance(value, list) and all(isinstance(x, dict) for x in value), 'INVALID_RECORDS')
    return value


def measure(value, unit):
    return {'value': str(value), 'unit': unit}


def mass(base, tracer):
    return {'mass': measure(base + tracer, 'kg'), 'base': measure(base, 'kg'),
            'tracer': measure(tracer, 'kg'),
            'grade': measure(Fraction(tracer) / (base + tracer), '1') if base + tracer else None}


def components(record):
    total = quantity(record['kg'], positive=True)
    tracer = total * quantity(record['grade'], 0, 1)
    return total - tracer, tracer


def pair(value):
    value = Fraction(value)
    return [str(value.numerator), str(value.denominator)]


def unpack(pair_text):
    return Fraction(int(pair_text[0]), int(pair_text[1]))
