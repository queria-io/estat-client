"""Read e-Stat, the portal of official statistics of Japan (API 3.0).

    app_id = os.environ["ESTAT_APP_ID"]

    # Tables in the database
    for table in stats_list(app_id, statsCode="00200521"):
        print(table["@id"], table["UPDATED_DATE"])
    for page in stats_data(app_id, "0003445078"):
        arrow = to_arrow(page)  # needs pyarrow

    # Excel, CSV and PDF files
    for dataset in catalog(app_id, statsCode="00450042", dataType="CSV"):
        for r in dataset["RESOURCES"]["RESOURCE"]:
            fetch_file(r["URL"], Path("data") / r["@id"])

Parameters are named as in the e-Stat API. An application ID is free:
https://www.e-stat.go.jp/api/
"""

import json
from collections.abc import Iterator
from http.client import HTTPException
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode

from opendata_estat import _http as http

if TYPE_CHECKING:
    import pyarrow as pa

BASE_URL = "https://api.e-stat.go.jp/rest/3.0/app/json"
USER_AGENT = "opendata-estat"

_OK, _NO_DATA, _PARTIAL = 0, 1, 2


class EstatError(RuntimeError):
    """The API reported an error. The message never contains the application ID."""


def _list(value) -> list:
    """e-Stat returns a bare object where a list would hold one item."""
    return value if isinstance(value, list) else [] if value is None else [value]


def call(app_id: str, endpoint: str, *, timeout: float = 300, **params) -> dict:
    """Call an endpoint such as ``getMetaInfo`` and return the body below its root."""
    url = f"{BASE_URL}/{endpoint}?{urlencode({'appId': app_id, **params})}"
    try:
        body = http.fetch(url, user_agent=USER_AGENT, timeout=timeout, label=endpoint)
        reason = None
    except HTTPError as error:
        reason = f"HTTP {error.code}"
    except URLError as error:
        reason = str(error.reason)
    except (OSError, HTTPException) as error:
        reason = type(error).__name__
    # Raised outside the handlers: the original error carries the URL.
    if reason:
        raise EstatError(f"{endpoint}: {reason}")
    (root,) = json.loads(body).values()
    status = int(root["RESULT"]["STATUS"])
    if status not in (_OK, _NO_DATA, _PARTIAL):
        raise EstatError(f"{endpoint}: status {status}: {root['RESULT'].get('ERROR_MSG', '')}")
    return root


def _pages(app_id: str, endpoint: str, section: str, **params) -> Iterator[dict]:
    """Yield ``section`` of each response, following NEXT_KEY."""
    start = int(params.pop("startPosition", 1))
    while True:
        root = call(app_id, endpoint, **params, startPosition=start)
        if int(root["RESULT"]["STATUS"]) == _NO_DATA:
            return
        yield root[section]
        next_key = root[section].get("RESULT_INF", {}).get("NEXT_KEY")
        if not next_key:
            return
        if int(next_key) <= start:
            raise EstatError(f"{endpoint}: NEXT_KEY {next_key} does not advance from {start}")
        start = int(next_key)


def stats_list(app_id: str, **search) -> Iterator[dict]:
    """Yield the tables matching ``search`` (getStatsList).

    Small-area and grid-square tables are listed only with ``searchKind=2``.
    """
    for page in _pages(app_id, "getStatsList", "DATALIST_INF", **search):
        yield from _list(page.get("TABLE_INF"))


def catalog(app_id: str, **search) -> Iterator[dict]:
    """Yield the datasets of downloadable files matching ``search`` (getDataCatalog).

    ``RESOURCES.RESOURCE`` is always a list. Narrow the search with
    ``searchWord`` or ``surveyYears``; listing a large survey takes minutes.
    """
    # The API rejects a limit above 100.
    for page in _pages(app_id, "getDataCatalog", "DATA_CATALOG_LIST_INF", **{"limit": 100, **search}):
        for item in _list(page.get("DATA_CATALOG_INF")):
            yield {**item, "RESOURCES": {"RESOURCE": _list((item.get("RESOURCES") or {}).get("RESOURCE"))}}


def fetch_file(url: str, path: Path, *, previous: dict | None = None, **options) -> dict:
    """Download a file listed by :func:`catalog`. See :func:`http.fetch_file`.

    e-Stat answers 404 for existing files for around 15 seconds at a time, so
    404 is retried here; a file that is really gone fails after about 90 seconds.
    """
    defaults = {"timeout": 300, "retries": 7, "backoff": 1, "max_wait": 30, "retry_status": (404,), "user_agent": USER_AGENT}
    return http.fetch_file(url, path, previous=previous, **{**defaults, **options})


def stats_data(app_id: str, stats_data_id: str, **params) -> Iterator[dict]:
    """Yield the pages of a table (getStatsData), up to 100,000 values each.

    Each page is ``STATISTICAL_DATA`` with TABLE_INF, CLASS_INF and DATA_INF.
    Narrow it with ``cdArea``, ``cdTimeFrom`` and so on. Raises if the pages
    hold fewer values than e-Stat counted.
    """
    seen, total = 0, 0
    for page in _pages(app_id, "getStatsData", "STATISTICAL_DATA", statsDataId=stats_data_id, **params):
        seen += len(_list(page["DATA_INF"].get("VALUE")))
        total = int(page["RESULT_INF"]["TOTAL_NUMBER"])
        yield page
    if "limit" not in params and "startPosition" not in params and seen != total:
        raise EstatError(f"getStatsData {stats_data_id}: got {seen} of {total} values")


def _number(text: str | None) -> float | None:
    try:
        return float((text or "").replace(",", ""))
    except ValueError:
        return None


def to_arrow(page: dict) -> "pa.Table":
    """Convert a page of :func:`stats_data` to an Arrow table.

    One row per value. Each axis (tab, cat01, area, time, ...) is a column of
    codes plus an ``<axis>_metadata`` struct with the code's name, level, unit
    and parent. ``value`` is a double; where e-Stat prints a mark instead of a
    number (``-``, ``***``, ``X``), ``value`` is NULL and ``mark`` holds it.
    """
    import pyarrow as pa

    values = _list(page["DATA_INF"].get("VALUE"))
    axes = {o["@id"]: _list(o.get("CLASS")) for o in _list(page["CLASS_INF"]["CLASS_OBJ"])}
    # A later row can hold an attribute the first one lacks.
    attributes = [*axes, *sorted({k[1:] for v in values for k in v if k.startswith("@")} - axes.keys())]
    texts = [v.get("$") for v in values]
    numbers = [_number(t) for t in texts]

    def metadata(axis: str) -> pa.Array:
        classes = [{_field(k): v for k, v in c.items()} for c in axes[axis]]
        extra = sorted({k for c in classes for k in c} - {"code", "name"})
        struct = pa.struct([(name, pa.string()) for name in ("code", "name", *extra)])
        position = {c["code"]: i for i, c in enumerate(classes)}
        rows = pa.array([position.get(v.get(f"@{axis}")) for v in values], pa.int32())
        return pa.array(classes, struct).take(rows)

    return pa.table(
        {
            **{a: pa.array([v.get(f"@{a}") for v in values], pa.string()) for a in attributes},
            "value": pa.array(numbers, pa.float64()),
            "mark": pa.array([t if n is None else None for t, n in zip(texts, numbers)], pa.string()),
            **{f"{a}_metadata": metadata(a) for a in axes},
        }
    )


def _field(key: str) -> str:
    """``@parentCode`` -> ``parent_code``."""
    return "".join(f"_{c.lower()}" if c.isupper() else c for c in key.lstrip("@"))
