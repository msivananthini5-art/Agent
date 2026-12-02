"""Run one guarded LicenseIQ employee-agent request from a terminal."""

import argparse
import json
from pathlib import Path
import sys

from app.agent.employee_agent import run_employee_agent
from app.agent.employee_tools import UploadedExcel
from app.database.db import SessionLocal, init_db
from app.services.excel_service import MAX_UPLOAD_BYTES


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the LicenseIQ AI employee agent.")
    parser.add_argument("request", help="Natural-language request for the agent.")
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="Confirm an employee update, license renewal, or email operation.",
    )
    parser.add_argument(
        "--allow-email-send",
        action="store_true",
        help="Separately authorize a real PM email send when EMAIL_ENABLED=true.",
    )
    parser.add_argument(
        "--excel-file",
        type=Path,
        help="Attach an .xlsx file for a model-selected Excel import.",
    )
    args = parser.parse_args()
    if args.allow_email_send and not args.confirm:
        parser.error("--allow-email-send also requires --confirm.")

    upload = None
    if args.excel_file is not None:
        if args.excel_file.suffix.casefold() != ".xlsx":
            parser.error("--excel-file must point to an .xlsx file.")
        content = args.excel_file.read_bytes()
        if len(content) > MAX_UPLOAD_BYTES:
            parser.error(
                f"The Excel file exceeds the {MAX_UPLOAD_BYTES // (1024 * 1024)} MiB limit."
            )
        upload = UploadedExcel(args.excel_file.name, content)

    init_db()
    with SessionLocal() as session:
        result = run_employee_agent(
            session,
            args.request,
            confirmed=args.confirm,
            allow_email_send=args.allow_email_send,
            uploaded_excel=upload,
        )
    print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
    report = result.get("report", {})
    return 0 if report.get("FINAL VERIFICATION") in {"VERIFIED", "NOT_EXECUTED"} else 1


if __name__ == "__main__":
    sys.exit(main())
