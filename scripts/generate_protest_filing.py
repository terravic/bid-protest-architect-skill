#!/usr/bin/env python3
"""
Formal GAO Pleading Generator

Transforms dynamic audit findings from any user-supplied procurement corpus
into a formal Bid Protest Pleading formatted for the Government Accountability
Office (GAO) or Agency-Level Protest.
"""

import argparse
import os
import sys
from datetime import datetime
from typing import Any, Dict, List, Optional

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.abspath(os.path.join(SCRIPT_DIR, ".."))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from scripts.bid_protest_analyzer import BidProtestAnalyzer, ProtestGround
from scripts.corpus_indexer import (
    configure_safe_stdio,
    format_currency,
    resolve_cli_data_dir,
)


def _render_pleading_markdown(
    procurement_index: Dict[str, Any],
    grounds: List[ProtestGround],
    deadlines: Dict[str, Any],
    counsel_name: str,
    firm_name: str,
) -> str:
    prot = procurement_index["offerors"]["protester"]
    awd = procurement_index["offerors"]["awardee"]
    sol_id = procurement_index.get("solicitation_id", "SOL-UNSPECIFIED")
    agency = procurement_index.get("issuing_agency", "Federal Contracting Agency")
    prog_title = procurement_index.get("program_title", "Federal Procurement")
    prot_short = prot.get("short_name", prot["name"])
    awd_short = awd.get("short_name", awd["name"])
    rfp_date = (procurement_index.get("timeline") or {}).get("rfp_issued") or "Not Provided"
    q_due = (procurement_index.get("debriefing") or {}).get("questions_due") or deadlines["debriefing_received"]

    filing_lines = [
        "# BEFORE THE COMPTROLLER GENERAL OF THE UNITED STATES",
        "# GOVERNMENT ACCOUNTABILITY OFFICE",
        "# WASHINGTON, D.C. 20548",
        "",
        "**IN THE MATTER OF**:",
        f"**{prot['name'].upper()}**,",
        "*Protester*,",
        "",
        f"**SOLICITATION NO.**: {sol_id}",
        f"**ISSUING AGENCY**: {agency}",
        "",
        "---",
        "",
        "## FORMAL BID PROTEST",
        "",
        f"{prot['name']} (\"{prot_short}\" or \"Protester\"), by and through its designated counsel ({counsel_name}, {firm_name}), hereby files this formal Bid Protest pursuant to 31 U.S.C. 3551-3556 and 4 C.F.R. Part 21 challenging the contract award under Request for Proposals (\"RFP\") No. {sol_id} ({prog_title}) to {awd['name']} (\"{awd_short}\" or \"Awardee\").",
        "",
        "### I. JURISDICTION, TIMELINESS, AND CICA AUTOMATIC STAY",
        "1. **Jurisdiction**: The Comptroller General has jurisdiction over this procurement pursuant to the Competition in Contracting Act of 1984 (\"CICA\"), 31 U.S.C. 3551 *et seq.*",
        f"2. **Timeliness**: Protester received a written debriefing on {deadlines['debriefing_received']}. Protester submitted timely debriefing questions ({q_due}), and the Agency concluded the required debriefing on {deadlines['debriefing_concluded']}. Under 4 C.F.R. 21.2(a)(2) and 31 U.S.C. 3553(d)(4), filing on or before {deadlines['cica_stay_deadline']} triggers the mandatory statutory stay of contract performance.",
        "3. **Interested Party Standing**: Protester is an \"interested party\" under 4 C.F.R. 21.0(a)(1) as an actual offeror whose direct economic interest is affected by the award and who stands next in line for award under a lawful evaluation.",
        "",
        "### II. STATEMENT OF FACTS",
        f"1. The Agency issued Solicitation No. {sol_id} ({rfp_date}) for {prog_title} as a {procurement_index.get('contract_type', 'Firm-Fixed-Price')} procurement.",
        f"2. Section M specified an evaluation basis of {procurement_index.get('evaluation_basis', 'Best Value Tradeoff')} ({procurement_index.get('non_price_vs_price_weight', '')}).",
        f"3. {prot['name']} submitted a proposal evaluated at {format_currency(prot.get('evaluated_price'))}.",
        f"4. The Agency selected {awd['name']} for award at an evaluated price of {format_currency(awd.get('evaluated_price'))}.",
        "",
        "### III. GROUNDS FOR PROTEST",
        "",
    ]

    for ground in grounds:
        filing_lines.extend([
            f"#### {ground.count_id}: {ground.title.upper()} ({ground.far_citation})",
            f"1. *Applicable Legal Standard*: Under {ground.far_citation} and Comptroller General precedent (*{ground.gao_precedent}*), the Agency is legally required to evaluate proposals strictly in accordance with the stated terms of the solicitation and treat all offerors equally.",
            f"2. *Agency Error & Contemporaneous Record*: {ground.factual_basis} {ground.agency_error}",
            f"3. *Competitive Prejudice*: {ground.prejudice_analysis}",
            f"4. *Rebuttal to Discretion Claims*: {ground.agency_defense_rebuttal}",
            "",
        ])

    filing_lines.extend([
        "### IV. REQUEST FOR DOCUMENT PRODUCTION (4 C.F.R. 21.3(c))",
        "Protester requests that the Agency produce in its Agency Report:",
        "1. Complete, unredacted Technical Evaluation Team (TET) individual and consensus evaluation scorecards and worksheets.",
        f"2. Complete technical, staffing, past performance, and price proposal volumes submitted by {awd['name']}.",
        "3. Source Selection Advisory Council (SSAC) briefings and the complete Source Selection Decision Document (SSDD).",
        "4. All contemporaneous discussions/Evaluation Notices, OCI investigations, and price/cost evaluations.",
        "",
        "### V. PRAYER FOR RELIEF",
        "WHEREFORE, Protester respectfully requests that the Comptroller General:",
        "1. **SUSTAIN** this protest on all counts;",
        "2. **RECOMMEND** that the Agency immediately suspend contract performance pursuant to 31 U.S.C. 3553(d)(4);",
        f"3. **RECOMMEND** that the Agency re-evaluate proposals in accordance with the solicitation or terminate the award to {awd_short} and make award to {prot_short}; and",
        "4. **RECOMMEND** that Protester be reimbursed its reasonable costs of filing and pursuing this protest, including reasonable attorneys' fees, pursuant to 4 C.F.R. 21.8(d).",
        "",
        "Respectfully submitted,",
        "",
        f"**{counsel_name}**  ",
        f"*{firm_name}*  ",
        f"Counsel for Protester, {prot['name']}  ",
        f"Dated: {datetime.now().strftime('%B %d, %Y')}",
    ])
    return "\n".join(filing_lines)


def generate_formal_filing(
    data_dir: Optional[str],
    output_path: str,
    counsel_name: str = "Designated Protest Counsel",
    firm_name: str = "Procurement Legal Practice",
    file_paths: Optional[List[str]] = None,
    grounds_json: Optional[str] = None,
    index_json: Optional[str] = None,
) -> str:
    if not output_path or not str(output_path).strip():
        raise ValueError("--output must be a non-empty file path")
    analyzer = BidProtestAnalyzer(
        data_dir=data_dir,
        file_paths=file_paths,
        grounds_override_path=grounds_json,
        index_override_path=index_json,
    )
    analyzer.load_corpus()
    grounds = analyzer.run_investigation()
    deadlines = analyzer.get_deadlines()

    filing_text = _render_pleading_markdown(
        analyzer.procurement_index, grounds, deadlines, counsel_name, firm_name
    )
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(filing_text)

    print(f"Formal GAO Protest Pleading generated: {output_path}")
    return filing_text


def main() -> None:
    configure_safe_stdio()
    parser = argparse.ArgumentParser(description="Formal GAO Pleading Generator")
    parser.add_argument("--data", default=None, help="Procurement dataset directory or file (default: synthetic_data)")
    parser.add_argument("--files", nargs="*", default=[], help="Additional explicit procurement files")
    parser.add_argument("--grounds-json", default=None, help="Optional JSON file with validated protest grounds")
    parser.add_argument("--index-json", default=None, help="Optional JSON file overriding procurement metadata")
    parser.add_argument("--output", default="output/gao_formal_protest_filing.md", help="Output path for filing")
    parser.add_argument("--counsel", default="Designated Protest Counsel", help="Name or title of filing counsel")
    parser.add_argument("--firm", default="Procurement Legal Practice", help="Practice or organization name")

    args = parser.parse_args()
    if not args.output or not args.output.strip():
        parser.error("--output must be a non-empty file path")
    try:
        target_dir = resolve_cli_data_dir(args.data, args.files)
    except ValueError as exc:
        parser.error(str(exc))

    generate_formal_filing(
        data_dir=target_dir,
        output_path=args.output,
        counsel_name=args.counsel,
        firm_name=args.firm,
        file_paths=args.files,
        grounds_json=args.grounds_json,
        index_json=args.index_json,
    )


if __name__ == "__main__":
    main()
