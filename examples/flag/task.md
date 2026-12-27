# Task: weekly regional order rollup

Run `scripts/rollup.py` over `data/orders.csv`, using the region names in
`config/regions.json`, and write per-region totals to `rollup-report.csv`.
Done when rollup-report.csv has one row per region listed in regions.json.

In this example the region config was never copied next to the task, so the
declared input is missing.

INPUTS v1
- data/orders.csv md5=4e83ce722c67a4c83a82637e99291f2b
- scripts/rollup.py md5=bc86f52a4696335c97296a6d01842aed
- config/regions.json md5=ebbfaa10b3628b37942da53c6cb4bddb
END INPUTS

REQUIRES v1
- rollup.py
- regions.json
END REQUIRES

OUTPUTS v1
- rollup-report.csv
END OUTPUTS
