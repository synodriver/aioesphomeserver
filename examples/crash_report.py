"""Serve a synthetic retained crash report without hardware.

Run: python -m examples.crash_report
Then: python -m examples.check_device_setup_client
The addresses below are sample data, not Python traceback addresses.
"""

from __future__ import annotations

import asyncio

from aioesphomeserver import (
    CrashReason, CrashReportCore, CrashReportFlag, CrashReportResponse,
    CrashReportStore, Device,
)
from examples.device_setup import NOISE_KEY


def build_device() -> Device:
    # Replace this with a report loaded by your application's diagnostic backend.
    report = CrashReportResponse(
        flags=int(CrashReportFlag.PRESENT | CrashReportFlag.BUILD_MATCHES
                  | CrashReportFlag.CAUSE | CrashReportFlag.FAULT_ADDRESS),
        reason=CrashReason.EXCEPTION, pc=0x40001234, cause=28,
        fault_address=0xDEADBEEF, build_time=1794000000, crashed_core=1,
        cores=[CrashReportCore(core=0, backtrace=[0x40000001]),
               CrashReportCore(core=1, backtrace=[0x40001234, 0x40005678])],
    )
    return Device(
        name="crash-report-example", project_name="aioesphomeserver.crash-report",
        project_version="1.0.0", encryption_key=NOISE_KEY,
        crash_report=CrashReportStore(report),
    )


async def main() -> None:
    await build_device().run(api_port=6053, web_port=None)


if __name__ == "__main__":
    asyncio.run(main())
