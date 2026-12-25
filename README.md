# estat-client

Read [e-Stat](https://www.e-stat.go.jp/), the portal of official statistics of Japan, in Python: statistical tables and downloadable files. Functions return iterators or files, so the results go into DuckDB, dlt, pandas or anything else.

```bash
pip install "estat-client[arrow]"
```

Python 3.11 or later. No dependencies; `to_arrow` needs pyarrow (`estat-client[arrow]`).

Requests need an [application ID](https://www.e-stat.go.jp/api/), which is free. This is not an official e-Stat product.

## Statistical tables

```python
import estat_client as estat

for table in estat.stats_list(app_id, statsCode="00200521"):
    print(table["@id"], table["UPDATED_DATE"])

pages = estat.stats_data(app_id, "0003445078", cdArea="13000")
tables = [estat.to_arrow(page) for page in pages]
```

`to_arrow` gives one row per value. Where e-Stat prints a mark instead of a number (`-`, `***`, `X`), `value` is NULL and `mark` holds it.

## Files

```python
from pathlib import Path

for dataset in estat.catalog(app_id, statsCode="00450042", dataType="CSV"):
    for r in dataset["RESOURCES"]["RESOURCE"]:
        estat.fetch_file(r["URL"], Path(r["@id"]))
```

Pass the last record as `previous` to skip files that have not changed.

## With dlt

```python
pipeline.run(map(estat.to_arrow, estat.stats_data(app_id, "0003445078")), table_name="population")
```

## Certificates

If a request fails with `CERTIFICATE_VERIFY_FAILED`, your Python does not trust the server's certificate authority. This happens with e-Stat on macOS. Point Python at a newer list, such as [certifi](https://pypi.org/project/certifi/):

```bash
export SSL_CERT_FILE="$(uv run --with certifi python -m certifi)"
```

## Development

```bash
uv sync
uv run pytest
```

## Release

Raise `version` in `pyproject.toml` with `uv version <version>` in the pull request. Merging it uploads that version to PyPI and creates the GitHub release. A merge that keeps the version releases nothing.

## License

MIT
