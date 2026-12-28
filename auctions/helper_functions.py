"""Small helpers with no home of their own: email scrubbing, currency symbols, histogram bins, cookies, fixed HTML."""

import functools
import re
import zoneinfo
from collections import Counter
from datetime import datetime, timedelta

from django.utils.safestring import mark_safe

EMAIL_IN_TEXT_RE = re.compile(r"[^\s<>@,;:\"'()\[\]]+@[^\s<>@,;:\"'()\[\]]+\.[A-Za-z]{2,}")


def static_html(fragment):
    """A fixed piece of markup, marked safe. String literals only -- ``test_static_html`` enforces it.

    ``format_html`` with nothing to format is deprecated and raises from Django 6.0; a bare
    ``mark_safe`` trips S308 at every call site. Anything with a value in it is ``format_html``'s job.
    """
    return mark_safe(fragment)  # noqa: S308 - literals only, checked by test_static_html


def scrub_emails(text):
    """Strip any email addresses out of `text`, replacing each with "[email redacted]".

    Use this on anything third-party bound for the logs: API error bodies routinely echo back the
    address we sent them ("x@y.com looks fake or invalid, please enter a real email address"), so
    removing our own interpolated email isn't enough to keep addresses out of the log files.
    """
    if not text:
        return text
    return EMAIL_IN_TEXT_RE.sub("[email redacted]", str(text))


# What a browser reports when it won't or can't say where it is: an OS clock left on UTC, or
# Firefox's and Tor's fingerprinting protection. Shown to that browser, never saved over a real zone.
UNPLACED_TIMEZONES = frozenset(
    {
        "UTC",
        "Etc/UTC",
        "UCT",
        "Etc/UCT",
        "Universal",
        "Etc/Universal",
        "Zulu",
        "Etc/Zulu",
        "GMT",
        "Etc/GMT",
        "GMT0",
        "Etc/GMT0",
        "GMT+0",
        "Etc/GMT+0",
        "GMT-0",
        "Etc/GMT-0",
        "Greenwich",
        "Etc/Greenwich",
        "Factory",
    }
)


@functools.cache
def known_timezones():
    """``zoneinfo.available_timezones()``, read once: each call walks the tzdata tree on disk."""
    return frozenset(zoneinfo.available_timezones())


def placed_timezone(name):
    """``name`` if it's a real IANA zone that says where someone is, else None (UTC and friends are None)."""
    if name and name not in UNPLACED_TIMEZONES and name in known_timezones():
        return name
    return None


def cookie_coordinates(request):
    """``(latitude, longitude)`` from the browser's location cookies as floats, or ``(None, None)``.

    The cookies are whatever the browser sends; passed on as they came, one that isn't a number made
    every page that sorts by distance raise.
    """
    try:
        latitude = float(request.COOKIES.get("latitude", ""))
        longitude = float(request.COOKIES.get("longitude", ""))
    except (TypeError, ValueError):
        return None, None
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        return None, None
    return latitude, longitude


def get_currency_symbol(currency_code):
    """The symbol for a currency code -- ``$``, ``£``, ``€``, ``¥`` or ``CHF``."""
    symbol_map = {
        "GBP": "£",
        "EUR": "€",
        "JPY": "¥",
        "CNY": "¥",
        "CHF": "CHF",
        "USD": "$",
        "CAD": "$",
        "AUD": "$",
    }
    return symbol_map.get(currency_code, "$")


def bin_data(
    queryset,
    field_name,
    number_of_bins,
    start_bin=None,
    end_bin=None,
    add_column_for_low_overflow=False,
    add_column_for_high_overflow=False,
    generate_labels=False,
):
    """Count how many ``field_name`` fall into each of ``number_of_bins``.

    ``start_bin`` and ``end_bin`` take a datetime or an int, defaulting to the queryset's min and max;
    anything outside them is discarded unless ``add_column_for_low_overflow`` or
    ``add_column_for_high_overflow`` is set. With ``generate_labels=True`` the return is
    ``[labels, data]``.
    """
    # some cleanup and validation first
    try:
        queryset = queryset.order_by(field_name)
    except Exception:
        if start_bin is None or end_bin is None:
            msg = f"queryset cannot be ordered by '{field_name}', so start_bin and end_bin are required"
            raise ValueError(msg)
    working_with_date = False
    first = queryset.first()
    if first is not None:
        value = getattr(first, field_name)
        if isinstance(value, datetime):
            working_with_date = True
        else:
            try:
                float(value)
            except ValueError:
                msg = f"{field_name} needs to be either a datetime or an integer value, got value {value}"
                raise ValueError(msg)
    elif start_bin is None or end_bin is None:
        # Nothing to take a range from: every bin is empty, and there is no range to label.
        counts_list = [0] * (number_of_bins + add_column_for_low_overflow + add_column_for_high_overflow)
        return ([""] * len(counts_list), counts_list) if generate_labels else counts_list
    else:
        working_with_date = isinstance(start_bin, datetime)
    if start_bin is None:
        start_bin = value
    if end_bin is None:
        end_bin = getattr(queryset.last(), field_name)

    # Check for zero range to avoid division by zero
    if working_with_date:
        bin_size = (end_bin - start_bin).total_seconds() / number_of_bins
    else:
        bin_size = (end_bin - start_bin) / number_of_bins

    if bin_size == 0:
        msg = (
            f"start_bin and end_bin are equal ({start_bin}), resulting in zero bin size. Cannot divide data into bins."
        )
        raise ValueError(msg)

    bin_counts = Counter()
    low_overflow_count = 0
    high_overflow_count = 0
    for item in queryset:
        item_value = getattr(item, field_name)
        if item_value < start_bin:
            low_overflow_count += 1
        elif item_value >= end_bin:
            high_overflow_count += 1
        else:
            if working_with_date:
                diff = (item_value - start_bin).total_seconds()
            else:
                diff = float(item_value - start_bin)
            bin_index = int(diff // float(bin_size))
            bin_counts[bin_index] += 1

    # Ensure all bins are represented (even those with 0)
    counts_list = [bin_counts[i] for i in range(number_of_bins)]

    # overflow values
    if add_column_for_low_overflow:
        counts_list = [low_overflow_count] + counts_list
    if add_column_for_high_overflow:
        counts_list = counts_list + [high_overflow_count]

    # bin labels
    if generate_labels:
        bin_labels = []
        if add_column_for_low_overflow:
            bin_labels.append("low overflow")
        for i in range(number_of_bins):
            if working_with_date:
                bin_start = start_bin + timedelta(seconds=i * bin_size)
                bin_end = start_bin + timedelta(seconds=(i + 1) * bin_size)
            else:
                bin_start = start_bin + i * bin_size
                bin_end = start_bin + (i + 1) * bin_size

            label = f"{bin_start} - {bin_end if i == number_of_bins - 1 else bin_end - 1}"
            bin_labels.append(label)

        if add_column_for_high_overflow:
            bin_labels.append("high overflow")
        return bin_labels, counts_list
    return counts_list
