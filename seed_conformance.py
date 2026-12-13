"""Conformance-kit scope fixture (ADR-006 P6, platform-conformance.yaml seed.command).

Run inside the IQW container once /ready answers: ``python -m seed_conformance``. It writes, through IQW's own ORM and
database configuration, police stations at four hierarchy nodes and one case at each:

  kit-ps-s011 -> ap.d01.s011 (the station node)               case kit-case-station
  kit-ps-d01  -> ap.d01      (district-level unit, same dist)  case kit-case-district
  kit-ps-hq   -> unmapped: not in data/iqw-station-nodes.json, case kit-case-state
                 so the tenant root ap (state level only)
  kit-ps-s021 -> ap.d02.s021 (a station in another district)   case kit-case-other

so that a station token sees one case, a district token two, a state token all four and a token for yet another
district (ap.d09) none (the scope matrix of platform-conformance.yaml). Idempotent; refuses to run unless
APP_ENV/ENVIRONMENT is test or development.
"""

from __future__ import annotations

import asyncio
import os
import sys

STATIONS = (
    {"id": "kit-ps-s011", "station_code": "KIT-S011", "name": "Kit Station S011", "district": "Kit District D01", "node_path": "ap.d01.s011"},
    {"id": "kit-ps-d01", "station_code": "KIT-D01", "name": "Kit District D01 Unit", "district": "Kit District D01", "node_path": "ap.d01"},
    {"id": "kit-ps-hq", "station_code": "KIT-HQ", "name": "Kit State HQ", "district": None, "node_path": None},
    {"id": "kit-ps-s021", "station_code": "KIT-S021", "name": "Kit Station S021", "district": "Kit District D02", "node_path": "ap.d02.s021"},
)
CASES = (
    {"id": "kit-case-station", "petition_no": "KIT/PET/0001", "police_station_id": "kit-ps-s011"},
    {"id": "kit-case-district", "petition_no": "KIT/PET/0002", "police_station_id": "kit-ps-d01"},
    {"id": "kit-case-state", "petition_no": "KIT/PET/0003", "police_station_id": "kit-ps-hq"},
    {"id": "kit-case-other", "petition_no": "KIT/PET/0004", "police_station_id": "kit-ps-s021"},
)


async def seed() -> int:
    from database import get_session_factory, initialize_all_tables
    from models import Case, CaseStatus, CaseType, PoliceStation

    await initialize_all_tables()
    factory = await get_session_factory()
    async with factory() as session:
        for station in STATIONS:
            fields = {k: v for k, v in station.items() if not (k == "node_path" and v is None)}
            existing = await session.get(PoliceStation, station["id"])
            if existing is None:
                # node_path None: the station takes its node from the committed mapping (unmapped -> tenant root).
                session.add(PoliceStation(**fields, state="AP", is_active=True))
            elif station["node_path"] and existing.node_path != station["node_path"]:
                existing.node_path = station["node_path"]
        await session.flush()
        for case in CASES:
            if await session.get(Case, case["id"]) is None:
                session.add(
                    Case(
                        **case,
                        case_type=CaseType.Petition,
                        status=CaseStatus.Complaint_Received,
                        brief_facts="Conformance kit fixture record.",
                    )
                )
        await session.commit()
    return len(CASES)


def main() -> int:
    env = (os.getenv("APP_ENV") or os.getenv("ENVIRONMENT") or "").strip().lower()
    if env not in {"test", "development"}:
        print("seed_conformance: refusing to seed outside APP_ENV=test/development", file=sys.stderr)
        return 2
    count = asyncio.run(seed())
    print(f"seed_conformance: {count} scope fixture cases present")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
