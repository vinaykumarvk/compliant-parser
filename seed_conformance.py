"""Conformance-kit scope fixture (ADR-006 P6, platform-conformance.yaml seed.command).

Run inside the IQW container once /ready answers: ``python -m seed_conformance``. It writes, through IQW's own ORM and
database configuration, three police stations and one case at each of them:

  kit-ps-s011 -> ap.d01.s011 (the station node)         case kit-case-station
  kit-ps-s012 -> ap.d01.s012 (same district, other PS)  case kit-case-district
  kit-ps-hq   -> unmapped (tenant root, state level)    case kit-case-state

so that a station token sees one case, a district token two, a state token three and another district none (the scope
matrix of platform-conformance.yaml). Idempotent; refuses to run unless APP_ENV/ENVIRONMENT is test or development.
"""

from __future__ import annotations

import asyncio
import os
import sys

STATIONS = (
    {"id": "kit-ps-s011", "station_code": "KIT-S011", "name": "Kit Station S011", "district": "Kit District D01"},
    {"id": "kit-ps-s012", "station_code": "KIT-S012", "name": "Kit Station S012", "district": "Kit District D01"},
    {"id": "kit-ps-hq", "station_code": "KIT-HQ", "name": "Kit State HQ", "district": None},
)
CASES = (
    {"id": "kit-case-station", "petition_no": "KIT/PET/0001", "police_station_id": "kit-ps-s011"},
    {"id": "kit-case-district", "petition_no": "KIT/PET/0002", "police_station_id": "kit-ps-s012"},
    {"id": "kit-case-state", "petition_no": "KIT/PET/0003", "police_station_id": "kit-ps-hq"},
)


async def seed() -> int:
    from database import get_session_factory, initialize_all_tables
    from models import Case, CaseStatus, CaseType, PoliceStation

    await initialize_all_tables()
    factory = await get_session_factory()
    async with factory() as session:
        for station in STATIONS:
            if await session.get(PoliceStation, station["id"]) is None:
                session.add(PoliceStation(**station, state="AP", is_active=True))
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
