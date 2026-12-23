from collections import defaultdict
from datetime import date
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import ConflictError
from app.models.doctor import Doctor
from app.models.patient import Patient
from app.models.schedule import ClinicHoliday
from app.models.working_hours import WorkingHours


def list_doctors_with_working_hours(db: Session) -> list[tuple[Doctor, list[WorkingHours]]]:
    """Return all doctors with their recurring working hours using two queries (no N+1)."""
    doctors = (
        db.execute(select(Doctor).order_by(Doctor.name.asc(), Doctor.id.asc())).scalars().all()
    )
    hours = (
        db.execute(
            select(WorkingHours).order_by(
                WorkingHours.weekday.asc(),
                WorkingHours.start_minute.asc(),
            )
        )
        .scalars()
        .all()
    )
    hours_by_doctor: dict[UUID, list[WorkingHours]] = defaultdict(list)
    for row in hours:
        hours_by_doctor[row.doctor_id].append(row)
    return [(doctor, hours_by_doctor.get(doctor.id, [])) for doctor in doctors]


def create_patient(db: Session, *, name: str, email: str, phone: str) -> Patient:
    """Register a new patient, mapping duplicate email violations to 409 Conflict."""
    try:
        patient = Patient(name=name, email=email.lower(), phone=phone)
        db.add(patient)
        db.flush()
        db.refresh(patient)
        db.commit()
        return patient
    except IntegrityError as exc:
        orig = exc.orig
        sqlstate = getattr(orig, "sqlstate", None)
        diag = getattr(orig, "diag", None)
        constraint_name = getattr(diag, "constraint_name", None)
        db.rollback()
        if sqlstate == "23505" and constraint_name in {
            "uq_patients_email",
            "uq_patients_email_lower",
        }:
            raise ConflictError("A patient with this email already exists.") from exc
        raise
    except Exception:
        db.rollback()
        raise


def list_clinic_holidays(db: Session, *, year: int) -> list[ClinicHoliday]:
    """Return clinic holidays falling within the half-open date range [Jan 1, next Jan 1)."""
    start = date(year, 1, 1)
    end = date(year + 1, 1, 1)
    return list(
        db.execute(
            select(ClinicHoliday)
            .where(
                ClinicHoliday.holiday_date >= start,
                ClinicHoliday.holiday_date < end,
            )
            .order_by(ClinicHoliday.holiday_date.asc())
        )
        .scalars()
        .all()
    )
