from candidate_roles import (
    candidate_roles_for_discipline,
    default_candidate_role,
    is_valid_candidate_role,
)


def test_pqcs_role_is_specialist_only():
    assert candidate_roles_for_discipline("PQCS") == ("Specialist",)
    assert default_candidate_role("PQCS") == "Specialist"
    assert is_valid_candidate_role("PQCS", "Specialist")
    assert not is_valid_candidate_role("PQCS", "Inspector")
    assert not is_valid_candidate_role("PQCS", "Supervisor")
