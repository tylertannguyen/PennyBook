"""Exact-amount transfer matches between financial accounts."""

from calendar import monthrange
from collections import defaultdict
from dataclasses import dataclass
from datetime import date


TRANSFER_DAYS = 3


@dataclass(frozen=True)
class TransferPair:
    outgoing: dict
    incoming: dict


def transfer_window(month: str) -> tuple[str, str]:
    """Include postings just outside a month so month boundaries don't hide matches."""
    first = date.fromisoformat(f"{month}-01")
    last = first.replace(day=monthrange(first.year, first.month)[1])
    earliest = date.fromordinal(max(date.min.toordinal(), first.toordinal() - TRANSFER_DAYS))
    latest = date.fromordinal(min(date.max.toordinal(), last.toordinal() + TRANSFER_DAYS))
    return earliest.isoformat(), latest.isoformat()


def matches_transfer(outgoing: dict, incoming: dict) -> bool:
    return (
        outgoing["financial_account_id"] != incoming["financial_account_id"]
        and outgoing["amount_cents"] < 0
        and incoming["amount_cents"] == -outgoing["amount_cents"]
        and abs((date.fromisoformat(incoming["date"]) - date.fromisoformat(outgoing["date"])).days)
        <= TRANSFER_DAYS
    )


def suggest_transfers(transactions: list[dict], month: str) -> list[TransferPair]:
    incoming_by_amount_and_day = defaultdict(list)
    for row in transactions:
        if row["amount_cents"] > 0:
            incoming_by_amount_and_day[row["amount_cents"], date.fromisoformat(row["date"]).toordinal()].append(row)

    pairs = []
    for outgoing in transactions:
        if outgoing["amount_cents"] >= 0:
            continue
        day = date.fromisoformat(outgoing["date"]).toordinal()
        for candidate_day in range(day - TRANSFER_DAYS, day + TRANSFER_DAYS + 1):
            for incoming in incoming_by_amount_and_day.get((-outgoing["amount_cents"], candidate_day), ()):
                if (
                    incoming["financial_account_id"] != outgoing["financial_account_id"]
                    and (outgoing["date"][:7] == month or incoming["date"][:7] == month)
                ):
                    pairs.append(TransferPair(outgoing, incoming))
    return pairs
