from app.main import create_app


def test_documented_error_responses() -> None:
    schema = create_app().openapi()
    paths = schema["paths"]

    expected: dict[tuple[str, str], tuple[set[str], set[str]]] = {
        ("/appointments", "post"): ({"400", "404", "409", "422"}, set()),
        ("/appointments/{appointment_id}", "get"): ({"404", "422"}, {"409"}),
        ("/appointments/{appointment_id}/cancel", "patch"): ({"400", "404", "409", "422"}, set()),
        ("/appointments/{appointment_id}/reschedule", "patch"): (
            {"400", "404", "409", "422"},
            set(),
        ),
        ("/doctors", "get"): (set(), {"404", "409", "422"}),
        ("/doctors/{doctor_id}/availability", "get"): ({"404", "422"}, {"409"}),
        ("/doctors/{doctor_id}/time-off", "post"): ({"400", "404", "409", "422"}, set()),
        ("/patients", "post"): ({"400", "409", "422"}, {"404"}),
        ("/patients/{patient_id}/appointments", "get"): ({"404", "422"}, {"409"}),
        ("/patients/{patient_id}/appointments/history", "get"): ({"404", "422"}, {"409"}),
        ("/clinic/holidays", "get"): ({"422"}, {"404", "409"}),
    }

    for (path, method), (must_have, must_not_have) in expected.items():
        responses = paths[path][method]["responses"]
        for code in must_have:
            assert code in responses, f"{method.upper()} {path} missing documented {code}"
            ref = responses[code]["content"]["application/json"]["schema"]["$ref"]
            if code == "422":
                assert ref == "#/components/schemas/RuleViolationResponse"
            else:
                assert ref == "#/components/schemas/ErrorResponse"
        for code in must_not_have:
            assert code not in responses, f"{method.upper()} {path} should not document {code}"
