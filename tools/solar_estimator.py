"""Indicative solar sizing from a STEG bill: bill (DT) -> monthly kWh -> kWc -> price range.

Outputs are indicative only ("à confirmer lors de la visite"): the technician's visit decides.
A home (low voltage) gets a STEG bill every two months, so --months defaults to 2; pass
--months 1 only when the customer gave the amount per month.

Sources:
- Billing cycle, steg.com.tn "Auto relève", checked 2026-11-16: the meter is read every four
  months in towns and every six in the countryside, and "une facture sur deux est estimée"
  (the facture intermédiaire). So a bill comes every 2 months; a bill on a real reading shows
  4 or 6 months of kWh, less what the estimated bill already charged. "Votre facture est
  mensuelle" is on STEG's site only for professional customers.
  https://www.steg.com.tn/fr/page/auto-rel%C3%A8ve
- Official STEG page "Les tarifs d'électricité" (particulier, BT, in force since 01/05/2022, HT),
  checked 2026-11-08: https://www.steg.com.tn/fr/page/les-tarifs-d%C3%A9lectricit%C3%A9?menu=particulier
  * Tranche économique = subscribed power 1-2 kVA AND <= 100 kWh/month: 62 millimes/kWh up to
    50 kWh, 96 for 51-100.
  * Everyone else (1-2 kVA above 100 kWh, or > 2 kVA at any consumption): 176 up to 200 kWh,
    218 up to 300, 341 up to 500, 414 above. The rate of the band reached applies to ALL the
    month's kWh (the table's cells span from 1 kWh to the band's limit).
  * VAT on energy 7% if <= 300 kWh/month, else 13%. Municipal surtax 5 millimes/kWh. FTE
    5 millimes/kWh except for the tranche économique (1-2 kVA and <= 100 kWh/month).
    Power fee 700 millimes per kVA per month (+19% VAT).
- RTT 1.8 DT per bill: not on the STEG page; from tunisie-electricite.com/tarifs (Selectra).
- PV yield: PVGIS-SARAH3, Monastir (35.77N, 10.83E), 30 deg south, 14% losses:
  1633 kWh/kWp/year. Use --yield for other regions.

Usage:
  python tools/solar_estimator.py --bill 154 [--months 1] [--kva 4] [--yield 1633]
      [--installer demo]   # adds the installer's configured price range, if any
"""
import argparse
import json
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ECO_TRANCHES = [(50, 62), (100, 96)]  # tranche économique: 1-2 kVA and <= 100 kWh/month
TRANCHES = [(200, 176), (300, 218), (500, 341), (math.inf, 414)]
ECO_MAX_KVA = 2
DEFAULT_YIELD = 1633  # kWh per kWp per year, PVGIS Monastir
KWC_STEP = 0.5


def economique(kwh, kva):
    """Tranche économique: subscribed power 1-2 kVA and at most 100 kWh in the month.
    Unknown power (None) counts as > 2 kVA, the usual case for a house."""
    return kva is not None and kva <= ECO_MAX_KVA and kwh <= 100


def rate(kwh, kva=None):
    """Millimes/kWh of the band reached; applies to the whole month's consumption."""
    bands = ECO_TRANCHES if economique(kwh, kva) else TRANCHES
    return next(r for limit, r in bands if kwh <= limit)


def monthly_bill(kwh, kva, months):
    """Monthly bill TTC in DT for a monthly consumption (RTT is per bill, spread over months)."""
    energy = kwh * rate(kwh, kva) / 1000
    vat = 0.07 if kwh <= 300 else 0.13
    fte = 0 if economique(kwh, kva) else 0.005 * kwh
    cl = 0.005 * kwh
    power_fee = kva * 0.7 * 1.19
    return energy * (1 + vat) + fte + cl + power_fee + 1.8 / months


def kwh_from_bill(monthly_dt, kva, months):
    """Largest monthly kWh whose bill is <= the amount (the bill only goes up with kWh)."""
    if monthly_bill(0, kva, months) > monthly_dt:
        return 0
    lo, hi = 0, 5000
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if monthly_bill(mid, kva, months) <= monthly_dt:
            lo = mid
        else:
            hi = mid - 1
    return lo


def price_range(kwc, installer):
    """The installer's configured 'from' price for the smallest size >= kwc, or None.

    Only sizes within KWC_STEP of the estimate count: quoting a 3 kW price for 1.5 kWc misleads.
    """
    if not installer:
        return None
    cfg = json.loads((ROOT / "business" / "systems" / "assistant" / "installers"
                      / f"{installer}.json").read_text(encoding="utf-8"))
    return range_for(kwc, cfg.get("price_ranges", {}))


def range_for(kwc, pr):
    """Same as price_range, from a config's price_ranges block (used by the assistant engine)."""
    if not pr.get("enabled"):
        return None
    items = sorted(pr["items"], key=lambda i: i["kwc"])
    item = next((i for i in items if kwc <= i["kwc"] <= kwc + KWC_STEP), None)
    return item and {**item, "label": pr["label"]}


def estimate(bill, months, kva, yield_kwh, installer=None):
    kwh_month = kwh_from_bill(bill / months, kva, months)
    return {"bill_dt": bill, "months": months, **estimate_from_kwh(kwh_month, yield_kwh, installer, kva)}


def estimate_from_kwh(kwh_month, yield_kwh=DEFAULT_YIELD, installer=None, kva=None):
    """Size from a known monthly consumption (e.g. meter indices read on a bill photo)."""
    kwh_year = kwh_month * 12
    kwc_exact = kwh_year / yield_kwh
    kwc = max(1.0, math.ceil(kwc_exact / KWC_STEP) * KWC_STEP)
    return {"kwh_month": kwh_month, "kwh_year": kwh_year,
            "tariff_millimes": rate(kwh_month, kva), "kwc_exact": round(kwc_exact, 2),
            "kwc_recommended": kwc, "price_range": price_range(kwc, installer),
            "note": "Indicatif, à confirmer lors de la visite"}


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--bill", type=float, required=True, help="STEG bill amount TTC in DT")
    p.add_argument("--months", type=int, choices=[1, 2], default=2,
                   help="period the amount covers (default 2: home bills are two-monthly)")
    p.add_argument("--kva", type=float, default=4, help="subscribed power (kVA), on the bill")
    p.add_argument("--yield", dest="yield_kwh", type=float, default=DEFAULT_YIELD)
    p.add_argument("--installer", help="installer id, to add its configured price range")
    p.add_argument("--json", action="store_true")
    a = p.parse_args()
    results = [estimate(a.bill, a.months, a.kva, a.yield_kwh, a.installer)]
    if a.json:
        print(json.dumps(results, ensure_ascii=False, indent=1))
        return
    for r in results:
        line = (f"{r['bill_dt']:g} DT / {r['months']} month(s): ~{r['kwh_month']} kWh/month "
                f"({r['tariff_millimes']} millimes/kWh tranche), {r['kwh_year']} kWh/year "
                f"-> {r['kwc_exact']} kWc -> recommend {r['kwc_recommended']:g} kWc")
        if r["price_range"]:
            lbl = r['price_range']['label']
            line += f", from ~{r['price_range']['from_dt']} DT ({lbl.get('french', next(iter(lbl.values()))) if isinstance(lbl, dict) else lbl})"
        print(line)
    print("Indicative only: the visite technique decides the size and price.")


if __name__ == "__main__":
    main()
