"""Toy example script: total order amounts per region."""
import csv
import json
import sys

regions = json.load(open(sys.argv[2]))
totals = {r: 0.0 for r in regions}
with open(sys.argv[1]) as fh:
    for row in csv.DictReader(fh):
        totals[row["region"]] += float(row["amount"])
with open("rollup-report.csv", "w") as out:
    out.write("region,total\n")
    for r, t in sorted(totals.items()):
        out.write(f"{r},{t:.2f}\n")
