import uuid
from datetime import datetime

import holidays
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.core.time import NAIROBI_TZ
from app.db.session import SessionLocal
from app.models.doctor import Doctor
from app.models.patient import Patient
from app.models.schedule import ClinicHoliday
from app.models.working_hours import WorkingHours

SEED_NAMESPACE = uuid.UUID("a3f5c8e0-1b2d-4e3f-9a0b-1c2d3e4f5a6b")


def _det_uuid(key: str) -> uuid.UUID:
    return uuid.uuid5(SEED_NAMESPACE, key)


DOCTOR_A_ID = _det_uuid("doctor:a")
DOCTOR_B_ID = _det_uuid("doctor:b")
DOCTOR_C_ID = _det_uuid("doctor:c")
DOCTOR_D_ID = _det_uuid("doctor:d")
DOCTOR_E_ID = _det_uuid("doctor:e")

PATIENT_1_ID = _det_uuid("patient:1")
PATIENT_2_ID = _det_uuid("patient:2")
PATIENT_3_ID = _det_uuid("patient:3")

DOCTORS_SEED = [
    (DOCTOR_A_ID, "Dr. Amina Ochieng", "Emergency Medicine"),
    (DOCTOR_B_ID, "Dr. Brian Kamau", "Internal Medicine"),
    (DOCTOR_C_ID, "Dr. Catherine Wanjiku", "Family Medicine"),
    (DOCTOR_D_ID, "Dr. David Kipchoge", "Pediatrics"),
    (DOCTOR_E_ID, "Dr. Esther Muthoni", "General Practice"),
]

# 5-doctor 24/7 shift roster: every doctor works 5 shifts/week, zero consecutive shifts,
# and all 336 weekly 30-minute slots have >= 1 doctor on shift.
WORKING_HOURS_SEED: dict[uuid.UUID, list[tuple[int, int, int]]] = {
    DOCTOR_A_ID: [(d, 0, 480) for d in range(0, 5)],
    DOCTOR_B_ID: [(d, 480, 960) for d in range(0, 5)],
    DOCTOR_C_ID: [(d, 960, 1440) for d in range(2, 7)],
    DOCTOR_D_ID: [(5, 0, 480), (6, 0, 480), (0, 960, 1440), (1, 960, 1440), (3, 960, 1440)],
    DOCTOR_E_ID: [(d, 480, 960) for d in range(2, 7)],
}

PATIENTS_SEED = [
    (PATIENT_1_ID, "Grace Njeri", "grace.njeri@example.com", "+254712000001"),
    (PATIENT_2_ID, "Samuel Otieno", "samuel.otieno@example.com", "+254712000002"),
    (PATIENT_3_ID, "Faith Chebet", "faith.chebet@example.com", "+254712000003"),
]


def seed_database(db: Session, *, years: list[int] | None = None) -> None:
    """Idempotently seed doctors, 24/7 working hours, sample patients, and Kenyan holidays."""
    for doc_id, name, specialty in DOCTORS_SEED:
        stmt = (
            pg_insert(Doctor)
            .values(id=doc_id, name=name, specialty=specialty)
            .on_conflict_do_update(
                index_elements=[Doctor.id],
                set_={"name": name, "specialty": specialty},
            )
        )
        db.execute(stmt)

    for doc_id, shifts in WORKING_HOURS_SEED.items():
        has_existing = db.execute(
            select(WorkingHours.id).where(WorkingHours.doctor_id == doc_id).limit(1)
        ).scalar_one_or_none()
        if has_existing is not None:
            continue
        for weekday, start_min, end_min in shifts:
            db.add(
                WorkingHours(
                    id=_det_uuid(f"wh:{doc_id}:{weekday}:{start_min}:{end_min}"),
                    doctor_id=doc_id,
                    weekday=weekday,
                    start_minute=start_min,
                    end_minute=end_min,
                )
            )

    for pat_id, name, email, phone in PATIENTS_SEED:
        stmt = (
            pg_insert(Patient)
            .values(id=pat_id, name=name, email=email, phone=phone)
            .on_conflict_do_update(
                index_elements=[Patient.id],
                set_={"name": name, "email": email, "phone": phone},
            )
        )
        db.execute(stmt)

    if years is None:
        current_year = datetime.now(NAIROBI_TZ).year
        years = [current_year, current_year + 1]

    ke_holidays = holidays.country_holidays("KE", years=years)
    for holiday_date, holiday_name in sorted(ke_holidays.items()):
        stmt = (
            pg_insert(ClinicHoliday)
            .values(
                id=_det_uuid(f"holiday:{holiday_date.isoformat()}"),
                holiday_date=holiday_date,
                name=holiday_name,
            )
            .on_conflict_do_update(
                index_elements=[ClinicHoliday.holiday_date],
                set_={"name": holiday_name},
            )
        )
        db.execute(stmt)

    db.commit()


def main() -> None:
    with SessionLocal() as db:
        seed_database(db)
        doctors = db.execute(select(Doctor).order_by(Doctor.name.asc())).scalars().all()
        patients = db.execute(select(Patient).order_by(Patient.name.asc())).scalars().all()
        holidays_count = len(db.execute(select(ClinicHoliday.id)).scalars().all())

    print("Seeded Doctors:")
    for doc in doctors:
        print(f"  {doc.id}  {doc.name} ({doc.specialty})")
    print("Seeded Patients:")
    for pat in patients:
        print(f"  {pat.id}  {pat.name} <{pat.email}>")
    print(f"Seeded Kenyan Holidays: {holidays_count}")


if __name__ == "__main__":
    main()
