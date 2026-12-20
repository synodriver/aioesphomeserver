"""Native API 1.21 onboarding, Sendspin backend hooks and YAML export.

Run: python -m examples.device_setup
Use the sample Noise key below with the official client. Replace it for deployment.
This example needs no hardware or dependencies beyond the library itself.
"""

from __future__ import annotations

import asyncio

from aioesphomeapi.model import SendspinPairingTokenResponse, SendspinPairingTokenStatus

from aioesphomeserver import (
    Device, OnboardingWizard, SendspinProvider, StoredYaml, SwitchEntity, WizardPage,
)

NOISE_KEY = "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8="
CALENDARS_KEY = OnboardingWizard.input_key("selected_calendars")


class CalendarWizard(OnboardingWizard):
    async def on_input(self, key: int, entity_ids: tuple[str, ...]) -> None:
        # Standalone input: let the application's calendar backend use these ids.
        # For HA state inputs, apply subscriptions here via Device's HA state API.
        print("Selected calendars:", entity_ids)


class ExampleSendspin(SendspinProvider):
    async def on_pairing_token(self) -> SendspinPairingTokenResponse:
        # Read status/token from your existing Sendspin backend here.
        # This sample has no Sendspin audio client and therefore reports NOT_READY.
        return SendspinPairingTokenResponse.from_dict({
            "status": SendspinPairingTokenStatus.NOT_READY,
        })


def build_device() -> Device:
    relay = SwitchEntity(name="Demo relay", object_id="demo_relay")
    device = Device(
        name="device-setup-example",
        project_name="aioesphomeserver.device-setup",
        project_version="1.0.0",
        encryption_key=NOISE_KEY,
        sendspin=ExampleSendspin(),
        # Explicitly include public configuration only. No automatic redaction.
        stored_yaml=StoredYaml({
            "device.yaml": "esphome:\n  name: device-setup-example\n",
            "packages/relay.yaml": "switch:\n  - platform: template\n    name: Demo relay\n",
        }),
    )
    device.add_entity(relay)
    device.wizard = CalendarWizard([WizardPage.from_dict({
        "title": "Set up your device",
        "description": "Test the relay and select calendars for your application.",
        "entities": [{
            "key": relay.key, "description": "Test the relay",
            "role": "demo.relay", "platform": relay.DOMAIN,
        }],
        "inputs": [{
            "key": CALENDARS_KEY, "description": "Calendars to display",
            "multiple": True, "max_length": 1023,
            "entity_filters": [{"domain": ["calendar"]}],
        }],
    })])
    return device


async def main() -> None:
    await build_device().run(api_port=6053, web_port=None)


if __name__ == "__main__":
    asyncio.run(main())
