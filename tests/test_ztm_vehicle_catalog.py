from __future__ import annotations

from services.ztm_vehicle_catalog import VehicleMetadata, ZTMVehicleCatalog

SAMPLE_CATALOG_CSV = """vehicle,hf_lf_le,ramp,air_conditioner,extra_col
3010,0,0,0,Konstal 105Na
3011,1,1,1,Solaris
3012,2,1,0,Moderus Beta
3013,,,unknown,MissingFlags
"""


def test_from_csv_text_parses_floor_and_equipment_codes():
    catalog = ZTMVehicleCatalog.from_csv_text(SAMPLE_CATALOG_CSV)
    assert len(catalog) == 4

    hf_num = catalog.get("3010")
    assert hf_num == VehicleMetadata(
        vehicle_id="3010",
        floor_type="0",
        has_ramp=False,
        has_air_conditioner=False,
        raw={
            "vehicle": "3010",
            "hf_lf_le": "0",
            "ramp": "0",
            "air_conditioner": "0",
            "extra_col": "Konstal 105Na",
        },
    )
    assert hf_num.is_low_floor is False
    assert hf_num.to_dict() == {
        "vehicle_id": "3010",
        "floor_type": "high_floor",
        "is_low_floor": False,
        "has_ramp": False,
        "has_air_conditioner": False,
    }

    lf_num = catalog.get("3011")
    assert lf_num is not None
    assert lf_num.is_low_floor is True
    assert lf_num.has_ramp is True
    assert lf_num.has_air_conditioner is True
    assert lf_num.to_dict() == {
        "vehicle_id": "3011",
        "floor_type": "low_floor",
        "is_low_floor": True,
        "has_ramp": True,
        "has_air_conditioner": True,
    }

    le_num = catalog.get("3012")
    assert le_num is not None
    assert le_num.is_low_floor is True
    assert le_num.has_ramp is True
    assert le_num.has_air_conditioner is False
    assert le_num.to_dict()["floor_type"] == "low_entry"

    unknown = catalog.get("3013")
    assert unknown is not None
    assert unknown.floor_type is None
    assert unknown.is_low_floor is None
    assert unknown.has_ramp is None
    assert unknown.has_air_conditioner is None


def test_get_handles_whitespace_none_and_missing_vehicles():
    catalog = ZTMVehicleCatalog.from_csv_text(SAMPLE_CATALOG_CSV)

    assert catalog.get("  3011 ") is not None
    assert catalog.get(None) is None
    assert catalog.get("") is None
    assert catalog.get("   ") is None
    assert catalog.get("9999") is None


def test_from_csv_text_skips_rows_without_vehicle_id():
    csv_text = "vehicle,hf_lf_le,ramp,air_conditioner\n,1,1,1\n   ,2,0,1\n"
    catalog = ZTMVehicleCatalog.from_csv_text(csv_text)
    assert len(catalog) == 0


def test_replace_updates_catalog_in_place():
    catalog = ZTMVehicleCatalog.from_csv_text(SAMPLE_CATALOG_CSV)
    original_ref = catalog

    updated = ZTMVehicleCatalog.from_csv_text("vehicle,hf_lf_le,ramp,air_conditioner\n4001,1,1,1\n")
    catalog.replace(updated)

    assert catalog is original_ref
    assert len(catalog) == 1
    assert catalog.get("3011") is None
    assert catalog.get("4001") is not None
