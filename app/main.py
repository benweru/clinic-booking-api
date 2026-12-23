from fastapi import FastAPI

from app.api.routes import appointments, doctors, health, patients
from app.core.errors import register_exception_handlers


def create_app() -> FastAPI:
    app = FastAPI(
        title="Clinic Booking API",
        version="0.1.0",
        description="Concurrency-safe 24/7 clinic appointment booking API (Africa/Nairobi).",
    )
    register_exception_handlers(app)
    app.include_router(health.router)
    app.include_router(doctors.router)
    app.include_router(appointments.router)
    app.include_router(patients.router)
    return app


app = create_app()
