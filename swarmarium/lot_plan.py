"""An explicit bounded local optimizer. Never executes submitted instructions."""

import itertools
import json
import re
import sys

TASK = "lot-plan-csv-v1"
MODEL = "local-lot-planner-v1"
PROBE = '{"demand":7,"lots":[["A",5,8,2],["B",2,3,2]]}'


def parse(text):
    if not isinstance(text, str):
        raise ValueError

    def unique(pairs):
        if len(dict(pairs)) != len(pairs):
            raise ValueError
        return dict(pairs)

    data = json.loads(text, object_pairs_hook=unique)
    if type(data) is not dict or set(data) != {"demand", "lots"}:
        raise ValueError
    demand, lots = data["demand"], data["lots"]
    if (
        type(demand) is not int
        or not 1 <= demand <= 100000
        or type(lots) is not list
        or not 1 <= len(lots) <= 6
    ):
        raise ValueError
    seen = set()
    for lot in lots:
        if type(lot) is not list or len(lot) != 4:
            raise ValueError
        code, size, cents, available = lot
        if (
            not isinstance(code, str)
            or not re.fullmatch("[A-Z][A-Z0-9]{0,7}", code)
            or code in seen
            or code in ("TOTAL", "SHORT")
        ):
            raise ValueError
        if not all(type(v) is int for v in lot[1:]) or not (
            1 <= size <= 1000 and 1 <= cents <= 100000 and 0 <= available <= 4
        ):
            raise ValueError
        seen.add(code)
    return demand, sorted(lots)


def validate(text):
    from .models import ValidationError

    try:
        parse(text)
    except (ValueError, RecursionError):
        raise ValidationError("INVALID_LOT_PLAN", "Supply a bounded demand and distinct lots") from None


def report(text):
    """Minimize cost, excess units, pack count, then the sorted count vector."""
    demand, lots = parse(text)
    best = None
    for counts in itertools.product(*(range(row[3] + 1) for row in lots)):
        units = sum(n * row[1] for n, row in zip(counts, lots))
        if units < demand:
            continue
        cost = sum(n * row[2] for n, row in zip(counts, lots))
        choice = (cost, units, sum(counts), counts)
        if best is None or choice < best:
            best = choice
    header = "item,packs,units,cents\n"
    if best is None:
        return header + "SHORT,0,0,0\n"
    cost, units, packs, counts = best
    return (
        header
        + "".join(
            f"{code},{n},{n * size},{n * price}\n" for n, (code, size, price, _) in zip(counts, lots) if n
        )
        + f"TOTAL,{packs},{units},{cost}\n"
    )


if __name__ == "__main__":
    sys.stdout.buffer.write(report(sys.stdin.buffer.read().decode("utf-8")).encode("utf-8"))
