"""Exact conversion factors used by the declared byte display units."""

SOURCE_UNIT_FACTORS = {"bytes": 1}

BYTE_FACTORS = {
    "bytes": 1,
    "KiB": 1024,
    "MiB": 1024**2,
    "GiB": 1024**3,
    "TiB": 1024**4,
    "kB": 1000,
    "MB": 1000**2,
    "GB": 1000**3,
    "TB": 1000**4,
}

# Decimal network rates are independent of binary storage quantities.
RATE_FACTORS = {"bit_per_second": 1, "kbit_per_second": 1000,
                "mbit_per_second": 1000**2, "gbit_per_second": 1000**3}


def compact_rate(value, unit):
    """Format a declared bit rate exactly, including zero and fractional capacities."""
    from decimal import Decimal, InvalidOperation, localcontext

    raw = value.get("decimal") if isinstance(value, dict) else value
    with localcontext() as context:
        context.prec = max(28, len(str(raw)) + 16)
        amount = Decimal(str(raw)) * RATE_FACTORS[unit]
        if not amount.is_finite():
            raise InvalidOperation
        for factor, suffix in ((1000**4, "T"), (1000**3, "G"), (1000**2, "M"), (1000, "K"), (1, "b/s")):
            if abs(amount) >= factor or factor == 1:
                text = format(amount / factor, "f")
                return (text.rstrip("0").rstrip(".") if "." in text else text) + suffix
