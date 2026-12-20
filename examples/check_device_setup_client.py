"""Check examples.device_setup or examples.crash_report using aioesphomeapi 46.35.1.

Run the server first, then: python -m examples.check_device_setup_client
"""

from __future__ import annotations

import argparse
import asyncio

from aioesphomeapi import APIClient
from aioesphomeapi.model import CrashReportFlag, SendspinFeature

from examples.device_setup import NOISE_KEY


async def check(host: str, port: int, noise_psk: str) -> None:
    client = APIClient(host, port, noise_psk=noise_psk)
    try:
        await client.connect()
        info = await client.device_info()
        caps = await client.device_capabilities()
        print("Connected:", info.name, "API", client.api_version)
        if caps.crash_report.flags & CrashReportFlag.PRESENT:
            report = await client.crash_report()
            print("Crash report (consumed):", report.reason, "PC:", hex(report.pc))
            print("Cores:", [(core.core, [hex(address) for address in core.backtrace]) for core in report.cores])
        if caps.wizard.configured:
            wizard = await client.device_wizard()
            for page in wizard.pages:
                print("Wizard page:", page.title)
                for entity in page.entities:
                    print("Entity:", entity.platform, entity.key, "role:", entity.role)
                for entry in page.inputs:
                    print("Input:", entry.description, "multiple:", entry.multiple)
                    # Match the example's calendar selector; persist and resend real choices.
                    selected = ["calendar.demo", "calendar.holidays"] if entry.multiple else ["calendar.demo"]
                    client.wizard_input_set(entry.key, entry.join_entity_ids(selected))
        if caps.sendspin.feature_flags & SendspinFeature.PAIRING_TOKEN:
            response = await client.sendspin_pairing_token()
            print("Sendspin pairing status:", response.status)  # Never print the token.
        if caps.store_yaml.supported:
            data = await client.get_yaml(timeout=10)
            # data is one zstd frame containing an EHY1 file envelope (see API.md).
            print("Stored YAML:", len(data), "compressed bytes")
    finally:
        await client.disconnect()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=6053)
    parser.add_argument("--noise-psk", default=NOISE_KEY)
    args = parser.parse_args()
    asyncio.run(check(args.host, args.port, args.noise_psk))


if __name__ == "__main__":
    main()
