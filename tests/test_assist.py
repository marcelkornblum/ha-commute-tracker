"""Integration tests for commute_tracker.get_status service and Assist LLM API."""

from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
import voluptuous as vol
import yaml  # type: ignore[import-untyped]
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import llm
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.commute_tracker.const import DOMAIN
from custom_components.commute_tracker.engine import (
    ChildRouteState,
    CommuteState,
    MasterRollupState,
)
from custom_components.commute_tracker.models import (
    LineStatus,
    PillBadge,
    UrgencyStage,
)


def _sample_active_state(commute_id: str = "kolya_school") -> CommuteState:
    return CommuteState(
        commute_id=commute_id,
        master_rollup=MasterRollupState(
            active_option="southern",
            urgency_stage=UrgencyStage.PREPARE,
            mode="train",
            leave_by_time="08:16",
            expected_boarding_time="08:32",
            expected_destination_time="08:45",
            seconds_to_leave=180,
            seconds_to_board=1140,
            route_label="Southern",
            destination="Victoria",
            will_arrive_on_time=True,
            timeliness="early",
            line_status=LineStatus(status_label="Good Service"),
            next_summary="Next at 08:47 (in 15m)",
            pill_badge=PillBadge(
                label="👟 Leave in 3m",
                color="#FF9800",
                bg="rgba(255, 152, 0, 0.15)",
                border="#FF9800",
            ),
            is_active=True,
        ),
        child_routes={
            "southern": ChildRouteState(
                route_id="southern",
                mode="train",
                urgency_stage=UrgencyStage.PREPARE,
                leave_by_time="08:16",
                expected_boarding_time="08:32",
                expected_destination_time="08:45",
                seconds_to_leave=180,
                seconds_to_board=1140,
                will_arrive_on_time=True,
                timeliness="early",
                corridor_location="between Forest Hill and Sydenham",
                corridor_progress=0.65,
                next_summary="Next at 08:47 (in 15m)",
                line_status=LineStatus(status_label="Good Service"),
                route_label="Southern",
                destination="Victoria",
                is_active=True,
            )
        },
    )


async def _setup_entry(
    hass: HomeAssistant,
    *,
    commute_id: str = "kolya_school",
    name: str = "Kolya School",
    person_entity: str = "person.kolya",
    person_name: str = "Kolya",
    destination: str = "School",
    active_state: str = "off",
) -> MockConfigEntry:
    hass.states.async_set(person_entity, "home", {"friendly_name": person_name})
    hass.states.async_set(f"binary_sensor.{commute_id}_active", active_state)

    entry = MockConfigEntry(
        domain=DOMAIN,
        title=name,
        unique_id=commute_id,
        data={
            "id": commute_id,
            "name": name,
            "person": person_entity,
            "destination": destination,
            "target_destination_time": "08:50",
            "active_sensor": f"binary_sensor.{commute_id}_active",
            "routes": [
                {
                    "id": "southern",
                    "mode": "train",
                    "line": "southern",
                    "boarding_stop": "910GWNORWOD",
                    "destination": "Victoria",
                }
            ],
        },
        options={},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


@pytest.mark.asyncio
async def test_get_status_service_returns_deduplicated_commutes_and_filters(
    hass: HomeAssistant,
) -> None:
    entry = await _setup_entry(hass=hass, active_state="off")
    coordinator = hass.data[DOMAIN]["coordinators"][entry.entry_id]
    coordinator.engine.async_evaluate_commute = AsyncMock(
        return_value=_sample_active_state()
    )

    hass.states.async_set("binary_sensor.kolya_school_active", "on")
    await hass.async_block_till_done()

    all_resp = cast(
        dict[str, Any],
        await hass.services.async_call(
            DOMAIN,
            "get_status",
            {},
            blocking=True,
            return_response=True,
        ),
    )
    assert len(all_resp["commutes"]) == 1
    assert all_resp["commutes"][0]["commute_id"] == "kolya_school"
    assert all_resp["commutes"][0]["recommended"]["route_label"] == "Southern"

    by_id = cast(
        dict[str, Any],
        await hass.services.async_call(
            DOMAIN,
            "get_status",
            {"commute_id": "kolya_school"},
            blocking=True,
            return_response=True,
        ),
    )
    assert len(by_id["commutes"]) == 1
    assert by_id["commutes"][0]["commute_id"] == "kolya_school"

    by_entity = cast(
        dict[str, Any],
        await hass.services.async_call(
            DOMAIN,
            "get_status",
            {"entity_id": "sensor.commute_kolya_school"},
            blocking=True,
            return_response=True,
        ),
    )
    assert len(by_entity["commutes"]) == 1
    assert by_entity["commutes"][0]["commute_id"] == "kolya_school"

    with pytest.raises(ServiceValidationError, match="kolya_school"):
        await hass.services.async_call(
            DOMAIN,
            "get_status",
            {"commute_id": "nonexistent"},
            blocking=True,
            return_response=True,
        )

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_get_status_force_refresh_fetches_live_without_waking_coordinator(
    hass: HomeAssistant,
) -> None:
    entry = await _setup_entry(hass=hass, active_state="off")
    coordinator = hass.data[DOMAIN]["coordinators"][entry.entry_id]
    coordinator.engine.async_evaluate_commute = AsyncMock(
        return_value=_sample_active_state()
    )

    idle_resp = cast(
        dict[str, Any],
        await hass.services.async_call(
            DOMAIN,
            "get_status",
            {"commute_id": "kolya_school"},
            blocking=True,
            return_response=True,
        ),
    )
    assert idle_resp["commutes"][0]["is_active"] is False
    assert idle_resp["commutes"][0]["is_relevant"] is False
    assert idle_resp["commutes"][0]["recommended"] is None

    live_resp = cast(
        dict[str, Any],
        await hass.services.async_call(
            DOMAIN,
            "get_status",
            {"commute_id": "kolya_school", "force_refresh": True},
            blocking=True,
            return_response=True,
        ),
    )
    assert live_resp["commutes"][0]["is_active"] is False
    assert live_resp["commutes"][0]["is_relevant"] is True
    assert live_resp["commutes"][0]["recommended"]["expected_boarding_time"] == "08:32"
    assert coordinator.is_active is False
    assert coordinator.get_events_since(last_seq=0) == (0, [])

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_llm_api_registered_invokable_and_unregistered_on_unload(
    hass: HomeAssistant,
) -> None:
    entry = await _setup_entry(hass=hass, active_state="off")
    coordinator = hass.data[DOMAIN]["coordinators"][entry.entry_id]
    coordinator.engine.async_evaluate_commute = AsyncMock(
        return_value=_sample_active_state()
    )

    llm_context = llm.LLMContext(
        platform="test",
        context=None,
        language="en",
        assistant="conversation",
        device_id=None,
    )
    api_instance = await llm.async_get_api(hass, DOMAIN, llm_context)
    assert [tool.name for tool in api_instance.tools] == [
        "get_commute_status",
        "list_commutes",
    ]
    assert "kolya_school" in api_instance.api_prompt
    assert "Kolya School" in api_instance.api_prompt
    assert "prefilled" in api_instance.api_prompt

    get_status_tool = api_instance.tools[0]
    list_commutes_tool = api_instance.tools[1]
    param_keys = {str(key) for key in get_status_tool.parameters.schema}
    assert "commute_id" not in param_keys
    assert "force_refresh" in param_keys

    result = cast(
        dict[str, Any],
        await get_status_tool.async_call(
            hass,
            llm.ToolInput(
                tool_name="get_commute_status",
                tool_args=get_status_tool.parameters({"force_refresh": True}),
            ),
            llm_context,
        ),
    )
    assert len(result["commutes"]) == 1
    assert result["commutes"][0]["commute_id"] == "kolya_school"
    assert result["commutes"][0]["recommended"]["route_label"] == "Southern"

    listed = cast(
        dict[str, Any],
        await list_commutes_tool.async_call(
            hass,
            llm.ToolInput(
                tool_name="list_commutes",
                tool_args=list_commutes_tool.parameters({}),
            ),
            llm_context,
        ),
    )
    assert listed == {
        "commutes": [
            {
                "commute_id": "kolya_school",
                "commute_title": "Kolya School",
                "person_name": "Kolya",
                "destination": "School",
                "is_active": False,
            }
        ]
    }

    err_result = cast(
        dict[str, Any],
        await get_status_tool.async_call(
            hass,
            llm.ToolInput(
                tool_name="get_commute_status",
                tool_args={"commute_id": "does_not_exist"},
            ),
            llm_context,
        ),
    )
    assert "kolya_school" in err_result["error"]
    assert err_result["available_commutes"] == listed["commutes"]

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert DOMAIN not in {api.id for api in llm.async_get_apis(hass)}


@pytest.mark.asyncio
async def test_llm_api_multi_commute_exposes_directory_enum_and_list_tool(
    hass: HomeAssistant,
) -> None:
    school_entry = await _setup_entry(
        hass=hass,
        commute_id="kolya_school",
        name="Kolya School",
        person_entity="person.kolya",
        person_name="Kolya",
        destination="School",
        active_state="off",
    )
    work_entry = await _setup_entry(
        hass=hass,
        commute_id="marcel_work",
        name="Marcel Work",
        person_entity="person.marcel",
        person_name="Marcel",
        destination="Office",
        active_state="off",
    )

    school_coord = hass.data[DOMAIN]["coordinators"][school_entry.entry_id]
    work_coord = hass.data[DOMAIN]["coordinators"][work_entry.entry_id]
    school_coord.engine.async_evaluate_commute = AsyncMock(
        return_value=_sample_active_state(commute_id="kolya_school")
    )
    work_coord.engine.async_evaluate_commute = AsyncMock(
        return_value=_sample_active_state(commute_id="marcel_work")
    )

    hass.states.async_set("binary_sensor.marcel_work_active", "on")
    await hass.async_block_till_done()

    llm_context = llm.LLMContext(
        platform="test",
        context=None,
        language="en",
        assistant="conversation",
        device_id=None,
    )
    api_instance = await llm.async_get_api(hass, DOMAIN, llm_context)
    assert "kolya_school" in api_instance.api_prompt
    assert "marcel_work" in api_instance.api_prompt
    assert "ask the user" in api_instance.api_prompt

    get_status_tool = api_instance.tools[0]
    list_commutes_tool = api_instance.tools[1]
    validated = get_status_tool.parameters({"commute_id": "marcel_work"})
    assert validated["commute_id"] == "marcel_work"
    with pytest.raises(vol.Invalid):
        get_status_tool.parameters({"commute_id": "unknown_commute"})

    filtered = cast(
        dict[str, Any],
        await get_status_tool.async_call(
            hass,
            llm.ToolInput(
                tool_name="get_commute_status",
                tool_args=get_status_tool.parameters(
                    {"commute_id": "marcel_work", "force_refresh": True}
                ),
            ),
            llm_context,
        ),
    )
    assert [item["commute_id"] for item in filtered["commutes"]] == ["marcel_work"]

    all_commutes = cast(
        dict[str, Any],
        await get_status_tool.async_call(
            hass,
            llm.ToolInput(
                tool_name="get_commute_status",
                tool_args=get_status_tool.parameters({}),
            ),
            llm_context,
        ),
    )
    assert {item["commute_id"] for item in all_commutes["commutes"]} == {
        "kolya_school",
        "marcel_work",
    }

    listed = cast(
        dict[str, Any],
        await list_commutes_tool.async_call(
            hass,
            llm.ToolInput(
                tool_name="list_commutes",
                tool_args=list_commutes_tool.parameters({}),
            ),
            llm_context,
        ),
    )
    by_id = {item["commute_id"]: item for item in listed["commutes"]}
    assert by_id["kolya_school"]["is_active"] is False
    assert by_id["marcel_work"]["is_active"] is True
    assert by_id["marcel_work"]["destination"] == "Office"

    err_result = cast(
        dict[str, Any],
        await get_status_tool.async_call(
            hass,
            llm.ToolInput(
                tool_name="get_commute_status",
                tool_args={"commute_id": "guess"},
            ),
            llm_context,
        ),
    )
    assert "error" in err_result
    assert {item["commute_id"] for item in err_result["available_commutes"]} == {
        "kolya_school",
        "marcel_work",
    }

    assert await hass.config_entries.async_unload(school_entry.entry_id)
    assert await hass.config_entries.async_unload(work_entry.entry_id)
    await hass.async_block_till_done()


def test_services_yaml_documents_get_status() -> None:
    services_path = (
        Path(__file__).parent.parent
        / "custom_components"
        / "commute_tracker"
        / "services.yaml"
    )
    assert services_path.is_file()
    parsed: dict[str, Any] = yaml.safe_load(services_path.read_text(encoding="utf-8"))
    assert "get_status" in parsed
    fields = parsed["get_status"]["fields"]
    assert "commute_id" in fields
    assert "entity_id" in fields
    assert "force_refresh" in fields
