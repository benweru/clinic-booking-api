from fastapi import FastAPI

from app.api.routes import appointments, clinic, doctors, health, patients
from app.core.errors import register_exception_handlers
from app.core.middleware import RequestContextMiddleware


def create_app() -> FastAPI:
    app = FastAPI(
        title="Clinic Booking API",
        version="0.1.0",
        description="Concurrency-safe 24/7 clinic appointment booking API (Africa/Nairobi).",
    )
    app.add_middleware(RequestContextMiddleware)
    register_exception_handlers(app)
    app.include_router(health.router)
    app.include_router(clinic.router)
    app.include_router(doctors.router)
    app.include_router(appointments.router)
    app.include_router(patients.router)
    return app


app = create_app()
