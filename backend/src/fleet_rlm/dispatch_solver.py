"""Standard-library solver executed inside the Daytona worker."""

import csv
from itertools import product
from pathlib import Path


def _dynamic_program(demand, solar, prices, capacity, start, end, fee):
    states = {start: (0, ())}
    for load, generation, price in zip(demand, solar, prices, strict=True):
        following = {}
        for level, (cost, actions) in states.items():
            for action in (-1, 0, 1):
                after = level + action
                if 0 <= after <= capacity:
                    draw = max(0, load - generation + action)
                    candidate = cost + price * draw + fee * abs(action), (*actions, action)
                    following[after] = min(following.get(after, candidate), candidate)
        states = following
    return states.get(end)


def _exhaustive(demand, solar, prices, capacity, start, end, fee):
    best = None
    feasible = 0
    for actions in product((-1, 0, 1), repeat=len(prices)):
        level = start
        for action in actions:
            level += action
            if not 0 <= level <= capacity:
                break
        else:
            if level == end:
                feasible += 1
                total = sum(
                    max(load + action - generation, 0) * price + fee * (action != 0)
                    for load, generation, price, action in zip(
                        demand, solar, prices, actions, strict=True
                    )
                )
                candidate = total, actions
                best = min(best, candidate) if best is not None else candidate
    return best, feasible


def _validate_dispatch(demand, solar, prices, capacity, start, end, fee, hour, new_price):
    if not 1 <= len(prices) <= 10 or len(demand) != len(prices) or len(solar) != len(prices):
        raise ValueError("Dispatch requires equal input series with up to ten hours")
    if any(
        type(value) is not int or value < 0 for value in (*demand, *solar, *prices, fee, new_price)
    ):
        raise ValueError("Dispatch inputs must be nonnegative integers")
    if any(type(value) is not int for value in (capacity, start, end, hour)):
        raise ValueError("Battery levels and sensitivity hour must be integers")
    if not (0 <= start <= capacity and 0 <= end <= capacity and 1 <= hour <= len(prices)):
        raise ValueError("Invalid battery bounds or sensitivity hour")


def _scenario_rows(name, demand, solar, prices, actions, start, fee):
    level = start
    for hour, (load, generation, price, action) in enumerate(
        zip(demand, solar, prices, actions, strict=True), 1
    ):
        draw = max(0, load - generation + action)
        yield (
            name,
            hour,
            load,
            generation,
            price,
            action,
            level,
            level + action,
            draw,
            price * draw + fee * abs(action),
        )
        level += action


def solve_dispatch(dispatch_inputs):
    match dispatch_inputs:
        case (demand, solar, prices, capacity, start, end, fee, hour, new_price, csv_path, md_path):
            _validate_dispatch(demand, solar, prices, capacity, start, end, fee, hour, new_price)
        case _:
            raise ValueError("Expected 11 dispatch inputs")
    sensitive = (*prices[: hour - 1], new_price, *prices[hour:])
    scenarios = (("base", prices), (f"hour{hour}_price_{new_price}", sensitive))
    results = []
    rows = []
    lines = []
    for name, scenario_prices in scenarios:
        args = (demand, solar, scenario_prices, capacity, start, end, fee)
        dynamic = _dynamic_program(*args)
        exhaustive, feasible = _exhaustive(*args)
        if dynamic is None or dynamic != exhaustive:
            raise ValueError(f"Dispatch validation failed for {name}")
        cost, actions = dynamic
        baseline = sum(
            p * max(0, d - s) for p, d, s in zip(scenario_prices, demand, solar, strict=True)
        )
        savings = baseline - cost
        percent = f"{100 * savings / baseline:.2f}%" if baseline else "N/A for a zero baseline"
        results.append(actions)
        lines.append(
            f"**{name}** uses {list(actions)}. Cost {cost} cents, no-battery baseline "
            f"{baseline} cents, savings {savings} cents ({percent}). "
            f"Exhaustive enumeration checked {3 ** len(prices):,} candidates "
            f"({feasible:,} feasible) "
            "and matched dynamic programming on cost and the lexicographic tie-break."
        )
        rows.extend(_scenario_rows(name, demand, solar, scenario_prices, actions, start, fee))

    changed = [
        str(i) for i, (left, right) in enumerate(zip(*results, strict=True), 1) if left != right
    ]
    comparison = (
        f"The dispatch changes at hours {', '.join(changed)}."
        if changed
        else "The action sequences are identical. Both scenarios use the same dispatch."
    )
    findings = "\n\n".join([*lines, comparison])
    header = (
        "scenario",
        "hour",
        "demand",
        "solar",
        "grid_price_cents_per_unit",
        "action_charge_positive",
        "battery_start",
        "battery_end",
        "grid_import",
        "hourly_cost_cents",
    )
    csv_file, report_file = Path(csv_path), Path(md_path)
    csv_file.parent.mkdir(parents=True, exist_ok=True)
    with csv_file.open("w", encoding="utf-8", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(header)
        writer.writerows(rows)
    report = f"# Dispatch findings and validation\n\n{findings}\n"
    report_file.write_text(report, encoding="utf-8")
    with csv_file.open(encoding="utf-8", newline="") as output:
        expected = [list(header), *([str(value) for value in row] for row in rows)]
        if (
            list(csv.reader(output)) != expected
            or report_file.read_text(encoding="utf-8") != report
        ):
            raise ValueError("Dispatch artifact verification failed")
    answer = f"{findings}\n\n[Dispatch CSV]({csv_path}) · [Findings and validation]({md_path})"
    return answer, [csv_path, md_path]
