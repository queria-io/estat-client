import json
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse

import pytest

import opendata_estat as estat
from opendata_estat import _http as http


def serve(*bodies):
    """Answer with each body in turn and record the query strings."""
    remaining, queries = list(bodies), []

    def fetch(url, **_):
        queries.append({k: v[0] for k, v in parse_qs(urlparse(url).query).items()})
        return json.dumps(remaining.pop(0)).encode()

    return patch.object(http, "fetch", fetch), queries


def catalog_page(items, next_key=None, status=0):
    info = {"RESULT_INF": {"NEXT_KEY": next_key} if next_key else {}, "DATA_CATALOG_INF": items}
    return {"GET_DATA_CATALOG": {"RESULT": {"STATUS": status}, "DATA_CATALOG_LIST_INF": info}}


def data_page(values, total, next_key=None):
    classes = [
        {"@id": "area", "CLASS": [{"@code": "13", "@name": "Tokyo", "@level": "1"}, {"@code": "13101", "@name": "Chiyoda", "@parentCode": "13"}]},
        {"@id": "time", "CLASS": {"@code": "2020", "@name": "2020"}},
    ]
    result = {"TOTAL_NUMBER": total, **({"NEXT_KEY": next_key} if next_key else {})}
    data = {"RESULT_INF": result, "CLASS_INF": {"CLASS_OBJ": classes}, "DATA_INF": {"VALUE": values}}
    return {"GET_STATS_DATA": {"RESULT": {"STATUS": 0}, "STATISTICAL_DATA": data}}


def test_catalog_follows_next_key_and_wraps_single_items():
    server, queries = serve(
        catalog_page([{"@id": "1", "RESOURCES": {"RESOURCE": {"URL": "a"}}}], next_key=101),
        catalog_page({"@id": "2", "RESOURCES": {"RESOURCE": [{"URL": "b"}, {"URL": "c"}]}}),
    )
    with server:
        items = list(estat.catalog("id", statsCode="00450042"))
    assert [[r["URL"] for r in i["RESOURCES"]["RESOURCE"]] for i in items] == [["a"], ["b", "c"]]
    assert [q["startPosition"] for q in queries] == ["1", "101"]


def test_no_data_is_empty_and_errors_raise():
    server, _ = serve({"GET_DATA_CATALOG": {"RESULT": {"STATUS": 1}}})
    with server:
        assert list(estat.catalog("id")) == []
    server, _ = serve({"GET_DATA_CATALOG": {"RESULT": {"STATUS": 102, "ERROR_MSG": "bad limit"}}})
    with server, pytest.raises(estat.EstatError, match="102: bad limit"):
        list(estat.catalog("id"))


def test_next_key_that_does_not_advance_raises():
    server, _ = serve(catalog_page([], next_key=1))
    with server, pytest.raises(estat.EstatError, match="does not advance"):
        list(estat.catalog("id"))


def test_http_error_does_not_carry_the_application_id():
    def fetch(url, **_):
        raise HTTPError(url, 403, "Forbidden", None, None)

    with patch.object(http, "fetch", fetch), pytest.raises(estat.EstatError) as caught:
        list(estat.stats_list("secret"))
    assert str(caught.value) == "getStatsList: HTTP 403"
    assert caught.value.__context__ is None


def test_connection_error_names_the_cause():
    error = URLError("CERTIFICATE_VERIFY_FAILED")
    with patch.object(http, "fetch", side_effect=error), pytest.raises(estat.EstatError, match="CERTIFICATE_VERIFY_FAILED"):
        list(estat.stats_list("id"))


def test_stats_data_raises_when_values_are_missing():
    value = {"@area": "13", "@time": "2020", "$": "1"}
    server, _ = serve(data_page([value], 3, next_key=2), data_page(value, 3))
    with server, pytest.raises(estat.EstatError, match="got 2 of 3"):
        list(estat.stats_data("id", "0001"))


def test_to_arrow():
    values = [
        {"@area": "13", "@time": "2020", "$": "1,234.5"},
        {"@area": "13101", "@time": "2020", "@unit": "人", "$": "***"},
        {"@area": "99", "@time": "2020", "$": "-5"},
    ]
    page = data_page(values, 3)["GET_STATS_DATA"]["STATISTICAL_DATA"]
    table = estat.to_arrow(page)
    assert table.column("value").to_pylist() == [1234.5, None, -5.0]
    assert table.column("mark").to_pylist() == [None, "***", None]
    assert table.column("unit").to_pylist() == [None, "人", None]
    assert table.column("area_metadata").to_pylist() == [
        {"code": "13", "name": "Tokyo", "level": "1", "parent_code": None},
        {"code": "13101", "name": "Chiyoda", "level": None, "parent_code": "13"},
        None,
    ]


def test_to_arrow_without_values():
    page = data_page([], 0)["GET_STATS_DATA"]["STATISTICAL_DATA"]
    assert estat.to_arrow(page).num_rows == 0
